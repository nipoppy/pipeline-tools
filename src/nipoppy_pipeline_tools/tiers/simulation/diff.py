"""Compare rendered command lines token by token."""

from __future__ import annotations

import shlex
from difflib import unified_diff

STUDY_PLACEHOLDER = "<study>"
VERSION_PLACEHOLDER = "<version>"


def normalize_command(command: str, study_root: str, version: str) -> str:
    """Replace the study root and, in study paths, the pipeline version.

    This keeps paths that differ only because the bundle and the reference were
    installed in different studies, at different versions, out of the diff.
    """
    tokens = []
    for token in _split(command.replace(study_root, STUDY_PLACEHOLDER)):
        if STUDY_PLACEHOLDER in token and version:
            token = token.replace(version, VERSION_PLACEHOLDER)
        tokens.append(token)
    return shlex.join(tokens)


def diff_commands(new: str, old: str, name: str, context: int = 3) -> list[str]:
    """Return a unified diff from command line ``old`` to ``new``, a token per line.

    The output is what ``git diff`` gives for two files named ``name`` holding
    one shell-quoted token per line; hunk headers count tokens. Returns an empty
    list if the commands are the same.
    """
    old_tokens = [shlex.quote(t) for t in _split(old)]
    new_tokens = [shlex.quote(t) for t in _split(new)]
    return list(
        unified_diff(
            old_tokens, new_tokens, f"a/{name}", f"b/{name}", n=context, lineterm=""
        )
    )


def _split(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()
