# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Load kb-sources.yml: which repos make up the knowledge base and which paths in each."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROLES = ("glue", "app")

# Glue repos are all documentation, so every doc-like file counts. App repos
# are mostly code, so only their documentation paths are indexed.
DEFAULT_INCLUDE = {
    "glue": ["**/*.md", "**/*.markdown", "**/*.rst", "**/*.txt", "**/*.yaml", "**/*.yml"],
    "app": ["README*", "docs/**/*.md", "docs/**/*.rst", "docs/**/*.txt"],
}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class SourceConfig:
    name: str
    role: str
    path: Path
    description: str = ""
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    sources: tuple[SourceConfig, ...] = field(default_factory=tuple)

    def source(self, name: str) -> SourceConfig:
        for s in self.sources:
            if s.name == name:
                return s
        raise KeyError(name)


def load_config(path: str | os.PathLike) -> Config:
    path = Path(path).expanduser()
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from None
    return parse_config(raw, base_dir=path.parent)


def parse_config(raw: dict, base_dir: Path) -> Config:
    if not isinstance(raw, dict) or not isinstance(raw.get("sources"), list):
        raise ConfigError("config needs a top-level 'sources' list")

    sources: list[SourceConfig] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw["sources"]):
        where = f"sources[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where}: expected a mapping")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{where}: 'name' is required")
        if name in seen:
            raise ConfigError(f"{where}: duplicate source name {name!r}")
        seen.add(name)

        role = entry.get("role", "app")
        if role not in ROLES:
            raise ConfigError(f"{where} ({name}): role must be one of {', '.join(ROLES)}")

        if "path" not in entry:
            raise ConfigError(f"{where} ({name}): 'path' is required")
        src_path = Path(os.path.expandvars(str(entry["path"]))).expanduser()
        if not src_path.is_absolute():
            src_path = base_dir / src_path
        src_path = src_path.resolve()
        if not src_path.is_dir():
            raise ConfigError(f"{where} ({name}): path is not a directory: {src_path}")

        include = _str_list(entry.get("include"), f"{where}.include") or DEFAULT_INCLUDE[role]
        exclude = _str_list(entry.get("exclude"), f"{where}.exclude")

        sources.append(
            SourceConfig(
                name=name,
                role=role,
                path=src_path,
                description=str(entry.get("description", "")).strip(),
                include=tuple(include),
                exclude=tuple(exclude),
            )
        )

    if not sources:
        raise ConfigError("config lists no sources")
    # Glue repos first: they are the map of how everything else fits together.
    sources.sort(key=lambda s: (s.role != "glue",))
    return Config(sources=tuple(sources))


def _str_list(value, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    raise ConfigError(f"{where}: expected a string or list of strings")
