"""Layout and file formats of the ``pipeline-store-mirror`` repo.

Layout::

    records/<concept_id>/<record_id>/
        zenodo-record.json   # Zenodo's record JSON, without VOLATILE_RECORD_FIELDS
        files/               # the record's files, exactly as downloaded
    index.json               # MirrorIndex

The ``files/`` directory is never modified, so its files match the record's
MD5 checksums and can be installed as-is.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from nipoppy_pipeline_tools.schemas.versioning import require_major_version

INDEX_SCHEMA_VERSION = "1.0"
INDEX_FILENAME = "index.json"
RECORD_FILENAME = "zenodo-record.json"
FILES_DIRNAME = "files"

# Top-level record fields that change without a new version (e.g. download
# counts) or differ between Zenodo endpoints (swh). They are dropped so that a
# sync only commits when a record changes.
VOLATILE_RECORD_FIELDS = ("stats", "links", "swh")


class _Model(BaseModel):
    # Machine-written files: older readers ignore fields added by newer writers.
    model_config = ConfigDict(extra="ignore")


class MirroredFile(_Model):
    """A bundle file of a mirrored record."""

    key: str
    size: int
    md5: str


class IndexEntry(_Model):
    """One concept in ``index.json``, pointing at its latest version."""

    concept_id: str
    latest_record_id: str
    pipeline_type: str | None = Field(description="None if unknown.")
    pipeline_name: str | None = Field(description="None if unknown.")
    pipeline_version: str | None = Field(description="None if unknown.")
    config_schema_version: str | None = Field(
        description="SCHEMA_VERSION of the bundle's config.json."
    )
    in_nipoppy_community: bool
    path: str = Field(
        description="Files directory of the latest version, relative to the repo root."
    )
    files: list[MirroredFile]
    record_ids: list[str] = Field(description="Versions on Zenodo, oldest first.")
    removed_record_ids: list[str] = Field(
        default_factory=list,
        description="Versions no longer on Zenodo; their directories are kept.",
    )


class MirrorIndex(_Model):
    """Contents of ``index.json`` at the mirror repo root."""

    schema_version: str = Field(
        default=INDEX_SCHEMA_VERSION, description="Version of this file's format."
    )
    generated_at: str
    concepts: list[IndexEntry]

    @classmethod
    def read(cls, path: str | Path) -> MirrorIndex:
        """Read ``index.json`` at ``path``.

        Raises ValueError if it is invalid or its major ``schema_version`` differs.
        """
        return cls.parse(Path(path).read_bytes(), str(path))

    @classmethod
    def parse(cls, content: str | bytes, name: str = INDEX_FILENAME) -> MirrorIndex:
        """Parse the contents of ``index.json``; ``name`` is used in errors.

        Raises ValueError if it is invalid or its major ``schema_version`` differs.
        """
        data = require_major_version(json.loads(content), INDEX_SCHEMA_VERSION, name)
        return cls.model_validate(data)


def record_dir(concept_id: str, record_id: str) -> Path:
    """Return the directory of a mirrored record, relative to the mirror root."""
    return Path("records") / concept_id / record_id


def files_dir(concept_id: str, record_id: str) -> Path:
    """Return the files directory of a mirrored record, relative to the root."""
    return record_dir(concept_id, record_id) / FILES_DIRNAME


def strip_volatile_fields(record: dict[str, Any]) -> dict[str, Any]:
    """Return ``record`` without the fields in ``VOLATILE_RECORD_FIELDS``."""
    return {k: v for k, v in record.items() if k not in VOLATILE_RECORD_FIELDS}
