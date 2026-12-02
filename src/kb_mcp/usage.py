# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""One log line per tool call, for seeing how the KB is used without seeing who uses it.

Each call logs the tool, how long it took, whether it worked and a few
counts (results, matches, the document read). Never the caller's identity or
what was returned. What was asked is logged only for searches that found
nothing, and only when the `log-missed-queries` setting is on: those are the
questions the KB failed to answer.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from contextvars import ContextVar
from pathlib import Path

from .redact import redact

log = logging.getLogger(__name__)

MISSED_QUERY_MAX = 200
SETTING_TTL = 30.0  # seconds between re-reads of a setting file

_current: ContextVar[dict | None] = ContextVar("kb_tool_call", default=None)


class LiveSetting:
    """A boolean read from a file that can change while the server runs.

    In the cluster the file comes from a Kubernetes Secret mounted as a
    volume, which kubelet updates in place, so flipping the value in Vault
    takes effect without a deploy or restart. Without a settings directory,
    the environment variable is used instead (local runs, tests).
    """

    def __init__(self, name: str, env_var: str, environ=os.environ):
        self.name = name
        self.env_var = env_var
        self._environ = environ
        self._cached: tuple[bool, float] | None = None

    def __bool__(self) -> bool:
        now = time.monotonic()
        if self._cached is None or now - self._cached[1] > SETTING_TTL:
            value = self._read()
            if self._cached is not None and value != self._cached[0]:
                log.info("setting %s is now %s", self.name, "on" if value else "off")
            self._cached = (value, now)
        return self._cached[0]

    def _read(self) -> bool:
        raw = self._environ.get(self.env_var, "")
        settings_dir = self._environ.get("KB_SETTINGS_DIR")
        if settings_dir:
            try:
                raw = (Path(settings_dir) / self.name).read_text()
            except OSError:
                raw = ""
        return raw.strip().lower() in ("1", "true", "yes", "on")


log_missed_queries = LiveSetting("log-missed-queries", "KB_LOG_MISSED_QUERIES")


@contextlib.contextmanager
def tool_call(tool: str):
    """Times a tool call and logs one summary line when it ends."""
    fields: dict = {"event": "tool_call", "tool": tool}
    token = _current.set(fields)
    start = time.perf_counter()
    try:
        yield fields
        fields["ok"] = True
    except Exception as e:
        fields["ok"] = False
        fields["error"] = type(e).__name__
        raise
    finally:
        fields["ms"] = round((time.perf_counter() - start) * 1000, 1)
        _current.reset(token)
        log.info("tool %s", tool, extra={"fields": fields})


def note(**values) -> None:
    """Add counts to the current tool call's log line (no-op outside one)."""
    fields = _current.get()
    if fields is not None:
        fields.update(values)


def missed(query: str) -> None:
    """Record a query that found nothing, if that's switched on."""
    if _current.get() is None or not log_missed_queries:
        return
    text, _ = redact(" ".join(query.split()))
    note(query=text[:MISSED_QUERY_MAX])
