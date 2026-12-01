# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""The GitHub calls behind sign-in: the user's OAuth leg, and org membership checks.

Membership is checked with the GitHub App's own installation token, not the
user's, so it works whether or not the user has a current SAML SSO session.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx2
import jwt


class GitHubError(Exception):
    pass


@dataclass(frozen=True)
class GitHubUser:
    id: int
    login: str


@dataclass(frozen=True)
class RepoInfo:
    full_name: str
    default_branch: str
    description: str


class GitHubClient:
    def __init__(
        self,
        *,
        org: str,
        app_id: str,
        client_id: str,
        client_secret: str,
        private_key: str,
        web_url: str = "https://github.com",
        api_url: str = "https://api.github.com",
        transport: httpx2.AsyncBaseTransport | None = None,
    ):
        self.org = org
        self.app_id = app_id
        self.client_id = client_id
        self._client_secret = client_secret
        self._private_key = private_key
        self.web_url = web_url.rstrip("/")
        self.api_url = api_url.rstrip("/")
        self._http = httpx2.AsyncClient(
            transport=transport, timeout=15,
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        )
        self._installation_token: tuple[str, float] | None = None

    def authorize_url(self, redirect_uri: str, state: str) -> str:
        query = urlencode({"client_id": self.client_id, "redirect_uri": redirect_uri, "state": state})
        return f"{self.web_url}/login/oauth/authorize?{query}"

    async def exchange_code(self, code: str, redirect_uri: str) -> str:
        """Trade the callback's code for a user token. The token is used once, to identify the user."""
        r = await self._http.post(
            f"{self.web_url}/login/oauth/access_token",
            data={
                "client_id": self.client_id,
                "client_secret": self._client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Accept": "application/json"},
        )
        body = r.json() if r.status_code == 200 else {}
        if "access_token" not in body:
            raise GitHubError(f"code exchange failed: {r.status_code} {body.get('error', '')}")
        return body["access_token"]

    async def current_user(self, user_token: str) -> GitHubUser:
        r = await self._http.get(f"{self.api_url}/user", headers={"Authorization": f"Bearer {user_token}"})
        if r.status_code != 200:
            raise GitHubError(f"GET /user failed: {r.status_code}")
        body = r.json()
        return GitHubUser(id=int(body["id"]), login=body["login"])

    async def repo_info(self, repo: str) -> RepoInfo:
        """Default branch and description of a repo the App's installation can read."""
        token = await self.installation_token()
        r = await self._http.get(f"{self.api_url}/repos/{repo}", headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 404:
            raise GitHubError(
                f"the GitHub App's installation on {self.org} can't see {repo}: give the App "
                f"Contents: read and add {repo} to its installation's selected repositories"
            )
        if r.status_code != 200:
            raise GitHubError(f"GET /repos/{repo} failed: {r.status_code}")
        body = r.json()
        return RepoInfo(body["full_name"], body["default_branch"], body.get("description") or "")

    async def is_org_member(self, user_id: int) -> bool:
        """Membership by numeric ID: logins can be renamed, then re-registered by someone else."""
        token = await self.installation_token()
        auth = {"Authorization": f"Bearer {token}"}
        r = await self._http.get(f"{self.api_url}/user/{user_id}", headers=auth)
        if r.status_code == 404:
            return False
        if r.status_code != 200:
            raise GitHubError(f"GET /user/{user_id} failed: {r.status_code}")
        login = r.json()["login"]
        r = await self._http.get(f"{self.api_url}/orgs/{self.org}/members/{login}", headers=auth)
        if r.status_code == 204:
            return True
        if r.status_code == 404:
            return False
        raise GitHubError(f"org membership check failed: {r.status_code}")

    async def installation_token(self) -> str:
        """A token for the App's installation on the org, cached until shortly before it expires."""
        if self._installation_token and self._installation_token[1] > time.time() + 300:
            return self._installation_token[0]
        now = int(time.time())
        app_jwt = jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": self.app_id}, self._private_key, algorithm="RS256"
        )
        auth = {"Authorization": f"Bearer {app_jwt}"}
        r = await self._http.get(f"{self.api_url}/orgs/{self.org}/installation", headers=auth)
        if r.status_code != 200:
            raise GitHubError(f"GitHub App is not installed on org {self.org}: {r.status_code}")
        installation_id = r.json()["id"]
        r = await self._http.post(f"{self.api_url}/app/installations/{installation_id}/access_tokens", headers=auth)
        if r.status_code != 201:
            raise GitHubError(f"installation token request failed: {r.status_code}")
        body = r.json()
        expires = time.time() + 3600  # GitHub's lifetime; parsing expires_at isn't worth it
        self._installation_token = (body["token"], expires)
        return body["token"]
