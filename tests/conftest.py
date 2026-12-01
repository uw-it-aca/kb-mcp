# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

import subprocess
from pathlib import Path

import pytest

from kb_mcp.config import parse_config
from kb_mcp.kb import KB


def git(repo: Path, *args: str):
    subprocess.run(
        ["git", "-c", "user.name=Test User", "-c", "user.email=test@example.com", "-C", str(repo), *args],
        check=True, capture_output=True,
    )


def make_repo(root: Path, files: dict[str, str], gitignore: str = "") -> Path:
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    if gitignore:
        (root / ".gitignore").write_text(gitignore)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "initial")
    return root


GLUE_ARCH = """\
# Architecture

Apps run as Django containers on GKE.

## Deployment

Helm charts are rendered by Flux from the gcp-flux-prod repo.

```
# not a heading, inside a fence
kubectl get pods
```

## Authentication

Apps use SAML through the shared IdP at idp.example.edu.

### Groups

Group membership comes from the groups service.
"""


@pytest.fixture
def repos(tmp_path):
    glue = make_repo(
        tmp_path / "glue",
        {
            "README.md": "# Glue\n\nHow our apps and services fit together.\n\nMore text.\n",
            "docs/architecture.md": GLUE_ARCH,
            "docs/apps/pathways.md": "# Pathways\n\nPathways reads from the data warehouse.\n",
            "inventory/index.yaml": "apps:\n  - pathways\n  - gradepage\n",
            "scripts/scan.py": "print('code is not indexed in glue either')\n",
        },
        gitignore="secrets/\n",
    )
    secret = glue / "secrets" / "cookie.txt"
    secret.parent.mkdir()
    secret.write_text("session=SUPERSECRET\n")

    app = make_repo(
        tmp_path / "pathways",
        {
            "README.md": "# Pathways\n\n[![badge](x)](y)\n\nCourse pathway explorer for students.\n",
            "docs/setup.md": "# Setup\n\nRun docker compose up. Uses memcached.\n",
            "pathways/settings.py": "MEMCACHED_HOST = 'cache.internal'\n",
            "notes.md": "# Notes\n\nTop-level markdown in an app repo is not docs.\n",
        },
    )
    return glue, app


@pytest.fixture
def config(repos, tmp_path):
    glue, app = repos
    raw = {
        "sources": [
            {"name": "pathways", "role": "app", "path": str(app), "description": "Pathways app docs"},
            {"name": "glue", "role": "glue", "path": str(glue), "description": "How everything fits"},
        ]
    }
    return parse_config(raw, base_dir=tmp_path)


@pytest.fixture
def kb(config):
    kb = KB(config)
    kb.index.refresh(force=True)
    return kb
