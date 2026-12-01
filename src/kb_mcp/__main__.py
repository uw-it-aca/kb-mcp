# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Entry point: `kb-mcp --config kb-sources.yml` serves the KB over stdio."""

from __future__ import annotations

import argparse
import logging
import os
import sys

from .config import ConfigError, load_config
from .kb import KB
from .server import build_server

log = logging.getLogger("kb_mcp")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kb-mcp", description=__doc__)
    parser.add_argument(
        "--config",
        default=os.environ.get("KB_CONFIG", "kb-sources.yml"),
        help="sources file (default: $KB_CONFIG or ./kb-sources.yml)",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="build the index, print a summary and exit instead of serving",
    )
    parser.add_argument(
        "--http", action="store_true",
        help="serve over HTTP with GitHub sign-in (hosted mode; see README) instead of stdio",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="HTTP port (default: 8000)")
    args = parser.parse_args(argv)

    # stdout carries the MCP protocol over stdio, so all logging goes to stderr.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s: %(message)s")

    try:
        config = load_config(args.config)
    except ConfigError as e:
        log.error("%s", e)
        return 2

    kb = KB(config)
    kb.index.refresh(force=True)
    for src in kb.sources:
        n = len(kb.index.files(src.name))
        if not src.is_git:
            log.warning("%s: %s is not the root of a git checkout; it contributes no files", src.name, src.root)
        else:
            log.info("%s (%s): %d files", src.name, src.cfg.role, n)

    if args.check:
        print(kb.list_sources())
        return 0

    if args.http:
        import uvicorn

        from .hosted import SettingsError, build_app, provider_from_env

        try:
            provider = provider_from_env()
        except (SettingsError, OSError, ValueError) as e:
            log.error("%s", e)
            return 2
        uvicorn.run(build_app(kb, provider), host=args.host, port=args.port, log_level="info")
        return 0

    build_server(kb).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
