"""Changes in curated files that a reviewer should look at."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import json5

# longer values are cut off in the notes; the diffs show them in full
MAX_VALUE_CHARS = 40


def _type_name(value: Any) -> str:
    return "null" if value is None else type(value).__name__


def _short(value: Any) -> str:
    text = json.dumps(value)
    if len(text) > MAX_VALUE_CHARS:
        text = text[: MAX_VALUE_CHARS - 3] + "..."
    return text


def compare(reference: Any, curated: Any, where: str = "") -> list[str]:
    """List what changed from ``reference`` to ``curated`` beyond new values.

    These are entries of the reference that are missing from ``curated``, and
    values whose JSON type changed, e.g. the number 8 that became "8". A removed
    key names the new key with the same value, if there is exactly one.
    """
    label = where or "the top level"
    if isinstance(reference, dict) and isinstance(curated, dict):
        added = {key: value for key, value in curated.items() if key not in reference}
        notes = []
        for key, value in reference.items():
            path = f"{where}.{key}" if where else key
            if key in curated:
                notes.extend(compare(value, curated[key], path))
                continue
            same_value = [new_key for new_key, new in added.items() if new == value]
            hint = (
                f" (new `{same_value[0]}` has the same value)"
                if len(same_value) == 1
                else ""
            )
            notes.append(f"`{path}` removed{hint}")
        return notes
    if isinstance(reference, list) and isinstance(curated, list):
        if all(not isinstance(item, dict | list) for item in reference):
            n_removed = sum(1 for item in reference if item not in curated)
            if n_removed:
                return [
                    f"{n_removed} of {len(reference)} entries removed from `{label}`"
                ]
        return []
    if _type_name(reference) != _type_name(curated):
        return [
            f"`{label}` changed from {_type_name(reference)} {_short(reference)} "
            f"to {_type_name(curated)} {_short(curated)}"
        ]
    return []


def review_notes(path: Path, reference_path: Path) -> list[str]:
    """Return what a reviewer should check in ``path`` against ``reference_path``.

    Returns no notes if either file isn't valid JSON5.
    """
    try:
        curated = json5.loads(path.read_text())
        reference = json5.loads(reference_path.read_text())
    except ValueError:
        return []
    return compare(reference, curated)
