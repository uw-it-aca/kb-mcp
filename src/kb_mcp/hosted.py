# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Hosted mode: the MCP server over HTTP, behind GitHub sign-in.

Configured entirely from environment variables, so it maps onto Kubernetes
env vars and External Secrets.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from .auth import DEFAULT_REDIRECT_URIS, AuthConfig, GitHubOAuthProvider
from .github import GitHubClient
from .kb import KB
from .server import build_server


class SettingsError(ValueError):
    pass


def _env(environ, name: str, default: str | None = None) -> str:
    value = environ.get(name, default)
    if not value:
        raise SettingsError(f"environment variable {name} is required")
    return value


def provider_from_env(environ=os.environ) -> GitHubOAuthProvider:
    key = environ.get("GITHUB_APP_PRIVATE_KEY")
    if not key and environ.get("GITHUB_APP_PRIVATE_KEY_FILE"):
        key = Path(environ["GITHUB_APP_PRIVATE_KEY_FILE"]).read_text()
    if not key:
        raise SettingsError("set GITHUB_APP_PRIVATE_KEY or GITHUB_APP_PRIVATE_KEY_FILE")

    public_url = _env(environ, "KB_PUBLIC_URL").rstrip("/")
    extra = tuple(u.strip() for u in environ.get("KB_REDIRECT_URIS", "").split(",") if u.strip())
    config = AuthConfig(
        public_url=public_url,
        signing_key=_env(environ, "KB_SIGNING_KEY"),
        redirect_uris=DEFAULT_REDIRECT_URIS + extra,
    )
    github = GitHubClient(
        org=_env(environ, "GITHUB_ORG"),
        app_id=_env(environ, "GITHUB_APP_ID"),
        client_id=_env(environ, "GITHUB_APP_CLIENT_ID"),
        client_secret=_env(environ, "GITHUB_APP_CLIENT_SECRET"),
        private_key=key,
        web_url=environ.get("GITHUB_URL", "https://github.com"),
        api_url=environ.get("GITHUB_API_URL", "https://api.github.com"),
    )
    return GitHubOAuthProvider(config, github)


def build_app(kb: KB, provider: GitHubOAuthProvider) -> Starlette:
    mcp = build_server(kb, auth=provider)
    public = urlparse(provider.config.public_url)
    host = public.netloc
    return mcp.streamable_http_app(
        # Stateless JSON: each MCP call is one plain request and response, so
        # replicas need no shared session state and proxies with request
        # timeouts never see a long-lived stream.
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[host, "localhost:*", "127.0.0.1:*"],
            allowed_origins=[f"{public.scheme}://{host}"],
        ),
    )
