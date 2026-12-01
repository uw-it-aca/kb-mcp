# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Hosted mode: the MCP server over HTTP, behind GitHub sign-in.

Configured entirely from environment variables, so it maps onto Kubernetes
env vars and External Secrets. With KB_REPO set, the server keeps its own clone
of that repo, synced through the GitHub App, instead of reading a mounted checkout.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import anyio
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from .auth import DEFAULT_REDIRECT_URIS, AuthConfig, GitHubOAuthProvider
from .config import DEFAULT_INCLUDE, Config, SourceConfig
from .github import GitHubClient, GitHubError
from .kb import KB
from .server import build_server
from .sync import RepoSync, SyncError

log = logging.getLogger(__name__)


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


@dataclass(frozen=True)
class SyncSettings:
    repo: str  # owner/name
    data_dir: Path
    interval: float


def sync_settings_from_env(github: GitHubClient, environ=os.environ) -> SyncSettings | None:
    repo = environ.get("KB_REPO", "").strip()
    if not repo:
        return None
    owner, _, name = repo.partition("/")
    if not name or "/" in name:
        raise SettingsError(f"KB_REPO must be owner/name, not {repo!r}")
    if owner.lower() != github.org.lower():
        raise SettingsError(f"KB_REPO {repo} must belong to GITHUB_ORG {github.org}, where the App is installed")
    try:
        interval = float(environ.get("KB_SYNC_INTERVAL", "300"))
    except ValueError:
        raise SettingsError("KB_SYNC_INTERVAL must be a number of seconds") from None
    return SyncSettings(repo, Path(environ.get("KB_DATA_DIR", "/tmp/kb-mcp")), max(interval, 30))


def synced_config(settings: SyncSettings, github: GitHubClient) -> tuple[Config, RepoSync]:
    """The KB config for a synced repo: one glue source at the clone's path, cloned later."""
    rs = RepoSync(settings.repo, settings.data_dir, web_url=github.web_url)
    source = SourceConfig(
        name=settings.repo.split("/", 1)[1], role="glue", path=rs.dir,
        include=tuple(DEFAULT_INCLUDE["glue"]),
    )
    return Config(sources=(source,)), rs


async def sync_once(kb: KB, rs: RepoSync, github: GitHubClient) -> bool:
    """Fetch the repo through the App and re-index if it changed. Returns whether it did."""
    info = await github.repo_info(rs.repo)
    token = await github.installation_token()
    changed = await anyio.to_thread.run_sync(rs.update, info.default_branch, token, kb.index.lock)
    for src in kb.sources:
        if src.root == rs.dir and src.cfg.description != info.description:
            src.cfg = dataclasses.replace(src.cfg, description=info.description)
    if changed:
        await anyio.to_thread.run_sync(lambda: kb.index.refresh(force=True))
    return changed


def build_app(kb: KB, provider: GitHubOAuthProvider, sync: tuple[RepoSync, float] | None = None) -> Starlette:
    mcp = build_server(kb, auth=provider)
    public = urlparse(provider.config.public_url)
    host = public.netloc
    app = mcp.streamable_http_app(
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
    if sync is not None:
        _add_sync(app, kb, provider.github, *sync)
    return app


def _add_sync(app: Starlette, kb: KB, github: GitHubClient, rs: RepoSync, interval: float) -> None:
    """Sync once before serving (a misconfigured App fails startup), then every `interval`."""
    inner = app.router.lifespan_context

    async def loop():
        while True:
            await anyio.sleep(interval)
            try:
                await sync_once(kb, rs, github)
            except (GitHubError, SyncError) as e:
                # Keep serving the last good copy; readiness stays up.
                log.warning("sync failed, serving %s: %s", (rs.head() or "nothing")[:7], e)

    @contextlib.asynccontextmanager
    async def lifespan(a):
        # Before the SDK's lifespan, so a failure surfaces as itself rather
        # than wrapped in its task group's ExceptionGroup.
        await sync_once(kb, rs, github)
        kb.index.refresh(force=True)
        log.info("%s: %d files indexed", rs.repo, len(kb.index.files(kb.sources[0].name)))
        async with inner(a) as state:
            async with anyio.create_task_group() as tg:
                tg.start_soon(loop)
                yield state
                tg.cancel_scope.cancel()

    app.router.lifespan_context = lifespan
