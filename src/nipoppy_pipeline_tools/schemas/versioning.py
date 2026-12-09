"""Format version checks for machine-written files."""

from __future__ import annotations

from typing import Any


def require_major_version(data: Any, expected: str, name: str) -> dict[str, Any]:
    """Return ``data`` if its ``schema_version`` has the major version of ``expected``.

    Raises ValueError if ``data`` isn't a mapping, has no ``schema_version``, or
    has another major version.
    """
    if not isinstance(data, dict) or "schema_version" not in data:
        raise ValueError(f"{name} has no schema_version.")
    major = str(data["schema_version"]).split(".")[0]
    if major != expected.split(".")[0]:
        raise ValueError(
            f"{name} has schema_version {data['schema_version']!r}; this version "
            f"of pipeline-tools reads {expected.split('.')[0]}.x."
        )
    return data
