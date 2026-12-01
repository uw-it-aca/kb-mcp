# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Keep a server-owned clone of a GitHub repo current.

A full single-branch clone. Not a partial (blob:none) one: there, checking out
a new commit downloads file contents on demand, which would need the token and
the network while the working tree is locked. Here `fetch` brings everything,
and `reset` is purely local. The access token reaches git through
GIT_CONFIG_* environment variables, so it never appears in a command line
(visible in the process list) or in the clone's .git/config.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path

log = logging.getLogger(__name__)

GIT_TIMEOUT = 300


class SyncError(Exception):
    pass


class RepoSync:
    def __init__(self, repo: str, data_dir: Path, web_url: str = "https://github.com"):
        self.repo = repo
        self.web_url = web_url.rstrip("/")
        self.dir = Path(data_dir) / repo.replace("/", "__")

    @property
    def url(self) -> str:
        return f"{self.web_url}/{self.repo}.git"

    def head(self) -> str | None:
        if not (self.dir / ".git").is_dir():
            return None
        try:
            return self._git("rev-parse", "HEAD", cwd=self.dir).strip()
        except SyncError:
            return None

    def update(self, branch: str, token: str | None = None,
               lock: contextlib.AbstractContextManager | None = None) -> bool:
        """Clone or fast-forward to the remote branch. Returns True if HEAD moved.

        `lock` is held only while the working tree changes, so readers never see
        a half-updated checkout but aren't blocked during the network fetch.
        """
        lock = lock or threading.Lock()
        before = self.head()
        if before is None or self._current_branch() != branch:
            self._clone(branch, token, lock)
        else:
            self._git("fetch", "--no-tags", "--prune", "origin", branch, cwd=self.dir, token=token)
            with lock:
                # Local only: everything it needs arrived with the fetch.
                self._git("reset", "--hard", "--quiet", "FETCH_HEAD", cwd=self.dir, offline=True)
        after = self.head()
        if after != before:
            log.info("%s: %s -> %s", self.repo, (before or "none")[:7], (after or "none")[:7])
        return after != before

    def _clone(self, branch: str, token: str | None, lock) -> None:
        tmp = self.dir.with_name(self.dir.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.parent.mkdir(parents=True, exist_ok=True)
        self._git("clone", "--quiet", "--no-tags", "--single-branch",
                  "--branch", branch, self.url, str(tmp), token=token)
        with lock:
            shutil.rmtree(self.dir, ignore_errors=True)
            tmp.rename(self.dir)

    def _current_branch(self) -> str | None:
        try:
            return self._git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.dir).strip()
        except SyncError:
            return None

    def _git(self, *args: str, cwd: Path | None = None, token: str | None = None,
             offline: bool = False) -> str:
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            # A server-owned clone runs no hooks and no fsmonitor, whatever the repo says.
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": "/dev/null",
            "GIT_CONFIG_KEY_1": "core.fsmonitor",
            "GIT_CONFIG_VALUE_1": "false",
        }
        if offline:
            env["GIT_NO_LAZY_FETCH"] = "1"
        if token:
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env["GIT_CONFIG_COUNT"] = "3"
            env["GIT_CONFIG_KEY_2"] = f"http.{self.web_url}/.extraheader"
            env["GIT_CONFIG_VALUE_2"] = f"AUTHORIZATION: basic {basic}"
        try:
            return subprocess.run(
                ["git", *args], cwd=cwd, env=env, capture_output=True, text=True,
                check=True, timeout=GIT_TIMEOUT,
            ).stdout
        except subprocess.CalledProcessError as e:
            # git's own messages don't include the header, but scrub anyway.
            detail = (e.stderr or "").strip().replace(token or "\0", "***")
            raise SyncError(f"git {args[0]} {self.repo} failed: {detail}") from None
        except subprocess.TimeoutExpired:
            raise SyncError(f"git {args[0]} {self.repo} timed out") from None
