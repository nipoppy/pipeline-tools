"""Diff of a pipeline's source code between two versions, without its tests."""

from __future__ import annotations

from pathlib import Path

from nipoppy_pipeline_tools.git import git
from nipoppy_pipeline_tools.paths import is_under


def _is_source(path: str, source_code_directory: str) -> bool:
    """Whether ``path`` is in ``source_code_directory`` and isn't a test file."""
    if not is_under(path, source_code_directory):
        return False
    parts = path.split("/")
    name = parts[-1]
    return (
        "tests" not in parts
        and name != "conftest.py"
        and not (name.startswith("test_") and name.endswith(".py"))
    )


def source_diff(
    repo_path: str | Path,
    reference_version: str,
    version: str,
    source_code_directory: str,
) -> str:
    """Return the diff of ``source_code_directory`` from one git ref to another.

    Test files are left out. Returns an empty string if no source file changed.
    Raises GitError if git fails, e.g. for an unknown ref.
    """
    repo_path = Path(repo_path)
    changed = git(repo_path, "diff", "--name-only", reference_version, version)
    paths = [p for p in changed.splitlines() if _is_source(p, source_code_directory)]
    if not paths:
        return ""
    return git(repo_path, "diff", reference_version, version, "--", *paths) + "\n"
