# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Entry point: `kb-mcp --config kb-sources.yml` serves the KB over stdio; `--http` for hosted mode."""

from __future__ import annotations

import argparse
import logging
import os
import sys

from . import logs
from .config import ConfigError, load_config
from .kb import KB
from .server import build_server

log = logging.getLogger("kb_mcp")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kb-mcp", description=__doc__)
    parser.add_argument(
        "--config",
        default=os.environ.get("KB_CONFIG", "kb-sources.yml"),
        help="sources file (default: $KB_CONFIG or ./kb-sources.yml); unused in --http mode when KB_REPO is set",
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

    # JSON lines in hosted mode, for the cluster's log collector; plain text
    # locally. Either way to stderr: stdout carries the protocol over stdio.
    logs.configure(json_lines=args.http or os.environ.get("KB_LOG_FORMAT") == "json")

    if args.http:
        return serve_http(args)

    try:
        config = load_config(args.config)
    except ConfigError as e:
        log.error("%s", e)
        return 2

    kb = KB(config)
    _report(kb)
    if args.check:
        print(kb.list_sources())
        return 0

    build_server(kb).run()
    return 0


def serve_http(args) -> int:
    import uvicorn

    from .hosted import (
        SettingsError,
        build_app,
        provider_from_env,
        sync_settings_from_env,
        synced_config,
    )

    try:
        provider = provider_from_env()
        sync = sync_settings_from_env(provider.github)
        if sync is None:
            config, repo_sync = load_config(args.config), None
        else:
            config, repo_sync = synced_config(sync, provider.github)
            log.info("serving %s, synced every %ds into %s", sync.repo, sync.interval, sync.data_dir)
    except (SettingsError, ConfigError, OSError, ValueError) as e:
        log.error("%s", e)
        return 2

    kb = KB(config)
    if repo_sync is None:
        _report(kb)
    app = build_app(kb, provider, (repo_sync, sync.interval) if repo_sync else None)
    # log_config=None: keep the logging configured above instead of uvicorn's own.
    uvicorn.run(app, host=args.host, port=args.port, log_config=None)
    return 0


def _report(kb: KB) -> None:
    kb.index.refresh(force=True)
    for src in kb.sources:
        n = len(kb.index.files(src.name))
        if not src.is_git:
            log.warning("%s: %s is not the root of a git checkout; it contributes no files", src.name, src.root)
        else:
            log.info("%s (%s): %d files", src.name, src.cfg.role, n)


if __name__ == "__main__":
    sys.exit(main())
