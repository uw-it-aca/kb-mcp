# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""The read operations behind the MCP tools, as plain methods that return text.

Kept separate from the server wiring so they can be tested without an MCP client.
"""

from __future__ import annotations

import re
from collections import Counter

from mcp.server.mcpserver.exceptions import ToolError as _MCPToolError

from . import usage
from .config import Config
from .index import Index
from .sources import Source

READ_MAX_CHARS = 60_000
GREP_MAX_LINE = 300


class ToolError(_MCPToolError):
    """A problem with the caller's request, reported back to the assistant as-is."""


class KB:
    def __init__(self, config: Config):
        self.sources = [Source(c) for c in config.sources]
        self.index = Index(self.sources)

    def _source(self, name: str) -> Source:
        for s in self.sources:
            if s.name == name:
                return s
        names = ", ".join(s.name for s in self.sources)
        raise ToolError(f"unknown source {name!r}; sources are: {names}")

    def _selected(self, name: str | None) -> list[Source]:
        return [self._source(name)] if name else self.sources

    def list_sources(self) -> str:
        self.index.refresh()
        blocks = []
        for src in self.sources:
            files = self.index.files(src.name)
            lines = [f"## {src.name} ({src.cfg.role})"]
            if src.cfg.description:
                lines.append(src.cfg.description)
            overview = self._readme_overview(src, files)
            if overview:
                lines.append(f"README: {overview}")
            lines.append(f"Files in KB: {len(files)}. Top level: {self._top_level(files)}")
            head = src.head()
            if head:
                lines.append(f"Latest commit: {head.sha} {head.date[:10]} {head.author}: {head.subject}")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def search(self, query: str, source: str | None = None, limit: int = 10) -> str:
        if source:
            self._source(source)
        hits, note = self.index.search(query, source, limit)
        usage.note(results=len(hits), any_word=bool(note and hits), scoped=bool(source))
        if not hits:
            usage.missed(query)
            return f"No matches for {query!r}."
        out = [f"({note})"] if note else []
        for h in hits:
            where = f"{h.source}:{h.path}:{h.line}"
            heading = f" [{h.heading}]" if h.heading else ""
            snippet = " ".join(h.snippet.split())
            out.append(f"{where}{heading}\n  {snippet}")
        return "\n".join(out)

    def grep(self, pattern: str, source: str | None = None, path_prefix: str = "",
             ignore_case: bool = False, limit: int = 100) -> str:
        try:
            rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as e:
            raise ToolError(f"invalid regex: {e}") from None
        out: list[str] = []
        for src in self._selected(source):
            for rel in self.index.files(src.name):
                if not rel.startswith(path_prefix):
                    continue
                text = src.read_text(rel)
                if text is None:
                    continue
                for n, line in enumerate(text.splitlines(), 1):
                    if rx.search(line):
                        if len(line) > GREP_MAX_LINE:
                            line = line[:GREP_MAX_LINE] + " …"
                        out.append(f"{src.name}:{rel}:{n}: {line}")
                        if len(out) >= limit:
                            usage.note(matches=len(out), limited=True, scoped=bool(source or path_prefix))
                            out.append(f"(stopped at {limit} matches; narrow the pattern, source or path_prefix)")
                            return "\n".join(out)
        usage.note(matches=len(out), limited=False, scoped=bool(source or path_prefix))
        if not out:
            usage.missed(pattern)
        return "\n".join(out) if out else f"No lines match {pattern!r}."

    def read_file(self, source: str, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        src = self._source(source)
        path = path.lstrip("/")
        if path not in self.index.files(src.name):
            raise ToolError(f"{source}:{path} is not in the KB; use list_files or search to find paths")
        text = src.read_text(path)
        if text is None:
            raise ToolError(f"{source}:{path} could not be read as text")
        lines = text.splitlines()
        total = len(lines)
        start = max(start_line, 1)
        end = min(end_line or total, total)
        if start > total:
            raise ToolError(f"{source}:{path} has only {total} lines")
        out = [f"# {source}:{path} (lines {start}-{end} of {total})"]
        size = 0
        truncated = False
        for n in range(start, end + 1):
            row = f"{n}\t{lines[n - 1]}"
            size += len(row) + 1
            if size > READ_MAX_CHARS:
                out.append(f"(truncated; continue with start_line={n})")
                truncated = True
                break
            out.append(row)
        # Which documents get read, and how: a continuation read
        # (start_line > 1) after truncation means the document is long.
        usage.note(source=source, path=path, start_line=start, total_lines=total, truncated=truncated)
        return "\n".join(out)

    def list_files(self, source: str, prefix: str = "") -> str:
        src = self._source(source)
        files = [f for f in self.index.files(src.name) if f.startswith(prefix.lstrip("/"))]
        usage.note(source=source, files=len(files))
        if not files:
            return f"No KB files in {source} under {prefix!r}."
        return "\n".join(files)

    def recent_changes(self, limit: int = 20, source: str | None = None) -> str:
        commits = []
        for src in self._selected(source):
            commits.extend((src.name, c) for c in src.log(limit))
        commits.sort(key=lambda sc: sc[1].date, reverse=True)
        usage.note(commits=min(len(commits), limit))
        if not commits:
            return "No commits touching KB files."
        out = []
        for name, c in commits[:limit]:
            out.append(f"{c.date[:10]} {name} {c.sha} {c.author}: {c.subject}")
            out.extend(f"    {f}" for f in c.files)
        return "\n".join(out)

    def _readme_overview(self, src: Source, files: list[str]) -> str:
        readme = next((f for f in files if "/" not in f and f.lower().startswith("readme")), None)
        text = src.read_text(readme) if readme else None
        if not text:
            return ""
        # First paragraph that isn't a heading, badge row or HTML.
        for para in re.split(r"\n\s*\n", text):
            para = para.strip()
            if para and not para.startswith(("#", "[!", "![", "<", "```")):
                return " ".join(para.split())[:500]
        return ""

    @staticmethod
    def _top_level(files: list[str]) -> str:
        dirs = Counter(f.split("/", 1)[0] + "/" for f in files if "/" in f)
        top_files = [f for f in files if "/" not in f]
        parts = [f"{d} ({n})" for d, n in sorted(dirs.items())] + top_files
        return ", ".join(parts) if parts else "(none)"
