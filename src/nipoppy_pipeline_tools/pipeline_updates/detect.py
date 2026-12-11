"""Find new upstream versions of the pipelines with ``updates`` settings."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import json5
from packaging.version import InvalidVersion, Version

from nipoppy_pipeline_tools.bundle import Bundle, relative_path
from nipoppy_pipeline_tools.config import ChecksConfig, UpdateSettings
from nipoppy_pipeline_tools.errors import SetupError
from nipoppy_pipeline_tools.pipeline_updates.curate.context import read_config
from nipoppy_pipeline_tools.schemas.update_history import UpdateHistory

logger = logging.getLogger(__name__)


class GitHubError(Exception):
    """The gh command failed. The message is its error output."""


def gh(*args: str) -> str:
    """Return the output of ``gh args``. Raises GitHubError if it fails."""
    try:
        result = subprocess.run(
            ["gh", *args], capture_output=True, text=True, check=True
        )
    except OSError as error:
        raise GitHubError(str(error)) from None
    except subprocess.CalledProcessError as error:
        raise GitHubError((error.stderr or str(error)).strip()) from None
    return result.stdout


def fetch_versions(repo: str, version_source: str) -> list[str]:
    """Return the names of the releases or tags of GitHub repository ``repo``."""
    if version_source == "releases":
        endpoint, query = f"repos/{repo}/releases", ".[].tag_name"
    else:
        endpoint, query = f"repos/{repo}/tags", ".[].name"
    output = gh("api", "--paginate", endpoint, "--jq", query)
    return [line.strip() for line in output.splitlines() if line.strip()]


def has_open_pull_request(branch: str) -> bool:
    """Whether the current repository has an open pull request from ``branch``."""
    output = gh("pr", "list", "--head", branch, "--state", "open", "--json", "number")
    return bool(json.loads(output))


def version_name(tag: str) -> str:
    """Return the version that git ``tag`` names, without a ``v`` prefix."""
    return tag[1:] if tag[:1] in ("v", "V") and tag[1:2].isdigit() else tag


def _releases_after(raw_versions: list[str], latest: Version) -> list[str]:
    """Return the tags in ``raw_versions`` newer than ``latest``, oldest first.

    Names that aren't versions, and pre-releases, are left out.
    """
    newer = []
    for raw in raw_versions:
        try:
            version = Version(raw)
        except InvalidVersion:
            continue
        if not version.is_prerelease and version > latest:
            newer.append((version, raw))
    return [raw for _, raw in sorted(newer)]


def _same_version(a: str, b: str) -> bool:
    """Whether ``a`` and ``b`` are the same version, e.g. ``v1.0`` and ``1.0``."""
    try:
        return Version(a) == Version(b)
    except InvalidVersion:
        return a == b


def reference_bundle(
    name: str, history: UpdateHistory, bundles: list[Bundle]
) -> Bundle:
    """Return the bundle of pipeline ``name`` at its latest version in ``history``.

    Raises SetupError if the history has no version of the pipeline, or if there
    isn't exactly one bundle of that version.
    """
    latest = history.latest(name)
    if latest is None:
        raise SetupError(
            f"{name} has updates settings but no versions in the update history."
        )
    found = [
        b
        for b in bundles
        if b.pipeline_name == name and _same_version(b.pipeline_version, latest)
    ]
    if len(found) != 1:
        raise SetupError(
            f"{name}: expected one pipeline directory for its latest version in the "
            f"update history, {latest}; found {len(found)}."
        )
    return found[0]


def descriptors(
    name: str, settings: UpdateSettings, reference: Bundle
) -> list[dict[str, str]]:
    """Return the descriptors to generate for a new version of pipeline ``name``.

    There is one per descriptor file of the ``reference`` config's steps, with
    its file name, program name (the reference descriptor's ``name``) and
    parser. Raises SetupError if the settings don't give one parser for each.
    """
    config = read_config(reference.path)
    found: dict[str, dict[str, str]] = {}
    for step in config.STEPS:
        if step.DESCRIPTOR_FILE is None:
            continue
        file_name = str(step.DESCRIPTOR_FILE)
        parser = settings.parser(step.NAME)
        if parser is None:
            raise SetupError(
                f"{name}: updates.steps has no parser for step {step.NAME}."
            )
        descriptor = found.setdefault(
            file_name,
            {
                "descriptor_file": file_name,
                "prog_name": json5.loads((reference.path / file_name).read_text()).get(
                    "name", name
                ),
                "parser_type": parser.parser_type,
                "parser_location": parser.parser_location,
            },
        )
        if (descriptor["parser_type"], descriptor["parser_location"]) != (
            parser.parser_type,
            parser.parser_location,
        ):
            raise SetupError(
                f"{name}: the steps that use {file_name} must have the same parser."
            )
    if settings.steps is not None:
        unknown = set(settings.steps) - {step.NAME for step in config.STEPS}
        if unknown:
            raise SetupError(
                f"{name}: updates.steps names steps that the reference config "
                f"doesn't have: {', '.join(sorted(unknown))}."
            )
    elif len(found) > 1:
        raise SetupError(
            f"{name}: the reference config's steps use {len(found)} descriptors; "
            "give each step's parser in updates.steps."
        )
    if not found:
        raise SetupError(f"{name}: the reference config has no descriptor.")
    return list(found.values())


def descriptor_matrix(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return one job matrix entry per descriptor of each version in ``entries``."""
    return [
        {
            "name": entry["name"],
            "tag": entry["tag"],
            "version": entry["version"],
            "github_repo": entry["github_repo"],
            "docker_image": entry["docker_image"],
            **descriptor,
        }
        for entry in entries
        for descriptor in entry["descriptors"]
    ]


def output_dir(reference: Bundle, version: str) -> Path:
    """Return the directory for ``version``, next to the ``reference`` bundle."""
    return reference.path.parent / f"{reference.pipeline_name}-{version}"


def _matrix_entry(
    name: str,
    tag: str,
    settings: UpdateSettings,
    reference: Bundle,
    repo_root: Path,
    descriptor_list: list[dict[str, str]],
) -> dict[str, Any]:
    version = version_name(tag)
    return {
        "name": name,
        "tag": tag,
        "version": version,
        "reference_version": reference.pipeline_version,
        "pipeline_type": reference.pipeline_type_value,
        "reference_dir": relative_path(reference.path, repo_root),
        "output_dir": relative_path(output_dir(reference, version), repo_root),
        "github_repo": settings.github_repo,
        "version_source": settings.version_source,
        "descriptors": descriptor_list,
        "docker_image": settings.docker_image,
        "source_code_directory": settings.source_code_directory,
    }


def _skip_reason(
    entry: dict[str, Any], repo_root: Path, pr_branch_prefix: str | None
) -> str | None:
    """Return why ``entry`` is left out of the matrix, or None to keep it."""
    if (repo_root / entry["output_dir"]).exists():
        return f"{entry['output_dir']} already exists"
    if pr_branch_prefix is not None:
        branch = f"{pr_branch_prefix}{entry['name']}-{entry['version']}"
        if has_open_pull_request(branch):
            return f"an open pull request from {branch} already exists"
    return None


def detect_new_versions(
    repo_root: Path,
    config: ChecksConfig,
    history: UpdateHistory,
    bundles: list[Bundle],
    pr_branch_prefix: str | None = None,
) -> list[dict[str, Any]]:
    """Return a job matrix entry for each new version of each pipeline.

    A new version is a final GitHub release or tag newer than the latest version
    in ``history``, whose pipeline directory in ``bundles`` is the reference.
    Each entry has the git ``tag`` and the ``version``, which is the tag
    without a ``v`` prefix.
    Versions whose output directory exists, or that have an open pull request
    from ``<pr_branch_prefix><name>-<version>``, are left out with a warning.
    Raises SetupError if a pipeline has no usable history, and GitHubError if gh
    fails.
    """
    entries = []
    for name, pipeline in sorted(config.setup.pipelines.items()):
        settings = pipeline.updates
        if settings is None:
            continue
        reference = reference_bundle(name, history, bundles)
        descriptor_list = descriptors(name, settings, reference)
        upstream = fetch_versions(settings.github_repo, settings.version_source)
        for tag in _releases_after(upstream, Version(history.latest(name))):
            entry = _matrix_entry(
                name, tag, settings, reference, repo_root, descriptor_list
            )
            reason = _skip_reason(entry, repo_root, pr_branch_prefix)
            if reason is None:
                entries.append(entry)
            else:
                logger.warning("Skipping %s %s: %s.", name, entry["version"], reason)
    return entries
