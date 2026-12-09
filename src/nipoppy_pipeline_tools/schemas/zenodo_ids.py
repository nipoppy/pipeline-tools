"""Format of ``zenodo_ids.json`` in authoring repos.

It maps each Zenodo concept id to the bundle that is published there::

    {
      "schema_version": "1.0",
      "concepts": {
        "<concept id>": {
          "path": "pipelines/processing/fmriprep-24.1.1",
          "record_id": "<latest record id>"
        }
      }
    }

``record_id`` is the latest Zenodo version the repo knows about; the sync workflow
updates it. Whether the bundle matches that version is checked by comparing file
MD5 checksums with the record.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nipoppy_pipeline_tools.paths import repo_relative
from nipoppy_pipeline_tools.schemas.versioning import require_major_version

ZENODO_IDS_FILENAME = "zenodo_ids.json"
ZENODO_IDS_SCHEMA_VERSION = "1.0"


class ZenodoIdEntry(BaseModel):
    """One published bundle."""

    model_config = ConfigDict(extra="ignore")

    path: str = Field(description="Bundle directory relative to the repo root.")
    record_id: str

    @field_validator("path")
    @classmethod
    def _inside_repo(cls, value: str) -> str:
        # pull replaces the contents of this directory.
        return repo_relative(value)


class ZenodoIds(BaseModel):
    """Contents of ``zenodo_ids.json``, keyed by concept id."""

    model_config = ConfigDict(extra="ignore")

    schema_version: str = ZENODO_IDS_SCHEMA_VERSION
    concepts: dict[str, ZenodoIdEntry] = Field(default_factory=dict)

    @classmethod
    def read(cls, path: str | Path) -> ZenodoIds:
        """Read ``zenodo_ids.json`` at ``path``, or an empty map if it is missing.

        Raises ValueError if its major ``schema_version`` differs.
        """
        path = Path(path)
        if not path.exists():
            return cls()
        data = require_major_version(
            json.loads(path.read_text()), ZENODO_IDS_SCHEMA_VERSION, str(path)
        )
        return cls.model_validate(data)

    def write(self, path: str | Path) -> None:
        """Write to ``path`` with sorted keys, so diffs stay small.

        Keeps the indentation of an existing file, so that a repo's JSON
        formatter doesn't change it back; a new file is indented by 2 spaces.
        """
        path = Path(path)
        data = self.model_dump()
        data["concepts"] = dict(sorted(data["concepts"].items()))
        indent = _indentation(path.read_text()) if path.exists() else None
        path.write_text(json.dumps(data, indent=indent or 2) + "\n")

    def by_path(self, path: str) -> tuple[str, ZenodoIdEntry] | None:
        """Return the concept id and entry for bundle ``path``, if any."""
        for concept_id, entry in self.concepts.items():
            if entry.path == path:
                return concept_id, entry
        return None


def _indentation(text: str) -> str | None:
    """Return the indentation of the first indented line of ``text``, if any."""
    match = re.search(r"^([ \t]+)\S", text, re.MULTILINE)
    return match.group(1) if match else None
