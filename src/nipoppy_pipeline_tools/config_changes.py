"""Find the pipelines that changes to the config directory apply to."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from nipoppy_pipeline_tools.config import SETUP_FILENAME
from nipoppy_pipeline_tools.git import GitError, git
from nipoppy_pipeline_tools.paths import is_under
from nipoppy_pipeline_tools.schemas.update_history import UPDATE_HISTORY_FILENAME

# setup.yml keys that no check uses.
_SETUP_KEYS_IGNORED = {"communities"}


@dataclass
class ConfigChanges:
    """What the changed config files apply to.

    ``every_pipeline`` says why every pipeline is affected, or is None.
    ``pipeline_names`` are the pipelines whose own settings changed.
    """

    every_pipeline: str | None = None
    pipeline_names: set[str] = field(default_factory=set)


def config_changes(
    repo_root: Path, config_path: str, changed: list[str], ref: str
) -> ConfigChanges:
    """Return what the files of ``changed`` in ``config_path`` apply to.

    ``changed`` are repo paths changed since the merge base with ``ref``.
    ``policy.yml`` applies to every pipeline, and ``update_history.json`` to
    none. In ``setup.yml``, an entry under ``pipelines`` applies to the
    pipelines of that name, and the other keys to every pipeline, except
    ``communities``. Any other file applies to every pipeline.
    """
    result = ConfigChanges()
    base = None
    for path in changed:
        if not is_under(path, config_path):
            continue
        name = path[len(config_path.rstrip("/")) + 1 :]
        if name == UPDATE_HISTORY_FILENAME:
            continue
        if name != SETUP_FILENAME:
            result.every_pipeline = f"{path} changed"
            return result
        if base is None:
            base = git(repo_root, "merge-base", ref, "HEAD")
        reason = _setup_changes(repo_root, path, base, result.pipeline_names)
        if reason:
            result.every_pipeline = f"{path}: {reason}"
            return result
    return result


def _setup_changes(
    repo_root: Path, path: str, base: str, names: set[str]
) -> str | None:
    """Add to ``names`` the pipelines whose entries in setup.yml ``path`` changed.

    Returns why every pipeline is affected, or None.
    """
    try:
        old = _load(_text_at(repo_root, base, path))
        current = repo_root / path
        new = _load(current.read_text() if current.is_file() else None)
    except (yaml.YAMLError, ValueError):
        return "not a valid mapping"
    for key in sorted((old.keys() | new.keys()) - {"pipelines"} - _SETUP_KEYS_IGNORED):
        if old.get(key) != new.get(key):
            return f"{key} changed"
    old_pipelines, new_pipelines = (
        old.get("pipelines") or {},
        new.get("pipelines") or {},
    )
    if not isinstance(old_pipelines, dict) or not isinstance(new_pipelines, dict):
        return "pipelines isn't a mapping"
    names.update(
        name
        for name in old_pipelines.keys() | new_pipelines.keys()
        if old_pipelines.get(name) != new_pipelines.get(name)
    )
    return None


def _text_at(repo_root: Path, commit: str, path: str) -> str | None:
    """Return the text of repo path ``path`` at ``commit``, or None if absent."""
    try:
        return git(repo_root, "show", f"{commit}:./{path}")
    except GitError:
        return None


def _load(text: str | None) -> dict:
    """Parse YAML ``text``; None and an empty file give an empty mapping."""
    data = yaml.safe_load(text) if text else None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("not a mapping")
    return data
