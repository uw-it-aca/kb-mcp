# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Redact credentials that slipped into the docs before anything is served.

Only high-confidence patterns: things that are credentials by their shape
(key blocks, provider token formats, passwords embedded in URLs). Redaction
keeps every newline, so line numbers in search, grep and read_file stay right.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

RULES: list[tuple[str, re.Pattern]] = [
    ("private-key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY( BLOCK)?-----.*?-----END [A-Z ]*PRIVATE KEY( BLOCK)?-----", re.DOTALL)),
    ("github-token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b")),
    ("aws-access-key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    # Only the password part of scheme://user:password@host.
    ("url-password", re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:(?P<secret>[^/\s@]{3,})@", re.IGNORECASE)),
]


@dataclass(frozen=True)
class Finding:
    rule: str
    line: int


def redact(text: str) -> tuple[str, list[Finding]]:
    findings: list[Finding] = []
    for rule, pattern in RULES:
        def replace(m: re.Match, rule=rule, source=text) -> str:
            findings.append(Finding(rule, source.count("\n", 0, m.start()) + 1))
            # A rule with a `secret` group redacts just that part of the match.
            g = "secret" if "secret" in m.re.groupindex else 0
            marker = "\n".join(f"[REDACTED:{rule}]" for _ in m.group(g).split("\n"))
            whole = m.group(0)
            start, end = m.start(g) - m.start(), m.end(g) - m.start()
            return whole[:start] + marker + whole[end:]
        text = pattern.sub(replace, text)
    return text, sorted(findings, key=lambda f: f.line)
