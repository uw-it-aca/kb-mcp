# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

from kb_mcp.index import CHUNK_LINES, split_sections

from .conftest import GLUE_ARCH


def test_split_markdown_sections():
    sections = split_sections("docs/architecture.md", GLUE_ARCH)
    assert [(s.heading, s.start_line) for s in sections] == [
        ("Architecture", 1),
        ("Architecture > Deployment", 5),
        ("Architecture > Authentication", 14),
        ("Architecture > Authentication > Groups", 18),
    ]
    # The '#' line inside the code fence stays in the Deployment section.
    assert "kubectl get pods" in sections[1].body
    assert sections[-1].end_line == len(GLUE_ARCH.splitlines())


def test_text_before_first_heading_has_empty_trail():
    sections = split_sections("a.md", "intro line\n\n# Title\nbody\n")
    assert [(s.heading, s.start_line) for s in sections] == [("", 1), ("Title", 3)]


def test_non_markdown_is_chunked():
    text = "\n".join(f"line {i}" for i in range(CHUNK_LINES + 5))
    sections = split_sections("inventory/index.yaml", text)
    assert [(s.start_line, s.end_line) for s in sections] == [(1, CHUNK_LINES), (CHUNK_LINES + 1, CHUNK_LINES + 5)]


def test_search_ranks_and_reports_location(kb):
    hits, note = kb.index.search("SAML")
    assert note == ""
    assert (hits[0].source, hits[0].path, hits[0].heading, hits[0].line) == (
        "glue", "docs/architecture.md", "Architecture > Authentication", 14
    )


def test_search_heading_match_ranks_first(kb):
    hits, _ = kb.index.search("pathways")
    assert hits[0].heading == "Pathways"


def test_search_handles_punctuation(kb):
    # A bare hyphen is FTS5 syntax error; the quoted fallback still finds it.
    hits, _ = kb.index.search("gcp-flux-prod")
    assert hits and hits[0].path == "docs/architecture.md"


def test_search_falls_back_to_any_word(kb):
    hits, note = kb.index.search("how does memcached deployment work")
    assert hits
    assert "any" in note


def test_search_source_filter(kb):
    hits, _ = kb.index.search("memcached", source="glue")
    assert hits == []
    hits, _ = kb.index.search("memcached", source="pathways")
    assert [h.path for h in hits] == ["docs/setup.md"]


def test_code_is_not_searchable(kb):
    hits, _ = kb.index.search("cache.internal")
    assert hits == []


def test_refresh_picks_up_edits(kb, repos):
    glue, _ = repos
    (glue / "docs" / "new.md").write_text("# Runbook\n\nRestart the zorblax daemon.\n")
    assert kb.index.refresh(force=True) == ["glue"]
    hits, _ = kb.index.search("zorblax")
    assert hits[0].path == "docs/new.md"
    assert kb.index.refresh(force=True) == []
