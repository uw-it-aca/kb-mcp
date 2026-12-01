# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

import pytest

from kb_mcp.config import DEFAULT_INCLUDE, ConfigError, load_config, parse_config


def test_glue_sorted_first_and_defaults(config):
    assert [s.name for s in config.sources] == ["glue", "pathways"]
    assert config.source("pathways").include == tuple(DEFAULT_INCLUDE["app"])


def test_relative_path_resolves_against_config_dir(repos, tmp_path):
    cfg_file = tmp_path / "kb-sources.yml"
    cfg_file.write_text("sources:\n  - name: glue\n    role: glue\n    path: glue\n")
    cfg = load_config(cfg_file)
    assert cfg.source("glue").path == repos[0].resolve()


@pytest.mark.parametrize(
    "raw, message",
    [
        ({}, "top-level 'sources'"),
        ({"sources": []}, "no sources"),
        ({"sources": [{"role": "app", "path": "."}]}, "'name' is required"),
        ({"sources": [{"name": "a", "role": "wiki", "path": "."}]}, "role must be"),
        ({"sources": [{"name": "a"}]}, "'path' is required"),
        ({"sources": [{"name": "a", "path": "missing"}]}, "not a directory"),
        ({"sources": [{"name": "a", "path": "."}, {"name": "a", "path": "."}]}, "duplicate"),
        ({"sources": [{"name": "a", "path": ".", "include": 3}]}, "expected a string"),
    ],
)
def test_invalid_config(raw, message, tmp_path):
    with pytest.raises(ConfigError, match=message):
        parse_config(raw, base_dir=tmp_path)


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yml")
