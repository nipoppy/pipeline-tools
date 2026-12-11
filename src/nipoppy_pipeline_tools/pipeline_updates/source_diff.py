"""Diff of a pipeline's source code between two versions, without its tests."""

from __future__ import annotations

from pathlib import Path

from packaging.version import InvalidVersion, Version

from nipoppy_pipeline_tools.git import GitError, git
from nipoppy_pipeline_tools.paths import is_under


def find_tag(repo_path: str | Path, version: str) -> str:
    """Return the git tag of ``version`` in ``repo_path``, e.g. ``v1.0`` for 1.0.

    A tag named exactly ``version`` comes first. Raises GitError if no tag is
    that version.
    """
    tags = git(Path(repo_path), "tag", "--list").splitlines()
    if version in tags:
        return version
    for tag in tags:
        try:
            if Version(tag) == Version(version):
                return tag
        except InvalidVersion:
            continue
    raise GitError(f"No tag of version {version} in {repo_path}.")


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
    """Return the diff of ``source_code_directory`` from one version to another.

    The versions are found among the repo's tags (see find_tag). Test files are
    left out. Returns an empty string if no source file changed. Raises GitError
    if git fails or a version has no tag.
    """
    repo_path = Path(repo_path)
    reference_version = find_tag(repo_path, reference_version)
    version = find_tag(repo_path, version)
    changed = git(repo_path, "diff", "--name-only", reference_version, version)
    paths = [p for p in changed.splitlines() if _is_source(p, source_code_directory)]
    if not paths:
        return ""
    return git(repo_path, "diff", reference_version, version, "--", *paths) + "\n"
