"""Bring an authoring repo in line with Zenodo through the mirror.

The mirror (``schemas/mirror.py``) is read from a local checkout or from a base URL
of raw files; Zenodo is never called. For ``zenodo_ids.json`` this:

- adds bundles without an id whose files match a version of exactly one concept
  with the same type, name and version, i.e. records the maintainers published;
- applies a newer latest version of a concept to its bundle and updates
  ``record_id``, unless the newer version is a different pipeline type, name or
  version (each pipeline version is its own concept, so that is only reported);
- reports concepts that are removed from, or missing in, the mirror, and
  recorded versions the mirror doesn't have yet (just published);
- reports bundles whose files differ from their recorded version.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from nipoppy_pipeline_tools.bundle import (
    Bundle,
    bundle_files,
    discover_bundles,
    relative_path,
)
from nipoppy_pipeline_tools.schemas.mirror import (
    INDEX_FILENAME,
    INDEX_SCHEMA_VERSION,
    RECORD_FILENAME,
    IndexEntry,
    MirrorIndex,
    record_dir,
)
from nipoppy_pipeline_tools.schemas.versioning import require_major_version
from nipoppy_pipeline_tools.schemas.zenodo_ids import ZenodoIdEntry, ZenodoIds
from nipoppy_pipeline_tools.zenodo import get_file_checksums

DEFAULT_MIRROR = "https://raw.githubusercontent.com/nipoppy/pipeline-store-mirror/main"
FETCH_TIMEOUT_SECONDS = 60


class SyncError(Exception):
    """The mirror can't be read or is inconsistent."""


class Mirror:
    """Read-only access to the mirror's files by path relative to its root."""

    def __init__(self, location: str):
        self.location = location.rstrip("/")
        self.is_url = self.location.startswith(("http://", "https://"))

    def markdown_link(self) -> str:
        """Return a Markdown link to the mirror's repo, or its location."""
        # Raw files of a GitHub repo: https://raw.githubusercontent.com/<owner>/<repo>/<ref>
        match = re.fullmatch(
            r"https://raw\.githubusercontent\.com/([\w.-]+)/([\w.-]+)/.+",
            self.location,
        )
        if match:
            owner, repo = match.groups()
            return f"the [{owner}/{repo}](https://github.com/{owner}/{repo}) repo"
        return f"the mirror at `{self.location}`"

    def read_bytes(self, relative: str) -> bytes:
        """Return the contents of ``relative``. Raises SyncError if unreadable."""
        source = f"{self.location}/{relative}"
        try:
            if self.is_url:
                with urllib.request.urlopen(source, timeout=FETCH_TIMEOUT_SECONDS) as r:
                    return r.read()
            return Path(source).read_bytes()
        except (OSError, urllib.error.URLError) as error:
            raise SyncError(f"Can't read {source}: {error}") from None

    def read_index(self) -> MirrorIndex:
        """Return the mirror's ``index.json``."""
        try:
            data = require_major_version(
                json.loads(self.read_bytes(INDEX_FILENAME)),
                INDEX_SCHEMA_VERSION,
                INDEX_FILENAME,
            )
            return MirrorIndex.model_validate(data)
        except ValueError as error:
            raise SyncError(f"Invalid {INDEX_FILENAME}: {error}") from None


@dataclass
class SyncResult:
    """What a sync did, or would do with ``dry_run``. Lines are Markdown."""

    updated: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    not_mirrored: list[str] = field(default_factory=list)
    other_pipeline: list[str] = field(default_factory=list)
    unpublished: list[str] = field(default_factory=list)
    unlinked: list[str] = field(default_factory=list)
    unchanged: int = 0

    @property
    def changed(self) -> bool:
        """Whether ``zenodo_ids.json`` or any bundle changes."""
        return bool(self.updated or self.added)

    def to_markdown(self, dry_run: bool = False, mirror: Mirror | None = None) -> str:
        """Return a summary for a pull request body, naming ``mirror`` if given."""
        sections = [
            ("Updated to a newer Zenodo version", self.updated),
            ("Added to zenodo_ids.json (published by maintainers)", self.added),
            ("Removed from or missing in the mirror (nothing changed)", self.removed),
            ("Not in the mirror yet (nothing changed)", self.not_mirrored),
            (
                "Newer version is a different pipeline (nothing changed)",
                self.other_pipeline,
            ),
            ("Local changes not published (nothing changed)", self.unpublished),
            ("Not linked to a Zenodo record (nothing changed)", self.unlinked),
        ]
        lines = ["# Update `zenodo_ids.json`" + (" (dry run)" if dry_run else ""), ""]
        if mirror is not None:
            lines += [
                f"Pulled from {mirror.markdown_link()}, a mirror of the Zenodo "
                "pipeline store.",
                "",
            ]
        for title, items in sections:
            if items:
                lines += [f"## {title}", "", *(f"- {item}" for item in items), ""]
        lines.append(f"Up to date: {self.unchanged} pipeline(s).")
        return "\n".join(lines) + "\n"


def pull_from_mirror(
    repo_root: Path,
    mirror: Mirror,
    zenodo_ids_path: Path,
    pipeline_globs: list[str],
    dry_run: bool = False,
) -> SyncResult:
    """Sync the repo's bundles and ``zenodo_ids.json`` with the mirror.

    Nothing is written when ``dry_run`` is set. Raises SyncError if the mirror
    can't be read or a mirrored file doesn't match its checksum, and ValueError
    if ``zenodo_ids.json`` is invalid.
    """
    index = mirror.read_index()
    by_concept = {entry.concept_id: entry for entry in index.concepts}
    ids = ZenodoIds.read(zenodo_ids_path)
    result = SyncResult()

    # Linked to the version they match, so that the loop below updates them.
    for bundle in discover_bundles(repo_root, pipeline_globs):
        path = relative_path(bundle.path, repo_root)
        if ids.by_path(path) is not None:
            continue
        if bundle.pipeline_type is None:
            result.unlinked.append(f"`{path}`: unknown pipeline type")
            continue
        try:
            files = bundle_files(bundle.path)
        except ValueError as error:
            result.unlinked.append(f"`{path}`: {error}")
            continue
        key = (
            bundle.pipeline_type.value,
            bundle.pipeline_name,
            bundle.pipeline_version,
        )
        candidates = [
            entry
            for entry in index.concepts
            if _pipeline(entry) == key and entry.concept_id not in ids.concepts
        ]
        matches = []
        for entry in candidates:
            record_id = _matching_version(entry, files, mirror)
            if record_id is not None:
                matches.append((entry.concept_id, record_id))
        if len(matches) == 1:
            concept_id, record_id = matches[0]
            ids.concepts[concept_id] = ZenodoIdEntry(path=path, record_id=record_id)
            result.added.append(f"`{path}`: concept {concept_id}, record {record_id}")
        elif matches:
            concepts = ", ".join(concept_id for concept_id, _ in matches)
            result.unlinked.append(f"`{path}`: matches several concepts: {concepts}")
        elif candidates:
            concepts = ", ".join(
                f"concept {e.concept_id} (latest record {e.latest_record_id})"
                for e in candidates
            )
            result.unlinked.append(f"`{path}`: files differ from {concepts}")
        else:
            result.unlinked.append(f"`{path}`: no Zenodo record of this pipeline")

    for concept_id, recorded in sorted(ids.concepts.items()):
        entry = by_concept.get(concept_id)
        bundle_dir = repo_root / recorded.path
        label = f"`{recorded.path}` (concept {concept_id})"
        if entry is None:
            result.removed.append(f"{label}: not in the mirror")
        elif entry.latest_record_id in entry.removed_record_ids:
            result.removed.append(
                f"{label}: latest version {entry.latest_record_id} was removed"
            )
        elif recorded.record_id not in entry.record_ids:
            # Published after the mirror last synced: don't roll it back.
            result.not_mirrored.append(
                f"{label}: version {recorded.record_id} not in the mirror yet"
            )
        elif _is_newer(entry, recorded.record_id):
            if not _same_pipeline(bundle_dir, entry):
                pipeline_type, name, version = _pipeline(entry)
                result.other_pipeline.append(
                    f"{label}: {entry.latest_record_id} is "
                    f"{pipeline_type} {name} {version}"
                )
                continue
            _apply(entry, bundle_dir, mirror, dry_run)
            result.updated.append(
                f"{label}: {recorded.record_id} -> {entry.latest_record_id}"
            )
            ids.concepts[concept_id] = ZenodoIdEntry(
                path=recorded.path, record_id=entry.latest_record_id
            )
        elif recorded.record_id in entry.removed_record_ids:
            result.removed.append(f"{label}: version {recorded.record_id} was removed")
        elif _differs(bundle_dir, entry):
            result.unpublished.append(f"{label}: files differ from the record")
        else:
            result.unchanged += 1

    if result.changed and not dry_run:
        ids.write(zenodo_ids_path)
    return result


def published_records(
    index: MirrorIndex,
    pipeline_type: str | None,
    pipeline_name: str | None,
    pipeline_version: str | None,
) -> list[IndexEntry]:
    """Return the concepts whose latest version is this pipeline version.

    Concepts whose latest version was removed from Zenodo are left out.
    """
    return [
        entry
        for entry in index.concepts
        if _pipeline(entry) == (pipeline_type, pipeline_name, pipeline_version)
        and entry.latest_record_id not in entry.removed_record_ids
    ]


def _md5s(entry: IndexEntry) -> dict[str, str]:
    return {f.key: f.md5 for f in entry.files}


def _pipeline(entry: IndexEntry) -> tuple[str | None, str | None, str | None]:
    return (entry.pipeline_type, entry.pipeline_name, entry.pipeline_version)


def _same_pipeline(bundle_dir: Path, entry: IndexEntry) -> bool:
    """Whether the bundle at ``bundle_dir``, if any, is the same pipeline version."""
    try:
        bundle = Bundle.from_dir(bundle_dir)
    except FileNotFoundError:
        return True
    pipeline_type = bundle.pipeline_type.value if bundle.pipeline_type else None
    return (pipeline_type, bundle.pipeline_name, bundle.pipeline_version) == (
        _pipeline(entry)
    )


def _matching_version(
    entry: IndexEntry, files: dict[str, str], mirror: Mirror
) -> str | None:
    """Return the newest version of ``entry`` whose files are ``files``, if any.

    Removed versions are skipped. Older versions' checksums come from their
    mirrored Zenodo record.
    """
    if _md5s(entry) == files:
        return entry.latest_record_id
    for record_id in reversed(entry.record_ids):
        if record_id in (entry.latest_record_id, *entry.removed_record_ids):
            continue
        relative = (
            record_dir(entry.concept_id, record_id) / RECORD_FILENAME
        ).as_posix()
        try:
            record = json.loads(mirror.read_bytes(relative))
            checksums = get_file_checksums(record)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise SyncError(f"Invalid {relative}: {error}") from None
        if {key: md5 for key, (_, md5) in checksums.items()} == files:
            return record_id
    return None


def _is_newer(entry: IndexEntry, record_id: str) -> bool:
    """Whether the latest version is newer than ``record_id``, one of the versions."""
    if entry.latest_record_id == record_id:
        return False
    ids = entry.record_ids
    if entry.latest_record_id in ids:
        return ids.index(record_id) < ids.index(entry.latest_record_id)
    return True


def _differs(path: Path, entry: IndexEntry) -> bool:
    """Whether the bundle at ``path`` differs from the latest version's files."""
    try:
        return bundle_files(path) != _md5s(entry)
    except (OSError, ValueError):
        return True


def _apply(entry: IndexEntry, bundle_dir: Path, mirror: Mirror, dry_run: bool) -> None:
    """Make ``bundle_dir`` hold exactly the latest version's files."""
    contents = {}
    for file in entry.files:
        if "/" in file.key or file.key in ("", ".", ".."):
            raise SyncError(f"Unsupported file name in {entry.concept_id}: {file.key}")
        data = mirror.read_bytes(f"{entry.path.rstrip('/')}/{file.key}")
        if hashlib.md5(data).hexdigest() != file.md5:
            raise SyncError(f"Checksum mismatch for {entry.path}/{file.key}")
        contents[file.key] = data
    if dry_run:
        return
    bundle_dir.mkdir(parents=True, exist_ok=True)
    for existing in bundle_dir.iterdir():
        if existing.name not in contents:
            if existing.is_dir():
                shutil.rmtree(existing)
            else:
                existing.unlink()
    for name, data in contents.items():
        (bundle_dir / name).write_bytes(data)
