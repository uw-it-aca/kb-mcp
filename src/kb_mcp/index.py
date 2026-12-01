# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Full-text index over the KB, one row per markdown heading section.

The index lives in memory and is rebuilt per source whenever that source's files
change, which is cheap at documentation scale.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from dataclasses import dataclass

from .sources import Source

HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
MARKDOWN_SUFFIXES = (".md", ".markdown")
# Non-markdown files have no headings to split on, so cut them into fixed chunks.
CHUNK_LINES = 80


@dataclass(frozen=True)
class Section:
    path: str
    heading: str  # "Top > Sub > Subsub", or "" before the first heading
    start_line: int
    end_line: int
    body: str


def split_sections(path: str, text: str) -> list[Section]:
    lines = text.splitlines()
    if not lines:
        return []
    if not path.lower().endswith(MARKDOWN_SUFFIXES):
        return [
            Section(path, "", i + 1, min(i + CHUNK_LINES, len(lines)),
                    "\n".join(lines[i:i + CHUNK_LINES]))
            for i in range(0, len(lines), CHUNK_LINES)
        ]

    sections: list[Section] = []
    trail: list[tuple[int, str]] = []
    start = 0
    in_fence = False

    def close(end: int):
        body = "\n".join(lines[start:end])
        if body.strip():
            sections.append(Section(path, " > ".join(t for _, t in trail), start + 1, end, body))

    for i, line in enumerate(lines):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        m = None if in_fence else HEADING.match(line)
        if m:
            close(i)
            level = len(m.group(1))
            while trail and trail[-1][0] >= level:
                trail.pop()
            trail.append((level, m.group(2)))
            start = i
    close(len(lines))
    return sections


@dataclass(frozen=True)
class Hit:
    source: str
    path: str
    heading: str
    line: int
    snippet: str


class Index:
    """Thread-safe: the MCP server may call tools concurrently."""

    REFRESH_INTERVAL = 2.0  # seconds between change checks

    def __init__(self, sources: list[Source]):
        self.sources = {s.name: s for s in sources}
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.execute(
            "CREATE VIRTUAL TABLE sections USING fts5("
            "source UNINDEXED, path, heading, body, line UNINDEXED,"
            " tokenize='porter unicode61')"
        )
        self._files: dict[str, list[str]] = {}
        self._fingerprints: dict[str, str] = {}
        self._lock = threading.RLock()
        self._last_check = 0.0

    @property
    def lock(self) -> threading.RLock:
        """Held while the index rebuilds; a sync holds it while it changes files."""
        return self._lock

    def files(self, source: str) -> list[str]:
        self.refresh()
        return self._files.get(source, [])

    def refresh(self, force: bool = False) -> list[str]:
        """Re-index any source whose files changed. Returns the names re-indexed."""
        with self._lock:
            now = time.monotonic()
            if not force and now - self._last_check < self.REFRESH_INTERVAL:
                return []
            self._last_check = now
            changed = []
            for name, src in self.sources.items():
                files = src.list_files()
                fp = src.fingerprint(files)
                if fp == self._fingerprints.get(name):
                    continue
                self._reindex(src, files)
                self._files[name] = files
                self._fingerprints[name] = fp
                changed.append(name)
            return changed

    def _reindex(self, src: Source, files: list[str]):
        rows = []
        for rel in files:
            text = src.read_text(rel)
            if text is None:
                continue
            for s in split_sections(rel, text):
                rows.append((src.name, s.path, s.heading, s.body, s.start_line))
        with self._db:
            self._db.execute("DELETE FROM sections WHERE source = ?", (src.name,))
            self._db.executemany("INSERT INTO sections VALUES (?, ?, ?, ?, ?)", rows)

    def search(self, query: str, source: str | None = None, limit: int = 10) -> tuple[list[Hit], str]:
        """Ranked hits plus a note on how the query was interpreted.

        Tries the query as FTS5 syntax, then as quoted words (all must match),
        then any word, so plain questions still find something.
        """
        self.refresh()
        words = re.findall(r"[\w./-]+", query)
        attempts = [(query, "")]
        if words:
            quoted = [f'"{w}"' for w in words]
            attempts.append((" ".join(quoted), ""))
            if len(words) > 1:
                attempts.append((" OR ".join(quoted), "no section matched every word; showing sections matching any"))
        for fts_query, note in attempts:
            try:
                hits = self._query(fts_query, source, limit)
            except sqlite3.OperationalError:
                continue  # not valid FTS5 syntax; try the next form
            if hits:
                return hits, note
        return [], "no matches"

    def _query(self, fts_query: str, source: str | None, limit: int) -> list[Hit]:
        # bm25 weights per column: path and heading matches rank above body matches.
        sql = (
            "SELECT source, path, heading, line,"
            " snippet(sections, 3, '**', '**', ' … ', 24)"
            " FROM sections WHERE sections MATCH ?"
        )
        params: list = [fts_query]
        if source:
            sql += " AND source = ?"
            params.append(source)
        sql += " ORDER BY bm25(sections, 0, 3.0, 5.0, 1.0, 0) LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
        return [Hit(*r[:3], line=r[3], snippet=r[4]) for r in rows]
