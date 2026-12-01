# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Hosted-mode sync: a local bare repo stands in for GitHub's git server."""

import asyncio
import base64
import subprocess

import httpx2
import pytest

from kb_mcp.auth import AuthConfig, GitHubOAuthProvider
from kb_mcp.github import GitHubClient, GitHubError
from kb_mcp.hosted import SettingsError, SyncSettings, build_app, sync_settings_from_env, synced_config
from kb_mcp.kb import KB
from kb_mcp.redact import redact
from kb_mcp.sync import RepoSync, SyncError

from .conftest import git, make_repo
from .test_auth import ORG, FakeGitHub, fake_github  # noqa: F401 (fixture)

REPO = f"{ORG}/kb"


@pytest.fixture
def remote(tmp_path):
    """A bare 'GitHub' repo at <base>/uw-it-aca/kb.git plus a working copy to push from."""
    work = make_repo(tmp_path / "work", {"README.md": "# KB\n\nHow it all fits.\n",
                                         "docs/deploy.md": "# Deploy\n\nFlux reconciles every 5 minutes.\n"})
    base = tmp_path / "github"
    bare = base / ORG / "kb.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    git(bare, "config", "uploadpack.allowFilter", "true")
    git(work, "remote", "add", "origin", str(bare))
    return base, work


def push(work, rel, text, message="update"):
    p = work / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    git(work, "add", "-A")
    git(work, "commit", "-qm", message)
    git(work, "push", "-q", "origin", "HEAD:main")


def test_clone_then_fast_forward(remote, tmp_path):
    base, work = remote
    rs = RepoSync(REPO, tmp_path / "data", web_url=f"file://{base}")
    assert rs.head() is None
    assert rs.update("main") is True
    assert (rs.dir / "docs/deploy.md").read_text().startswith("# Deploy")
    # A full clone (not partial), and no temp dir left behind.
    assert subprocess.run(["git", "-C", str(rs.dir), "config", "remote.origin.partialclonefilter"],
                          capture_output=True, text=True).stdout.strip() == ""
    assert not (tmp_path / "data" / (rs.dir.name + ".tmp")).exists()

    assert rs.update("main") is False
    push(work, "docs/new.md", "# New\n")
    assert rs.update("main") is True
    assert (rs.dir / "docs/new.md").exists()


def test_checkout_after_fetch_needs_no_network(remote, tmp_path, monkeypatch):
    # Regression: with a partial clone, `reset` downloaded file contents on
    # demand, without the token (GitHub refused) and while holding the lock.
    base, work = remote
    rs = RepoSync(REPO, tmp_path / "data", web_url=f"file://{base}")
    rs.update("main")
    push(work, "docs/deploy.md", "# Deploy\n\nChanged after the first clone.\n")

    real_git = RepoSync._git

    def git_with_remote_gone_for_reset(self, *args, **kwargs):
        if args[0] == "reset":
            (base / ORG).rename(base / "gone")  # any network access now fails
        return real_git(self, *args, **kwargs)

    monkeypatch.setattr(RepoSync, "_git", git_with_remote_gone_for_reset)
    assert rs.update("main") is True
    assert "Changed after the first clone" in (rs.dir / "docs/deploy.md").read_text()


def test_branch_change_reclones(remote, tmp_path):
    base, work = remote
    rs = RepoSync(REPO, tmp_path / "data", web_url=f"file://{base}")
    rs.update("main")
    git(work, "push", "-q", "origin", "HEAD:trunk")
    rs.update("trunk")
    assert subprocess.run(["git", "-C", str(rs.dir), "rev-parse", "--abbrev-ref", "HEAD"],
                          capture_output=True, text=True).stdout.strip() == "trunk"


def test_failed_fetch_keeps_last_copy(remote, tmp_path):
    base, _ = remote
    rs = RepoSync(REPO, tmp_path / "data", web_url=f"file://{base}")
    rs.update("main")
    head = rs.head()
    rs.web_url = f"file://{tmp_path}/nowhere"
    subprocess.run(["git", "-C", str(rs.dir), "remote", "set-url", "origin", rs.url], check=True)
    with pytest.raises(SyncError, match="git fetch uw-it-aca/kb failed"):
        rs.update("main")
    assert rs.head() == head and (rs.dir / "README.md").exists()


def test_token_goes_through_env_not_argv(tmp_path, monkeypatch):
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"], seen["env"] = args, kwargs["env"]
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rs = RepoSync(REPO, tmp_path / "data")
    rs._git("fetch", "origin", "main", cwd=tmp_path, token="ghs_secret")
    assert not any("ghs_secret" in a for a in seen["args"])
    header = base64.b64encode(b"x-access-token:ghs_secret").decode()
    env = seen["env"]
    assert env["GIT_CONFIG_KEY_2"] == "http.https://github.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_2"] == f"AUTHORIZATION: basic {header}"
    assert env["GIT_CONFIG_KEY_0"] == "core.hooksPath" and env["GIT_TERMINAL_PROMPT"] == "0"


def _github(fake, base):
    return GitHubClient(org=ORG, app_id="123", client_id="Iv1.test", client_secret="shh",
                        private_key=fake.private_pem, web_url=f"file://{base}",
                        transport=httpx2.MockTransport(fake.handler))


def test_hosted_app_syncs_before_serving(remote, tmp_path, fake_github):  # noqa: F811
    base, work = remote
    fake_github.repos[REPO] = {"full_name": REPO, "default_branch": "main",
                               "description": "Shared architecture reference"}
    github = _github(fake_github, base)
    provider = GitHubOAuthProvider(AuthConfig(public_url="https://kb.test", signing_key="k" * 40), github)
    settings = SyncSettings(REPO, tmp_path / "data", interval=3600)
    config, rs = synced_config(settings, github)
    kb = KB(config)
    app = build_app(kb, provider, (rs, settings.interval))

    async def main():
        async with app.router.lifespan_context(app):
            assert kb.index.files("kb") == ["README.md", "docs/deploy.md"]
            assert "Shared architecture reference" in kb.list_sources()
            assert "Flux" in kb.search("reconciles")

            push(work, "docs/runbook.md", "# Runbook\n\nRestart the zorblax daemon.\n")
            from kb_mcp.hosted import sync_once
            assert await sync_once(kb, rs, github) is True
            assert "docs/runbook.md" in kb.search("zorblax")
            # History works on the partial clone without fetching contents.
            assert "    docs/deploy.md" in kb.recent_changes()

    asyncio.run(main())


def test_hosted_startup_fails_when_app_cant_see_repo(remote, tmp_path, fake_github):  # noqa: F811
    base, _ = remote
    github = _github(fake_github, base)
    provider = GitHubOAuthProvider(AuthConfig(public_url="https://kb.test", signing_key="k" * 40), github)
    config, rs = synced_config(SyncSettings(REPO, tmp_path / "data", 3600), github)
    kb = KB(config)
    app = build_app(kb, provider, (rs, 3600))

    async def main():
        async with app.router.lifespan_context(app):
            pass

    with pytest.raises(GitHubError, match="Contents: read"):
        asyncio.run(main())


def test_sync_settings(fake_github):  # noqa: F811
    github = _github(fake_github, "/x")
    assert sync_settings_from_env(github, {}) is None
    s = sync_settings_from_env(github, {"KB_REPO": REPO, "KB_SYNC_INTERVAL": "5"})
    assert s.repo == REPO and s.interval == 30  # floor, so a typo can't hammer GitHub
    with pytest.raises(SettingsError, match="must belong to GITHUB_ORG"):
        sync_settings_from_env(github, {"KB_REPO": "someone-else/kb"})
    with pytest.raises(SettingsError, match="owner/name"):
        sync_settings_from_env(github, {"KB_REPO": "kb"})


# --- redaction --------------------------------------------------------------


@pytest.mark.parametrize("text, rule", [
    ("token: ghp_" + "a" * 36, "github-token"),
    ("pat github_pat_" + "B" * 60, "github-token"),
    ("aws AKIAABCDEFGHIJKLMNOP", "aws-access-key"),
    ("key=AIza" + "x" * 35, "google-api-key"),
    ("xoxb-1234567890-abcdef", "slack-token"),
    ("Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJlZm9v", "jwt"),
])
def test_redacts_single_line_secrets(text, rule):
    out, findings = redact(f"before\n{text}\nafter")
    assert f"[REDACTED:{rule}]" in out
    assert [(f.rule, f.line) for f in findings] == [(rule, 2)]
    assert out.count("\n") == 2


def test_redacts_private_key_block_keeping_lines():
    text = "a\n-----BEGIN RSA PRIVATE KEY-----\nMIIabc\nxyz\n-----END RSA PRIVATE KEY-----\nb"
    out, findings = redact(text)
    assert out.splitlines() == ["a"] + ["[REDACTED:private-key]"] * 4 + ["b"]
    assert [(f.rule, f.line) for f in findings] == [("private-key", 2)]


def test_redacts_only_password_in_url():
    out, _ = redact("db: postgres://app:s3cretpw@db.internal:5432/x")
    assert out == "db: postgres://app:[REDACTED:url-password]@db.internal:5432/x"


@pytest.mark.parametrize("text", [
    "Use a GitHub token (ghp_...) from your settings.",
    "git clone https://github.com/uw-it-aca/kb.git",
    "email me@example.com",
    "-----BEGIN CERTIFICATE-----",
])
def test_leaves_ordinary_text_alone(text):
    assert redact(text) == (text, [])


def test_secrets_never_reach_tools(kb, repos):
    glue, _ = repos
    (glue / "docs" / "oops.md").write_text("# Oops\n\nadmin token ghp_" + "z" * 36 + " leaked\n")
    kb.index.refresh(force=True)
    assert "ghp_" not in kb.read_file("glue", "docs/oops.md")
    assert "ghp_" not in kb.grep("leaked")
    assert "ghp_" not in kb.search("leaked")
    assert "[REDACTED:github-token]" in kb.read_file("glue", "docs/oops.md")
