"""Run git in an authoring repo."""

from __future__ import annotations

import subprocess
from pathlib import Path


class GitError(Exception):
    """git failed, or isn't installed. The message is git's error output."""


def git(repo_root: Path, *args: str) -> str:
    """Return the output of ``git args`` run in ``repo_root``, stripped.

    Raises GitError if git fails.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            check=True,
        )
    except OSError as error:
        raise GitError(str(error)) from None
    except subprocess.CalledProcessError as error:
        raise GitError((error.stderr or str(error)).strip()) from None
    return result.stdout.strip()


def git_or_none(repo_root: Path, *args: str) -> str | None:
    """Return the output of ``git args``, or None if git fails."""
    try:
        return git(repo_root, *args)
    except GitError:
        return None


def changed_files(repo_root: Path, ref: str) -> list[str]:
    """Return files changed since the merge base with ``ref``, relative to the root.

    Uncommitted changes count. Raises GitError for an unknown ref or outside a
    git repo, and ValueError for a ref that looks like an option.
    """
    if ref.startswith("-"):
        raise ValueError(f"invalid ref {ref!r}.")
    output = git(
        repo_root, "diff", "--name-only", "-z", "--relative", "--merge-base", ref, "--"
    )
    return [name for name in output.split("\0") if name]


def tracked_files(repo_root: Path) -> set[Path] | None:
    """Return the resolved paths of git-tracked files, or None outside a git repo."""
    try:
        names = git(repo_root, "ls-files", "-z", "--full-name")
        top = git(repo_root, "rev-parse", "--show-toplevel")
    except GitError:
        return None
    return {(Path(top) / name).resolve() for name in names.split("\0") if name}
