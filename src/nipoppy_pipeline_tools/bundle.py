"""Bundle discovery, paths, hashing and reference resolution."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from nipoppy.env import PipelineTypeEnum
from nipoppy.layout import DatasetLayout
from nipoppy.utils.utils import load_json
from packaging.version import InvalidVersion, Version

from nipoppy_pipeline_tools.git import tracked_files

CONFIG_FILENAME = DatasetLayout.fname_pipeline_config


@dataclass(frozen=True)
class Bundle:
    """A pipeline config bundle directory."""

    path: Path
    pipeline_type: PipelineTypeEnum | None
    pipeline_name: str
    pipeline_version: str

    @property
    def pipeline_type_value(self) -> str | None:
        """Return the pipeline type as text, e.g. "processing", or None if unknown."""
        return self.pipeline_type.value if self.pipeline_type else None

    @classmethod
    def from_dir(cls, path: str | Path) -> Bundle:
        """Read name, version and type from ``config.json`` in ``path``.

        Name and version are empty strings, and the type is None, if
        ``config.json`` is missing or invalid or the value isn't a string; the
        check ``static/nipoppy/config`` reports the problem. Raises FileNotFoundError
        if ``path`` isn't a directory.
        """
        path = Path(path)
        if not path.is_dir():
            raise FileNotFoundError(f"Pipeline directory not found: {path}")
        try:
            config = load_json(path / CONFIG_FILENAME, allow_json5=True)
        except (OSError, ValueError):
            config = None
        if not isinstance(config, dict):
            config = {}
        try:
            pipeline_type = PipelineTypeEnum(config.get("PIPELINE_TYPE"))
        except ValueError:
            pipeline_type = None
        return cls(
            path=path,
            pipeline_type=pipeline_type,
            pipeline_name=_string(config.get("NAME")),
            pipeline_version=_string(config.get("VERSION")),
        )


def relative_path(path: str | Path, repo_root: str | Path) -> str:
    """Return ``path`` relative to ``repo_root`` in POSIX form.

    Raises ValueError if ``path`` is outside ``repo_root``.
    """
    relative = path_in_repo(path, repo_root)
    if relative is None:
        raise ValueError(
            f"{path} is outside the repo root {repo_root}. Pipelines must be in "
            "the repo, since reports and policy exemptions use paths relative to "
            "it; set --repo-root to the repo that contains them."
        )
    return relative


def path_in_repo(path: str | Path, repo_root: str | Path) -> str | None:
    """Return ``path`` relative to ``repo_root`` in POSIX form, or None if outside."""
    try:
        relative = Path(path).resolve().relative_to(Path(repo_root).resolve())
    except ValueError:
        return None
    return PurePosixPath(relative).as_posix()


def discover_bundles(repo_root: str | Path, globs: list[str]) -> list[Bundle]:
    """Find bundle directories under ``repo_root`` matching ``globs``.

    Only directories with a ``config.json`` are returned, sorted by path. In a git
    repo, bundles whose ``config.json`` isn't tracked are left out.
    """
    repo_root = Path(repo_root)
    tracked = tracked_files(repo_root)
    paths = {
        p
        for pattern in globs
        for p in repo_root.glob(pattern)
        if (p / CONFIG_FILENAME).is_file()
        and (tracked is None or (p / CONFIG_FILENAME).resolve() in tracked)
    }
    return [Bundle.from_dir(p) for p in sorted(paths)]


def bundle_files(path: str | Path) -> dict[str, str]:
    """Return the MD5 checksum of every file in the bundle at ``path``, by file name.

    This is how ``nipoppy pipeline upload`` and Zenodo identify a bundle's files,
    so it can be compared directly with a record's checksums. Raises ValueError
    if the bundle has a subdirectory, because upload would send it but the map
    wouldn't cover it.
    """
    entries = sorted(Path(path).iterdir())
    subdirs = [p.name for p in entries if p.is_dir()]
    if subdirs:
        raise ValueError(f"Pipeline directory has subdirectories: {subdirs}")
    return {p.name: hashlib.md5(p.read_bytes()).hexdigest() for p in entries}


def resolve_reference(
    bundle: Bundle,
    repo_root: Path,
    bundles: list[Bundle],
    cli_reference: str | None = None,
    config_reference: str | None = None,
) -> Bundle | None:
    """Return the reference bundle to diff ``bundle`` against, or None.

    The first of these wins: ``cli_reference`` (a path), ``config_reference``
    (relative to ``repo_root``), then the highest earlier version of the same
    pipeline among ``bundles``. A reference that is ``bundle`` itself is ignored.
    Raises FileNotFoundError if a given reference has no ``config.json``, and
    NotImplementedError for ``zenodo:`` references.
    """
    for reference, base in ((cli_reference, Path.cwd()), (config_reference, repo_root)):
        if reference is None:
            continue
        if reference.startswith("zenodo:"):
            raise NotImplementedError("zenodo: references need ZenodoAPI additions.")
        path = base / reference
        if not (path / CONFIG_FILENAME).is_file():
            raise FileNotFoundError(f"Reference has no {CONFIG_FILENAME}: {path}")
        if path.resolve() != bundle.path.resolve():
            return Bundle.from_dir(path)
    return _previous_version(bundle, bundles)


def _previous_version(bundle: Bundle, bundles: list[Bundle]) -> Bundle | None:
    try:
        current = Version(bundle.pipeline_version)
    except InvalidVersion:
        return None
    earlier = []
    for other in bundles:
        if (other.pipeline_name, other.pipeline_type) != (
            bundle.pipeline_name,
            bundle.pipeline_type,
        ):
            continue
        try:
            version = Version(other.pipeline_version)
        except InvalidVersion:
            continue
        if version < current:
            earlier.append((version, other))
    return max(earlier, key=lambda item: item[0])[1] if earlier else None


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""
