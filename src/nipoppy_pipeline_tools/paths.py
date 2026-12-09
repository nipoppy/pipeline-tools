"""Paths relative to an authoring repo's root."""

from __future__ import annotations

from pathlib import PurePosixPath


def repo_relative(value: str) -> str:
    """Return ``value`` as a normalized POSIX path inside the repo.

    Raises ValueError for empty and absolute paths, the repo root itself, and
    paths with ``..``.
    """
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or path == PurePosixPath():
        raise ValueError(
            f"Path must be inside the repo, relative to its root: {value!r}"
        )
    return str(path)


def is_under(file: str, directory: str) -> bool:
    """Whether repo path ``file`` is inside repo path ``directory``."""
    return file.startswith(directory.rstrip("/") + "/")
