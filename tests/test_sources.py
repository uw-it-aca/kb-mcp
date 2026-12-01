# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

import pytest

from kb_mcp.sources import Source, glob_to_regex

from .conftest import git


@pytest.mark.parametrize(
    "pattern, path, expected",
    [
        ("**/*.md", "README.md", True),
        ("**/*.md", "docs/a/b.md", True),
        ("**/*.md", "docs/a/b.py", False),
        ("README*", "README.md", True),
        ("README*", "docs/README.md", False),
        ("docs/**/*.md", "docs/x.md", True),
        ("docs/**/*.md", "docs/a/x.md", True),
        ("docs/**/*.md", "src/docs/x.md", False),
        ("docs/**", "docs/a/b/c.txt", True),
        ("docs/*.md", "docs/a/x.md", False),
        ("a?c.md", "abc.md", True),
        ("a?c.md", "a/c.md", False),
        ("v1.0/*.md", "v1x0/a.md", False),
    ],
)
def test_glob(pattern, path, expected):
    assert bool(glob_to_regex(pattern).match(path)) is expected


def test_glue_files_respect_gitignore_and_globs(config):
    files = Source(config.source("glue")).list_files()
    assert files == ["README.md", "docs/apps/pathways.md", "docs/architecture.md", "inventory/index.yaml"]
    assert not any("secret" in f for f in files)


def test_app_files_are_docs_only(config):
    files = Source(config.source("pathways")).list_files()
    assert files == ["README.md", "docs/setup.md"]


def test_untracked_files_are_included(config, repos):
    glue, _ = repos
    (glue / "docs" / "draft.md").write_text("# Draft\n")
    assert "docs/draft.md" in Source(config.source("glue")).list_files()


def test_read_text_refuses_non_kb_paths(config):
    src = Source(config.source("glue"))
    assert src.read_text("docs/architecture.md") is None  # nothing listed yet
    src.list_files()
    assert src.read_text("docs/architecture.md").startswith("# Architecture")
    assert src.read_text("scripts/scan.py") is None
    assert src.read_text("secrets/cookie.txt") is None
    assert src.read_text("../pathways/README.md") is None


def test_symlink_out_of_repo_is_skipped(config, repos, tmp_path):
    glue, _ = repos
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n")
    (glue / "docs" / "link.md").symlink_to(outside)
    src = Source(config.source("glue"))
    assert "docs/link.md" not in src.list_files()
    assert src.read_text("docs/link.md") is None


def test_non_git_directory_contributes_nothing(tmp_path):
    from kb_mcp.config import parse_config

    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "a.md").write_text("# A\n")
    cfg = parse_config({"sources": [{"name": "p", "role": "glue", "path": "plain"}]}, tmp_path)
    src = Source(cfg.sources[0])
    assert not src.is_git
    assert src.list_files() == []


def test_log_filters_to_kb_files(config, repos):
    _, app = repos
    (app / "pathways" / "settings.py").write_text("MEMCACHED_HOST = 'other'\n")
    git(app, "commit", "-qam", "code only change")
    (app / "docs" / "setup.md").write_text("# Setup\n\nNew steps.\n")
    git(app, "commit", "-qam", "update setup docs")

    src = Source(config.source("pathways"))
    subjects = [c.subject for c in src.log(10)]
    assert subjects == ["update setup docs", "initial"]
    assert src.log(10)[1].files == ("README.md", "docs/setup.md")
    assert src.head().subject == "update setup docs"
