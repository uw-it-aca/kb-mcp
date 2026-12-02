# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""The full hosted sign-in flow against a fake GitHub, through the real ASGI app."""

import asyncio
import base64
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlparse

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import kb_mcp.auth as auth_module
from kb_mcp.auth import AuthConfig, GitHubOAuthProvider, is_allowed_redirect
from kb_mcp.github import GitHubClient
from kb_mcp.hosted import build_app

PUBLIC = "https://kb.test"
ORG = "uw-it-aca"
LOOPBACK = "http://127.0.0.1:33418/"


class FakeGitHub:
    """Just enough of github.com and api.github.com for sign-in and membership."""

    def __init__(self, public_key):
        self.public_key = public_key
        self.users = {"good-alice": (42, "alice"), "good-bob": (99, "bob")}
        self.members = {"alice"}
        self.membership_calls = 0
        self.repos = {}  # "owner/name" -> API body, for repos the installation can see
        # Failure switches, for testing that errors refuse access.
        self.user_api_down = False        # GET /user fails after a good code exchange
        self.membership_api_down = False  # org membership check fails

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        url, auth = request.url, request.headers.get("authorization", "")
        if url.host == "github.com" and url.path == "/login/oauth/access_token":
            code = parse_qs(request.content.decode())["code"][0]
            if code in self.users:
                return httpx2.Response(200, json={"access_token": f"gho_{code}"})
            return httpx2.Response(200, json={"error": "bad_verification_code"})
        if url.path == "/user":
            if self.user_api_down:
                return httpx2.Response(502)
            code = auth.removeprefix("Bearer gho_")
            uid, login = self.users[code]
            return httpx2.Response(200, json={"id": uid, "login": login})
        if url.path == f"/orgs/{ORG}/installation":
            claims = jwt.decode(auth.removeprefix("Bearer "), self.public_key, algorithms=["RS256"])
            assert claims["iss"] == "123"
            return httpx2.Response(200, json={"id": 7})
        if url.path == "/app/installations/7/access_tokens":
            return httpx2.Response(201, json={"token": "ghs_installation"})
        assert auth == "Bearer ghs_installation", f"unexpected auth for {url}"
        if url.path.startswith("/repos/"):
            repo = url.path.removeprefix("/repos/")
            return httpx2.Response(200, json=self.repos[repo]) if repo in self.repos else httpx2.Response(404)
        if url.path.startswith("/user/"):
            uid = int(url.path.rsplit("/", 1)[1])
            for u, login in self.users.values():
                if u == uid:
                    return httpx2.Response(200, json={"login": login})
            return httpx2.Response(404)
        if url.path.startswith(f"/orgs/{ORG}/members/"):
            self.membership_calls += 1
            if self.membership_api_down:
                return httpx2.Response(502)
            login = url.path.rsplit("/", 1)[1]
            return httpx2.Response(204 if login in self.members else 404)
        return httpx2.Response(404)


@pytest.fixture
def fake_github():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    fake = FakeGitHub(key.public_key())
    fake.private_pem = pem
    return fake


@pytest.fixture
def provider(fake_github):
    github = GitHubClient(org=ORG, app_id="123", client_id="Iv1.test", client_secret="shh",
                          private_key=fake_github.private_pem,
                          transport=httpx2.MockTransport(fake_github.handler))
    return GitHubOAuthProvider(AuthConfig(public_url=PUBLIC, signing_key="k" * 40), github)


def run(provider, kb, scenario):
    """Run an async scenario against the app with its lifespan started."""
    app = build_app(kb, provider)

    async def main():
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC) as client:
                return await scenario(client)

    return asyncio.run(main())


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


async def register(client, redirect=LOOPBACK, method="none"):
    r = await client.post("/register", json={
        "redirect_uris": [redirect],
        "token_endpoint_auth_method": method,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "client_name": "Test Client",
    })
    return r


async def sign_in(client, client_id, github_code="good-alice", client_secret=None):
    """Drive authorize -> GitHub -> callback -> token. Returns (callback redirect query, token response)."""
    verifier, challenge = pkce()
    r = await client.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": LOOPBACK,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "client-state",
        "resource": f"{PUBLIC}/mcp",
    })
    assert r.status_code == 302, r.text
    github_url = urlparse(r.headers["location"])
    assert github_url.netloc == "github.com" and github_url.path == "/login/oauth/authorize"
    gh_query = parse_qs(github_url.query)
    assert gh_query["redirect_uri"] == [f"{PUBLIC}/auth/callback"]

    r = await client.get("/auth/callback", params={"code": github_code, "state": gh_query["state"][0]})
    assert r.status_code == 302
    back = urlparse(r.headers["location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == LOOPBACK
    query = {k: v[0] for k, v in parse_qs(back.query).items()}
    if "code" not in query:
        return query, None
    form = {"grant_type": "authorization_code", "code": query["code"], "redirect_uri": LOOPBACK,
            "client_id": client_id, "code_verifier": verifier, "resource": f"{PUBLIC}/mcp"}
    if client_secret:
        form["client_secret"] = client_secret
    return query, await client.post("/token", data=form)


async def call_tool(client, token, name, arguments):
    return await client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                 "MCP-Protocol-Version": "2025-11-25"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
    )


def test_full_sign_in_flow(provider, kb):
    async def scenario(client):
        # Unauthenticated: 401 pointing at the protected-resource metadata.
        r = await call_tool(client, "nope", "list_sources", {})
        assert r.status_code == 401
        assert "resource_metadata" in r.headers["www-authenticate"]
        meta = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert meta["authorization_servers"] == [f"{PUBLIC}/"] or meta["authorization_servers"] == [PUBLIC]
        assert (await client.get("/.well-known/oauth-authorization-server")).status_code == 200

        r = await register(client)
        assert r.status_code == 201, r.text
        client_id = r.json()["client_id"]
        assert client_id.startswith("kbc.")

        query, r = await sign_in(client, client_id)
        assert query["state"] == "client-state"
        assert r.status_code == 200, r.text
        tokens = r.json()
        assert tokens["scope"] == "kb:read" and tokens["refresh_token"]

        r = await call_tool(client, tokens["access_token"], "grep", {"pattern": "idp\\.example\\.edu"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "idp.example.edu" in body["result"]["content"][0]["text"]

        # Refresh rotates both tokens and rechecks membership.
        r = await client.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                              "refresh_token": tokens["refresh_token"]})
        assert r.status_code == 200, r.text
        assert (await call_tool(client, r.json()["access_token"], "list_sources", {})).status_code == 200

    run(provider, kb, scenario)


def test_code_is_single_use(provider, kb):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        verifier, challenge = pkce()
        r = await client.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": LOOPBACK,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"})
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        r = await client.get("/auth/callback", params={"code": "good-alice", "state": state})
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": LOOPBACK,
                "client_id": client_id, "code_verifier": verifier}
        assert (await client.post("/token", data=form)).status_code == 200
        r = await client.post("/token", data=form)
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"

    run(provider, kb, scenario)


def test_non_member_is_refused(provider, kb):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        query, r = await sign_in(client, client_id, github_code="good-bob")
        assert r is None
        assert query["error"] == "access_denied"
        assert "bob is not a member of uw-it-aca" in query["error_description"]

    run(provider, kb, scenario)


def test_removed_member_loses_access(provider, kb, fake_github, monkeypatch):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        _, r = await sign_in(client, client_id)
        tokens = r.json()
        assert (await call_tool(client, tokens["access_token"], "list_sources", {})).status_code == 200

        fake_github.members.clear()
        # Cached membership still lets the request through...
        assert (await call_tool(client, tokens["access_token"], "list_sources", {})).status_code == 200
        # ...until the cache expires.
        provider._membership.clear()
        assert (await call_tool(client, tokens["access_token"], "list_sources", {})).status_code == 401
        # Refresh rechecks GitHub directly.
        r = await client.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                              "refresh_token": tokens["refresh_token"]})
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"

    run(provider, kb, scenario)


def test_membership_is_cached(provider, kb, fake_github):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        _, r = await sign_in(client, client_id)
        token = r.json()["access_token"]
        calls = fake_github.membership_calls
        for _ in range(3):
            await call_tool(client, token, "list_sources", {})
        assert fake_github.membership_calls == calls

    run(provider, kb, scenario)


def test_confidential_client_uses_derived_secret(provider, kb):
    async def scenario(client):
        reg = (await register(client, method="client_secret_post")).json()
        assert reg["client_secret"]
        _, r = await sign_in(client, reg["client_id"], client_secret=reg["client_secret"])
        assert r.status_code == 200, r.text
        _, r = await sign_in(client, reg["client_id"], client_secret="wrong")
        assert r.status_code == 401

    run(provider, kb, scenario)


def test_vscode_style_registration(provider, kb):
    # Shaped like VS Code's request: several redirect URIs, extra grant types.
    async def scenario(client):
        r = await client.post("/register", json={
            "client_name": "Visual Studio Code",
            "client_uri": "https://code.visualstudio.com",
            "grant_types": ["authorization_code", "refresh_token",
                            "urn:ietf:params:oauth:grant-type:device_code"],
            "response_types": ["code"],
            "redirect_uris": ["https://insiders.vscode.dev/redirect", "https://vscode.dev/redirect",
                              "http://127.0.0.1/", "http://127.0.0.1:33418/",
                              "https://elsewhere.example/redirect"],
            "token_endpoint_auth_method": "none",
            "scope": "kb:read",
        })
        assert r.status_code == 201, r.text
        assert r.json()["redirect_uris"] == [
            "https://insiders.vscode.dev/redirect", "https://vscode.dev/redirect",
            "http://127.0.0.1/", "http://127.0.0.1:33418/",
        ]
        _, r = await sign_in(client, r.json()["client_id"])
        assert r.status_code == 200, r.text

    run(provider, kb, scenario)


def test_disallowed_redirect_uri_rejected(provider, kb):
    async def scenario(client):
        r = await register(client, redirect="https://evil.example/cb")
        assert r.status_code == 400
        assert r.json()["error"] == "invalid_redirect_uri"

    run(provider, kb, scenario)


def test_tampered_tokens_rejected(provider, kb):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        _, r = await sign_in(client, client_id)
        access = r.json()["access_token"]
        # A token signed with another key, and a refresh token used as an access token.
        forged = jwt.encode({"aud": "access", "sub": "42", "login": "alice", "client_id": client_id,
                             "scopes": ["kb:read"], "exp": 9999999999}, "x" * 40, algorithm="HS256")
        assert (await call_tool(client, forged, "list_sources", {})).status_code == 401
        assert (await call_tool(client, r.json()["refresh_token"], "list_sources", {})).status_code == 401
        # Tampering with a client_id breaks its signature.
        assert (await provider.get_client(client_id[:-2] + "xx")) is None
        assert (await call_tool(client, access, "list_sources", {})).status_code == 200

    run(provider, kb, scenario)


def test_expired_access_token_rejected(provider, kb, monkeypatch):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        monkeypatch.setattr(auth_module, "ACCESS_TTL", -10)
        _, r = await sign_in(client, client_id)
        assert (await call_tool(client, r.json()["access_token"], "list_sources", {})).status_code == 401

    run(provider, kb, scenario)


# Every URL the hosted app serves, and whether it may answer without sign-in.
# Only /mcp serves KB content. The rest are the OAuth flow itself, which has
# to be reachable before signing in, plus a contentless health check. A new
# route fails test_route_inventory until it's added here deliberately.
PUBLIC_ROUTES = {
    "/.well-known/oauth-authorization-server",   # OAuth server metadata (RFC 8414)
    "/.well-known/oauth-protected-resource/mcp",  # where to sign in for /mcp (RFC 9728)
    "/register",                                  # client registration; yields no access
    "/authorize",                                 # starts sign-in, redirects to GitHub
    "/auth/callback",                             # GitHub's return; needs our signed state
    "/token",                                     # needs a code or refresh token from sign-in
    "/healthz",                                   # {"ok": bool} only
}
SIGNED_IN_ROUTES = {"/mcp"}


def _paths(routes, prefix=""):
    for r in routes:
        path = prefix + getattr(r, "path", "")
        if getattr(r, "routes", None):
            yield from _paths(r.routes, path)
        else:
            yield path


def test_route_inventory(provider, kb):
    app = build_app(kb, provider)
    assert set(_paths(app.routes)) == PUBLIC_ROUTES | SIGNED_IN_ROUTES


def test_kb_content_requires_sign_in_for_every_method(provider, kb):
    async def scenario(client):
        for method in ("GET", "POST", "PUT", "DELETE", "PATCH"):
            r = await client.request(method, "/mcp", headers={"Accept": "application/json, text/event-stream"})
            assert r.status_code == 401, method
        assert (await client.get("/anything-else")).status_code == 404

    run(provider, kb, scenario)


def test_healthz_is_public(provider, kb):
    async def scenario(client):
        r = await client.get("/healthz")
        assert r.status_code == 200 and r.json() == {"ok": True}

    run(provider, kb, scenario)


@pytest.mark.parametrize("uri, allowed", [
    ("http://127.0.0.1:33418/", True),
    ("http://localhost:5000/callback", True),
    ("http://[::1]:8080/", True),
    ("https://vscode.dev/redirect", True),
    ("https://127.0.0.1/", False),          # loopback only over http, as native clients use
    ("http://127.0.0.1.evil.example/", False),
    ("https://evil.example/cb", False),
])
def test_redirect_policy(uri, allowed):
    assert is_allowed_redirect(uri, ("https://vscode.dev/redirect",)) is allowed


# --- When something goes wrong, access is refused --------------------------


def test_membership_check_error_refuses(provider, kb, fake_github):
    # A GitHub outage during the hourly recheck must not let anyone through,
    # or removed members would regain access whenever GitHub is down.
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        _, r = await sign_in(client, client_id)
        token = r.json()["access_token"]
        provider._membership.clear()  # cache expired
        fake_github.membership_api_down = True
        assert (await call_tool(client, token, "list_sources", {})).status_code == 401

    run(provider, kb, scenario)


def test_membership_check_error_during_refresh_refuses(provider, kb, fake_github):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        _, r = await sign_in(client, client_id)
        fake_github.membership_api_down = True
        refresh = r.json()["refresh_token"]
        form = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh}
        r = await client.post("/token", data=form)
        # Refused, but not as invalid_grant: the refresh token isn't revoked...
        assert r.status_code == 400 and r.json()["error"] == "invalid_request"
        # ...so it works again once GitHub does.
        fake_github.membership_api_down = False
        assert (await client.post("/token", data=form)).status_code == 200

    run(provider, kb, scenario)


def test_callback_rejects_forged_or_expired_state(provider, kb):
    async def scenario(client):
        forged = jwt.encode({"aud": "state", "client_id": "kbc.x", "redirect_uri": LOOPBACK,
                             "explicit": True, "code_challenge": "c", "state": "s",
                             "scopes": ["kb:read"], "exp": 9999999999}, "x" * 40, algorithm="HS256")
        expired = provider._sign("state", {"client_id": "kbc.x", "redirect_uri": LOOPBACK}, ttl=-10)
        for state in (forged, expired, ""):
            r = await client.get("/auth/callback", params={"code": "good-alice", "state": state})
            # No redirect anywhere, so no code can reach a client.
            assert r.status_code == 400 and "location" not in r.headers

    run(provider, kb, scenario)


def test_github_failures_during_sign_in_issue_no_code(provider, kb, fake_github):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        # GitHub rejects the code exchange.
        query, r = await sign_in(client, client_id, github_code="not-a-real-code")
        assert r is None and query["error"] == "server_error"
        # The exchange works but looking up the user fails.
        fake_github.user_api_down = True
        query, r = await sign_in(client, client_id)
        assert r is None and query["error"] == "server_error"
        fake_github.user_api_down = False
        # The membership check fails.
        fake_github.membership_api_down = True
        query, r = await sign_in(client, client_id)
        assert r is None and query["error"] == "server_error"

    run(provider, kb, scenario)


def test_cancelled_github_sign_in_is_access_denied(provider, kb):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        verifier, challenge = pkce()
        r = await client.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": LOOPBACK,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"})
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        # GitHub sends the user back with an error and no code when they cancel.
        r = await client.get("/auth/callback", params={"error": "access_denied", "state": state})
        query = parse_qs(urlparse(r.headers["location"]).query)
        assert query["error"] == ["access_denied"] and "code" not in query

    run(provider, kb, scenario)


def test_refresh_token_only_works_for_its_own_client(provider, kb):
    async def scenario(client):
        alice_client = (await register(client)).json()["client_id"]
        # Registrations are self-describing, so a different client needs
        # different metadata; identical ones would get the same client_id.
        other_client = (await register(client, redirect="http://localhost:5000/")).json()["client_id"]
        assert other_client != alice_client
        _, r = await sign_in(client, alice_client)
        r = await client.post("/token", data={"grant_type": "refresh_token", "client_id": other_client,
                                              "refresh_token": r.json()["refresh_token"]})
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"

    run(provider, kb, scenario)


def test_authorize_refuses_another_resource(provider, kb):
    async def scenario(client):
        client_id = (await register(client)).json()["client_id"]
        _, challenge = pkce()
        r = await client.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": LOOPBACK,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s",
            "resource": "https://elsewhere.example/mcp"})
        # Back to the client with an error, never on to GitHub.
        assert r.status_code == 302
        back = urlparse(r.headers["location"])
        assert f"{back.scheme}://{back.netloc}{back.path}" == LOOPBACK
        query = parse_qs(back.query)
        assert query["error"] == ["invalid_request"] and "unknown resource" in query["error_description"][0]

    run(provider, kb, scenario)


def test_deleted_github_account_is_not_a_member(provider):
    # A token can outlive its GitHub account; a missing account counts as "not a member".
    assert asyncio.run(provider.github.is_org_member(123456789)) is False


def test_unknown_client_ids_are_refused(provider):
    assert asyncio.run(provider.get_client("some-other-client")) is None
    assert asyncio.run(provider.get_client("kbc.not-a-jwt")) is None


def test_short_signing_key_is_refused(provider):
    with pytest.raises(ValueError, match="at least 32 characters"):
        GitHubOAuthProvider(AuthConfig(public_url=PUBLIC, signing_key="too-short"), provider.github)
