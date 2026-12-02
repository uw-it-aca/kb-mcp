# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Logging setup: JSON lines in hosted mode, quiet by default.

Hosted mode writes one JSON object per line, which Cloud Logging (and most
collectors) turn into queryable fields; `severity` and `message` are the
names GKE's agent maps to the entry's level and summary. Structured fields
ride on a record's `fields` attribute: `log.info("...", extra={"fields": {...}})`.
"""

from __future__ import annotations

import json
import logging
import sys
import time

QUIET = ("httpx2", "httpcore", "httpcore2")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
                    + f".{int(record.msecs):03d}Z",
            "severity": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        entry.update(getattr(record, "fields", None) or {})
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


class AccessLogFilter(logging.Filter):
    """Shapes uvicorn's access log: drops health checks, strips query strings.

    Query strings on the OAuth routes carry client IDs, state and GitHub's
    one-time codes, none of which belong in logs. The client address is the
    gateway's, not the user's, so it's dropped too.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            _, method, path, _, status = record.args
        except (TypeError, ValueError):
            return True
        path = str(path).split("?", 1)[0]
        if path == "/healthz":
            return False
        record.msg, record.args = "%s %s %s", (method, path, status)
        record.fields = {"method": method, "path": path, "status": status}
        return True


def configure(json_lines: bool) -> None:
    handler = logging.StreamHandler(sys.stderr)  # stdout carries MCP in stdio mode
    handler.setFormatter(JsonFormatter() if json_lines else logging.Formatter("%(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    # One line per GitHub API call drowns everything else; failures are
    # raised as GitHubError and logged where they're handled.
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)
    access = logging.getLogger("uvicorn.access")
    access.filters[:] = [AccessLogFilter()]
