"""Format of ``update_history.json`` in ``.nipoppy-pipeline-tools/``.

It lists, for each pipeline with ``updates`` settings in ``setup.yml``, the
versions that the update workflow has handled::

    {
      "schema_version": "1.0",
      "pipelines": {
        "fmriprep": ["20.2.7", "23.1.3", "24.1.1"]
      }
    }

Only ``draft-config`` writes it. The newest version of a pipeline is the
reference that the next new version is curated from.
"""

from __future__ import annotations

import json
from pathlib import Path

from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nipoppy_pipeline_tools.schemas.versioning import (
    json_indent,
    require_major_version,
)

UPDATE_HISTORY_FILENAME = "update_history.json"
UPDATE_HISTORY_SCHEMA_VERSION = "1.0"


def _sort_versions(versions: list[str]) -> list[str]:
    return sorted(set(versions), key=Version)


class UpdateHistory(BaseModel):
    """Contents of ``update_history.json``: handled versions by pipeline name."""

    model_config = ConfigDict(extra="ignore")

    schema_version: str = UPDATE_HISTORY_SCHEMA_VERSION
    pipelines: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("pipelines")
    @classmethod
    def _valid_versions(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for name, versions in value.items():
            for version in versions:
                try:
                    Version(version)
                except InvalidVersion:
                    raise ValueError(
                        f"{name}: {version!r} is not a valid version."
                    ) from None
        return value

    @classmethod
    def read(cls, path: str | Path) -> UpdateHistory:
        """Read the file at ``path``, or return an empty history if it is missing.

        Raises ValueError if the file is invalid or has another major
        ``schema_version``.
        """
        path = Path(path)
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError as error:
            raise ValueError(f"{path} is not valid JSON: {error}") from None
        return cls.model_validate(
            require_major_version(data, UPDATE_HISTORY_SCHEMA_VERSION, str(path))
        )

    def write(self, path: str | Path) -> None:
        """Write to ``path`` with sorted pipelines and versions.

        Keeps the indentation of an existing file, so that a repo's JSON
        formatter doesn't change it back; a new file is indented by 2 spaces.
        """
        path = Path(path)
        data = {
            "schema_version": self.schema_version,
            "pipelines": {
                name: _sort_versions(versions)
                for name, versions in sorted(self.pipelines.items())
            },
        }
        path.write_text(json.dumps(data, indent=json_indent(path)) + "\n")

    def latest(self, name: str) -> str | None:
        """Return the newest version of pipeline ``name``, or None if it has none."""
        versions = self.pipelines.get(name)
        return max(versions, key=Version) if versions else None

    def add(self, name: str, version: str) -> None:
        """Add ``version`` to pipeline ``name``, if it isn't there already.

        Raises ValueError if ``version`` is not a valid version.
        """
        try:
            Version(version)
        except InvalidVersion:
            raise ValueError(f"{version!r} is not a valid version.") from None
        versions = self.pipelines.setdefault(name, [])
        if version not in versions:
            versions.append(version)
