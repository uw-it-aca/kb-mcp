# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError as McpToolError
from mcp.server.mcpserver.exceptions import UnexpectedToolError

from kb_mcp.kb import ToolError
from kb_mcp.server import build_server


def test_list_sources(kb):
    out = kb.list_sources()
    assert out.index("## glue (glue)") < out.index("## pathways (app)")
    assert "README: How our apps and services fit together." in out
    # Badge rows are skipped when picking the README overview.
    assert "README: Course pathway explorer for students." in out
    assert "Top level: docs/ (2), inventory/ (1), README.md" in out
    assert "Latest commit:" in out


def test_search_output(kb):
    out = kb.search("SAML")
    assert out.startswith("glue:docs/architecture.md:14 [Architecture > Authentication]")
    assert "**SAML**" in out


def test_search_unknown_source(kb):
    with pytest.raises(ToolError, match="unknown source 'nope'; sources are: glue, pathways"):
        kb.search("x", source="nope")


def test_grep(kb):
    assert kb.grep(r"idp\.example\.edu") == (
        "glue:docs/architecture.md:16: Apps use SAML through the shared IdP at idp.example.edu."
    )
    assert "pathways:docs/setup.md:3" in kb.grep("MEMCACHED", ignore_case=True)
    assert "settings.py" not in kb.grep("MEMCACHED", ignore_case=True)
    assert kb.grep("SAML", path_prefix="docs/apps/") == "No lines match 'SAML'."


def test_grep_limit_and_bad_regex(kb):
    out = kb.grep(".", limit=2)
    assert out.count("\n") == 2 and "stopped at 2 matches" in out
    with pytest.raises(ToolError, match="invalid regex"):
        kb.grep("(")


def test_read_file_range(kb):
    out = kb.read_file("glue", "docs/architecture.md", 5, 7)
    assert out.splitlines() == [
        "# glue:docs/architecture.md (lines 5-7 of 20)",
        "5\t## Deployment",
        "6\t",
        "7\tHelm charts are rendered by Flux from the gcp-flux-prod repo.",
    ]


@pytest.mark.parametrize(
    "path", ["scripts/scan.py", "secrets/cookie.txt", "../pathways/README.md", "docs/missing.md"]
)
def test_read_file_refuses_non_kb_paths(kb, path):
    with pytest.raises(ToolError, match="not in the KB"):
        kb.read_file("glue", path)


def test_read_file_truncates(kb, repos, monkeypatch):
    import kb_mcp.kb as kb_module

    monkeypatch.setattr(kb_module, "READ_MAX_CHARS", 40)
    out = kb.read_file("glue", "docs/architecture.md")
    assert out.endswith("(truncated; continue with start_line=3)")


def test_list_files(kb):
    assert kb.list_files("glue", "docs/") == "docs/apps/pathways.md\ndocs/architecture.md"
    assert kb.list_files("pathways") == "README.md\ndocs/setup.md"


def test_recent_changes(kb):
    out = kb.recent_changes()
    assert "glue" in out and "pathways" in out
    assert "    docs/setup.md" in out
    assert "settings.py" not in out


def test_server_exposes_tools(kb):
    mcp = build_server(kb)
    tools = {t.name for t in asyncio.run(mcp.list_tools())}
    assert tools == {"list_sources", "search", "grep", "read_file", "list_files", "recent_changes"}

    # Clients that load tools on demand match questions against descriptions,
    # so the discovery tools must say what the KB covers and which sources it has.
    described = {t.name: t.description for t in asyncio.run(mcp.list_tools())}
    for name in ("list_sources", "search"):
        assert "team knowledge base" in described[name]
        assert "deployment and CI/CD" in described[name]
    assert "Sources: glue (glue), pathways (app)." in described["list_sources"]
    assert all(described.values())

    result = asyncio.run(mcp.call_tool("grep", {"pattern": "zzz-no-match"}))
    assert not result.is_error
    assert result.content[0].text == "No lines match 'zzz-no-match'."

    # Request errors keep their message (the protocol layer turns ToolError into
    # an is_error result) instead of becoming a masked UnexpectedToolError.
    with pytest.raises(McpToolError, match="glue:scripts/scan.py is not in the KB") as exc:
        asyncio.run(mcp.call_tool("read_file", {"source": "glue", "path": "scripts/scan.py"}))
    assert not isinstance(exc.value, UnexpectedToolError)
