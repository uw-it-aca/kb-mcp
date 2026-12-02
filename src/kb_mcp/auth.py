# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""OAuth for the hosted server: kb-mcp is its own authorization server and
delegates the actual sign-in to GitHub.

Everything it issues (client registrations, the GitHub round-trip state,
authorization codes, access and refresh tokens) is a signed JWT, so no store is
needed and any replica can verify any token. Access is "member of the GitHub
org", checked with the GitHub App's token and cached for MEMBERSHIP_TTL.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import jwt
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .github import GitHubClient, GitHubError

log = logging.getLogger(__name__)

SCOPE = "kb:read"
CALLBACK_PATH = "/auth/callback"

STATE_TTL = 600
CODE_TTL = 300
ACCESS_TTL = 8 * 3600
REFRESH_TTL = 90 * 86400
MEMBERSHIP_TTL = 3600

# Where a dynamically registered client may receive its code. Loopback covers
# VS Code and other desktop clients; anything else must be listed explicitly,
# so nobody can register a client that sends a signed-in user's code elsewhere.
DEFAULT_REDIRECT_URIS = ("https://vscode.dev/redirect", "https://insiders.vscode.dev/redirect")


def is_allowed_redirect(uri: str, extra: tuple[str, ...]) -> bool:
    if uri in extra:
        return True
    u = urlparse(uri)
    if u.scheme != "http" or not u.hostname:
        return False
    if u.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(u.hostname).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class AuthConfig:
    public_url: str  # e.g. https://kb.example.uw.edu, no trailing slash
    signing_key: str
    redirect_uris: tuple[str, ...] = DEFAULT_REDIRECT_URIS

    @property
    def resource_url(self) -> str:
        return f"{self.public_url}/mcp"

    @property
    def callback_url(self) -> str:
        return f"{self.public_url}{CALLBACK_PATH}"


class GitHubOAuthProvider:
    """Implements the MCP SDK's OAuthAuthorizationServerProvider protocol."""

    def __init__(self, config: AuthConfig, github: GitHubClient):
        if len(config.signing_key) < 32:
            raise ValueError("signing key must be at least 32 characters")
        self.config = config
        self.github = github
        self._key = config.signing_key.encode()
        self._membership: dict[int, tuple[bool, float]] = {}
        self._used_codes: dict[str, float] = {}

    # --- signed values -------------------------------------------------------

    def _sign(self, kind: str, claims: dict, ttl: int) -> str:
        now = int(time.time())
        return jwt.encode({**claims, "aud": kind, "iat": now, "exp": now + ttl}, self._key, algorithm="HS256")

    def _verify(self, kind: str, token: str) -> dict | None:
        try:
            return jwt.decode(token, self._key, algorithms=["HS256"], audience=kind)
        except jwt.PyJWTError:
            return None

    def _client_secret(self, client_id: str) -> str:
        return hmac.new(self._key, f"client-secret:{client_id}".encode(), hashlib.sha256).hexdigest()

    # --- client registration ---------------------------------------------------

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Clients often offer several redirect URIs (VS Code sends web and
        # loopback ones). Keep the allowed ones rather than refusing the whole
        # registration; the response tells the client which were accepted.
        uris = client_info.redirect_uris or []
        allowed = [u for u in uris if is_allowed_redirect(str(u), self.config.redirect_uris)]
        dropped = [str(u) for u in uris if u not in allowed]
        if not allowed:
            log.warning("refused client registration %r: no allowed redirect URI in %s",
                        client_info.client_name, [str(u) for u in uris])
            raise RegistrationError("invalid_redirect_uri", f"no allowed redirect URI in {dropped}")
        if dropped:
            log.info("client registration %r: dropped redirect URIs %s", client_info.client_name, dropped)
        client_info.redirect_uris = allowed
        # The SDK returns this same object to the client after this call, so
        # replacing the random client_id with a signed copy of the registration
        # makes the client self-describing and nothing has to be stored.
        registration = client_info.model_dump(
            mode="json", exclude_none=True,
            include={"redirect_uris", "token_endpoint_auth_method", "grant_types",
                     "response_types", "scope", "client_name", "client_id_issued_at"},
        )
        client_id = "kbc." + jwt.encode({"aud": "client", **registration}, self._key, algorithm="HS256")
        client_info.client_id = client_id
        if client_info.client_secret is not None:
            client_info.client_secret = self._client_secret(client_id)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not client_id.startswith("kbc."):
            return None
        claims = self._verify_no_exp("client", client_id[4:])
        if claims is None:
            return None
        claims.pop("aud", None)
        secret = None
        if claims.get("token_endpoint_auth_method", "client_secret_post") != "none":
            secret = self._client_secret(client_id)
        return OAuthClientInformationFull.model_validate(
            {**claims, "client_id": client_id, "client_secret": secret, "client_secret_expires_at": 0 if secret else None}
        )

    def _verify_no_exp(self, kind: str, token: str) -> dict | None:
        try:
            return jwt.decode(token, self._key, algorithms=["HS256"], audience=kind,
                              options={"require": [], "verify_exp": False})
        except jwt.PyJWTError:
            return None

    # --- authorization: client -> us -> GitHub -> us -> client ----------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource not in (None, self.config.resource_url):
            raise AuthorizeError("invalid_request", f"unknown resource {params.resource}")
        state = self._sign("state", {
            "client_id": client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "explicit": params.redirect_uri_provided_explicitly,
            "code_challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or [SCOPE],
        }, STATE_TTL)
        return self.github.authorize_url(self.config.callback_url, state)

    async def handle_callback(self, request: Request) -> Response:
        """GitHub redirects here after the user signs in (CALLBACK_PATH)."""
        s = self._verify("state", request.query_params.get("state", ""))
        if s is None:
            return HTMLResponse("Sign-in link expired or invalid. Start again from your assistant.", 400)

        def back_to_client(**params) -> Response:
            return RedirectResponse(construct_redirect_uri(s["redirect_uri"], state=s["state"], **params), 302)

        if "code" not in request.query_params:
            return back_to_client(error="access_denied",
                                  error_description=request.query_params.get("error", "GitHub sign-in was cancelled"))
        try:
            user_token = await self.github.exchange_code(request.query_params["code"], self.config.callback_url)
            user = await self.github.current_user(user_token)
            member = await self._is_member(user.id, fresh=True)
        except GitHubError as e:
            log.warning("sign-in failed: %s", e)
            return back_to_client(error="server_error", error_description="GitHub sign-in failed")
        if not member:
            log.warning("rejected GitHub user id=%s login=%s: not a member of %s", user.id, user.login, self.github.org)
            return back_to_client(error="access_denied",
                                  error_description=f"{user.login} is not a member of {self.github.org}")
        log.info("signed in GitHub user id=%s login=%s", user.id, user.login)
        code = self._sign("code", {
            "client_id": s["client_id"],
            "redirect_uri": s["redirect_uri"],
            "explicit": s["explicit"],
            "code_challenge": s["code_challenge"],
            "scopes": s["scopes"],
            "sub": str(user.id),
            "login": user.login,
            "nonce": secrets.token_urlsafe(16),
        }, CODE_TTL)
        return back_to_client(code=code)

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        c = self._verify("code", authorization_code)
        if c is None or c["client_id"] != client.client_id or authorization_code in self._used_codes:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=c["scopes"],
            expires_at=c["exp"],
            client_id=c["client_id"],
            code_challenge=c["code_challenge"],
            redirect_uri=AnyUrl(c["redirect_uri"]),
            redirect_uri_provided_explicitly=c["explicit"],
            resource=self.config.resource_url,
            subject=c["sub"],
        )

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        # Codes are signed, not stored, so single use is enforced per replica
        # only; PKCE is what stops a leaked code being redeemed by someone else.
        now = time.time()
        self._used_codes = {k: v for k, v in self._used_codes.items() if v > now}
        self._used_codes[authorization_code.code] = authorization_code.expires_at
        login = (self._verify("code", authorization_code.code) or {}).get("login", "")
        return self._issue(client.client_id, authorization_code.subject, login, authorization_code.scopes)

    # --- tokens ------------------------------------------------------------------

    def _issue(self, client_id: str, sub: str, login: str, scopes: list[str]) -> OAuthToken:
        claims = {"sub": sub, "login": login, "client_id": client_id, "scopes": scopes}
        return OAuthToken(
            access_token=self._sign("access", claims, ACCESS_TTL),
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            refresh_token=self._sign("refresh", claims, REFRESH_TTL),
            scope=" ".join(scopes),
        )

    async def load_refresh_token(self, client, refresh_token: str):
        r = self._verify("refresh", refresh_token)
        if r is None or r["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=r["client_id"], scopes=r["scopes"],
                            expires_at=r["exp"], resource=self.config.resource_url, subject=r["sub"])

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        try:
            member = await self._is_member(int(refresh_token.subject), fresh=True)
        except GitHubError as e:
            # Refuse, but not with invalid_grant: the refresh token is still
            # good once GitHub answers again.
            log.warning("membership check failed, refusing refresh: %s", e)
            raise TokenError("invalid_request", "couldn't check organization membership; try again shortly") from None
        if not member:
            raise TokenError("invalid_grant", "no longer a member of the organization")
        login = (self._verify("refresh", refresh_token.token) or {}).get("login", "")
        return self._issue(client.client_id, refresh_token.subject, login, scopes or refresh_token.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        a = self._verify("access", token)
        if a is None:
            return None
        try:
            if not await self._is_member(int(a["sub"])):
                return None
        except GitHubError as e:
            log.warning("membership check failed, refusing request: %s", e)
            return None
        return AccessToken(token=token, client_id=a["client_id"], scopes=a["scopes"], expires_at=a["exp"],
                           resource=self.config.resource_url, subject=a["sub"], claims={"login": a["login"]})

    async def revoke_token(self, token) -> None:
        # Revocation isn't advertised: tokens are stateless. Removing someone
        # from the org cuts them off within MEMBERSHIP_TTL.
        return None

    async def _is_member(self, user_id: int, fresh: bool = False) -> bool:
        cached = self._membership.get(user_id)
        if cached and not fresh and cached[1] > time.time():
            return cached[0]
        member = await self.github.is_org_member(user_id)
        self._membership[user_id] = (member, time.time() + MEMBERSHIP_TTL)
        return member
