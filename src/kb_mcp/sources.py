# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""A source is one repo checkout: which of its files are in the KB, and its git metadata.

Files are listed through git (tracked, plus untracked files that aren't ignored),
never by walking the directory, so anything a repo's .gitignore keeps out of git,
such as local credential files, also stays out of the KB.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from .config import SourceConfig

MAX_FILE_BYTES = 2_000_000
GIT_TIMEOUT = 30


def glob_to_regex(pattern: str) -> re.Pattern:
    """Compile a repo-relative glob. `**` spans directories, `*` and `?` don't.

    Patterns are anchored at the repo root: `README*` matches only the top-level README.
    """
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == len(pattern):
            out.append("(?:/.*)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


@dataclass(frozen=True)
class Commit:
    sha: str
    date: str
    author: str
    subject: str
    files: tuple[str, ...] = ()


class Source:
    def __init__(self, cfg: SourceConfig):
        self.cfg = cfg
        self.name = cfg.name
        self.root = cfg.path
        self._include = [glob_to_regex(p) for p in cfg.include]
        self._exclude = [glob_to_regex(p) for p in cfg.exclude]
        self._listed: frozenset[str] = frozenset()

    def matches(self, rel: str) -> bool:
        return any(r.match(rel) for r in self._include) and not any(
            r.match(rel) for r in self._exclude
        )

    @cached_property
    def is_git(self) -> bool:
        try:
            out = self._git("rev-parse", "--show-toplevel")
        except (OSError, subprocess.SubprocessError):
            return False
        return Path(out.strip()).resolve() == self.root

    def list_files(self) -> list[str]:
        """Repo-relative paths (posix) of every file in the KB for this source, sorted."""
        if not self.is_git:
            return []
        out = self._git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
        files = set()
        for rel in out.split("\0"):
            if rel and self.matches(rel) and self._safe_file(rel) is not None:
                files.add(rel)
        self._listed = frozenset(files)
        return sorted(files)

    def read_text(self, rel: str) -> str | None:
        """File contents, or None if it's not a KB file, is binary or too large.

        Only files returned by the latest list_files() count, so a path that
        matches the globs but is gitignored can't be read by naming it.
        """
        if rel not in self._listed:
            return None
        p = self._safe_file(rel)
        if p is None:
            return None
        data = p.read_bytes()
        if b"\0" in data[:8192]:
            return None
        return data.decode("utf-8", errors="replace")

    def fingerprint(self, files: list[str]) -> str:
        h = hashlib.sha256()
        for rel in files:
            try:
                st = (self.root / rel).stat()
            except OSError:
                continue
            h.update(f"{rel}\0{st.st_mtime_ns}\0{st.st_size}\n".encode())
        return h.hexdigest()

    def head(self) -> Commit | None:
        commits = self.log(1, filter_files=False)
        return commits[0] if commits else None

    def log(self, limit: int, filter_files: bool = True) -> list[Commit]:
        """Newest commits. With filter_files, only commits touching KB files, and only those files."""
        if not self.is_git:
            return []
        # Over-fetch when filtering, since many commits in an app repo touch only code.
        n = limit if not filter_files else max(limit * 10, 50)
        try:
            out = self._git(
                "log", f"-n{n}", "--no-merges", "--name-only",
                "--format=%x1e%h%x1f%cI%x1f%an%x1f%s",
            )
        except subprocess.CalledProcessError:
            return []  # e.g. a repo with no commits yet
        commits = []
        for chunk in out.split("\x1e"):
            if not chunk.strip():
                continue
            header, _, names = chunk.partition("\n")
            sha, date, author, subject = (header.split("\x1f") + ["", "", "", ""])[:4]
            files = tuple(f for f in names.splitlines() if f)
            if filter_files:
                files = tuple(f for f in files if self.matches(f))
                if not files:
                    continue
            commits.append(Commit(sha, date, author, subject, files))
            if len(commits) >= limit:
                break
        return commits

    def _safe_file(self, rel: str) -> Path | None:
        """The resolved path if it is a regular, reasonably sized file inside the repo."""
        if rel.startswith("/") or ".." in Path(rel).parts:
            return None
        p = (self.root / rel).resolve()
        if not p.is_relative_to(self.root) or not p.is_file():
            return None
        if p.stat().st_size > MAX_FILE_BYTES:
            return None
        return p

    def _git(self, *args: str) -> str:
        # fsmonitor is the one repo-config setting a read-only command like
        # ls-files would execute, so keep it off regardless of the repo's config.
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(self.root), *args],
            capture_output=True, text=True, check=True, timeout=GIT_TIMEOUT,
        ).stdout
