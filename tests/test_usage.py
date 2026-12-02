# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Usage logging: what's recorded per tool call, and what never is."""

import asyncio
import json
import logging

import pytest

from kb_mcp import logs, usage
from kb_mcp.kb import ToolError
from kb_mcp.server import build_server


@pytest.fixture(autouse=True)
def fresh_settings(monkeypatch):
    # Re-read the setting on every check, and start with it off.
    monkeypatch.setattr(usage, "SETTING_TTL", -1)
    monkeypatch.delenv("KB_LOG_MISSED_QUERIES", raising=False)
    monkeypatch.delenv("KB_SETTINGS_DIR", raising=False)
    usage.log_missed_queries._cached = None


def calls(caplog):
    return [r.fields for r in caplog.records if getattr(r, "fields", {}).get("event") == "tool_call"]


def run_tool(kb, name, args):
    mcp = build_server(kb)
    try:
        return asyncio.run(mcp.call_tool(name, args))
    except Exception as e:  # request errors surface as exceptions in-process
        return e


def test_each_tool_call_logs_one_summary(kb, caplog):
    caplog.set_level(logging.INFO, logger="kb_mcp.usage")
    run_tool(kb, "search", {"query": "SAML"})
    run_tool(kb, "grep", {"pattern": "memcached", "ignore_case": True})
    run_tool(kb, "read_file", {"source": "glue", "path": "docs/architecture.md", "start_line": 5})
    run_tool(kb, "list_files", {"source": "glue"})
    run_tool(kb, "recent_changes", {})
    run_tool(kb, "list_sources", {})
    search, grep, read, listed, recent, sources = calls(caplog)

    assert search["tool"] == "search" and search["ok"] is True and search["results"] >= 1
    assert search["any_word"] is False and search["scoped"] is False and search["ms"] >= 0
    assert grep["matches"] == 1 and grep["limited"] is False
    assert read == {**read, "source": "glue", "path": "docs/architecture.md", "start_line": 5,
                    "total_lines": 20, "truncated": False}
    assert listed["files"] == 4 and recent["commits"] >= 2 and sources["ok"] is True


def test_summaries_never_include_what_was_asked_or_returned(kb, caplog):
    caplog.set_level(logging.INFO, logger="kb_mcp.usage")
    run_tool(kb, "search", {"query": "SAML idp"})
    run_tool(kb, "grep", {"pattern": "idp\\.example\\.edu"})
    run_tool(kb, "search", {"query": "zorblax"})  # no results, but the setting is off
    text = json.dumps(calls(caplog))
    for leaked in ("SAML", "idp", "zorblax", "Authentication"):
        assert leaked not in text
    assert all("query" not in c for c in calls(caplog))


def test_missed_queries_logged_only_when_on(kb, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="kb_mcp.usage")
    monkeypatch.setenv("KB_LOG_MISSED_QUERIES", "true")
    # Only queries with nothing in common with the KB miss: natural-language
    # questions fall back to matching any word ("how", "the") and find something.
    run_tool(kb, "search", {"query": "zorblax  frobnicator\nkeys"})
    run_tool(kb, "grep", {"pattern": "no-such-hostname\\.uw\\.edu"})
    run_tool(kb, "search", {"query": "SAML"})  # found something: not logged
    missed_search, missed_grep, found = calls(caplog)
    assert missed_search["query"] == "zorblax frobnicator keys"
    assert missed_grep["query"] == "no-such-hostname\\.uw\\.edu"
    assert "query" not in found


def test_missed_queries_are_redacted_and_truncated(kb, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="kb_mcp.usage")
    monkeypatch.setenv("KB_LOG_MISSED_QUERIES", "on")
    run_tool(kb, "search", {"query": "zorblax ghp_" + "a" * 36 + " " + "x" * 500})
    (call,) = calls(caplog)
    assert "ghp_" not in call["query"] and "[REDACTED:github-token]" in call["query"]
    assert len(call["query"]) == usage.MISSED_QUERY_MAX


def test_setting_file_changes_take_effect_without_restart(kb, caplog, tmp_path, monkeypatch):
    caplog.set_level(logging.INFO, logger="kb_mcp.usage")
    monkeypatch.setenv("KB_SETTINGS_DIR", str(tmp_path))
    monkeypatch.setenv("KB_LOG_MISSED_QUERIES", "true")  # the file wins when the directory is set
    setting = tmp_path / "log-missed-queries"

    run_tool(kb, "search", {"query": "zorblax"})  # no file yet: off
    setting.write_text("true\n")
    run_tool(kb, "search", {"query": "zorblax"})
    setting.write_text("false")
    run_tool(kb, "search", {"query": "zorblax"})
    assert ["query" in c for c in calls(caplog)] == [False, True, False]
    changes = [r.getMessage() for r in caplog.records if r.getMessage().startswith("setting ")]
    assert changes == ["setting log-missed-queries is now on", "setting log-missed-queries is now off"]


def test_failed_calls_are_logged_without_detail(kb, caplog):
    caplog.set_level(logging.INFO, logger="kb_mcp.usage")
    assert isinstance(run_tool(kb, "read_file", {"source": "glue", "path": "secrets/cookie.txt"}), Exception)
    (call,) = calls(caplog)
    assert call["ok"] is False and call["error"] == ToolError.__name__
    assert "cookie" not in json.dumps(call)


def test_notes_outside_a_tool_call_are_ignored(kb, caplog):
    caplog.set_level(logging.INFO, logger="kb_mcp.usage")
    kb.search("SAML")  # direct call, as tests and --check do
    assert calls(caplog) == []


# --- log format and noise --------------------------------------------------


def _record(name, msg, args=(), fields=None, level=logging.INFO):
    r = logging.LogRecord(name, level, __file__, 1, msg, args, None)
    if fields is not None:
        r.fields = fields
    return r


def test_json_lines_carry_severity_message_and_fields():
    line = logs.JsonFormatter().format(_record("kb_mcp.usage", "tool %s", ("search",), {"tool": "search", "ms": 1.5}))
    entry = json.loads(line)
    assert entry["severity"] == "INFO" and entry["message"] == "tool search"
    assert entry["tool"] == "search" and entry["ms"] == 1.5 and entry["time"].endswith("Z")


def test_access_log_drops_health_checks_and_strips_query_strings():
    f = logs.AccessLogFilter()
    assert not f.filter(_record("uvicorn.access", '%s - "%s %s HTTP/%s" %d',
                                ("10.0.0.1:5", "GET", "/healthz", "1.1", 200)))
    r = _record("uvicorn.access", '%s - "%s %s HTTP/%s" %d',
                ("10.0.0.1:5", "GET", "/auth/callback?code=gh-one-time&state=abc", "1.1", 302))
    assert f.filter(r)
    assert r.getMessage() == "GET /auth/callback 302"
    assert r.fields == {"method": "GET", "path": "/auth/callback", "status": 302}
    assert "10.0.0.1" not in r.getMessage()


def test_configure_quiets_github_api_logging():
    logs.configure(json_lines=True)
    try:
        assert not logging.getLogger("httpx2").isEnabledFor(logging.INFO)
        assert logging.getLogger("httpx2").isEnabledFor(logging.WARNING)
        assert any(isinstance(f, logs.AccessLogFilter) for f in logging.getLogger("uvicorn.access").filters)
    finally:
        logging.getLogger().handlers.clear()
