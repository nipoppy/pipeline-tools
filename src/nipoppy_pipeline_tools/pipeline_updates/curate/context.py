"""What curation knows about the new and reference versions of a pipeline."""

from __future__ import annotations

import difflib
import importlib.resources
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import json5
from nipoppy.config.pipeline import BasePipelineConfig
from nipoppy.layout import DatasetLayout
from nipoppy.pipeline_validation import PIPELINE_TYPE_TO_CLASS

if TYPE_CHECKING:
    from nipoppy_pipeline_tools.pipeline_updates.curate.prompts import LazyDiffSummary

logger = logging.getLogger(__name__)

# Nipoppy substitutions, from its documentation
DEFAULT_SUBSTITUTIONS_REFERENCE = Path(
    str(
        importlib.resources.files("nipoppy_pipeline_tools")
        / "data"
        / "substitutions_reference.json"
    )
)
DEFAULT_N_MAX_RETRIES = 3

# pipeline config file
CONFIG_FILENAME = DatasetLayout.fname_pipeline_config

# step file names that are referenced in a pipeline config
STEP_FILE_KEYS = [
    "INVOCATION_FILE",
    "HPC_CONFIG_FILE",
    "TRACKER_CONFIG_FILE",
]

# extension that curated step files (other than the descriptor) must have
STEP_FILE_EXTENSION = ".json5"

# step file that keeps the reference file name and content
PYBIDS_IGNORE_FILE_KEY = "PYBIDS_IGNORE_FILE"

# step files copied from the reference version instead of being curated by the LLM
COPIED_STEP_FILE_KEYS = ("HPC_CONFIG_FILE", PYBIDS_IGNORE_FILE_KEY)

# step files that the LLM curates, so it can fix what nipoppy-pipeline-tools reports
CURATED_STEP_FILE_KEYS = ("INVOCATION_FILE", "TRACKER_CONFIG_FILE")

# files of the reference version that its config.json doesn't name
OTHER_FILE_ROLE = "OTHER_FILE"

# file roles as shown in the PR description
ROLE_LABELS = {
    OTHER_FILE_ROLE: "other file",
    "CONFIG_FILE": "pipeline config",
    "DESCRIPTOR_FILE": "Boutiques descriptor",
    "INVOCATION_FILE": "invocation",
    "HPC_CONFIG_FILE": "HPC config",
    "TRACKER_CONFIG_FILE": "tracker",
    PYBIDS_IGNORE_FILE_KEY: "PyBIDS ignore patterns",
}


@dataclass(frozen=True)
class FileEntry:
    """A config file referenced by a pipeline step."""

    role: str
    path: Path
    step_name: str
    descriptor_path: Path | None = None


@dataclass
class FileOutcome:
    """Summary of what the run did with one file in the output directory."""

    path: Path
    role: str
    step_name: str
    action: str
    # path of the reference version of the file, used for the PR description diff
    reference_path: Path | None = None
    n_attempts: int = 0
    passed: bool | None = None


@dataclass(frozen=True)
class ToolFinding:
    """A finding of nipoppy-pipeline-tools.

    ``file`` is relative to the pipeline directory, or None if the finding is
    about the whole pipeline.
    """

    check_id: str
    message: str
    file: str | None = None


@dataclass
class PipelineToolsResult:
    """Findings of nipoppy-pipeline-tools for the curated config.

    ``errors`` block the PR. ``command_diff`` maps step names to the changes in
    the rendered command line against the reference version. ``setup_error``
    says why the checks couldn't run, if they didn't.
    """

    errors: list[ToolFinding] = field(default_factory=list)
    warnings: list[ToolFinding] = field(default_factory=list)
    command_diff: dict[str, str] = field(default_factory=dict)
    setup_error: str | None = None


@dataclass
class Context:
    """Context related to a pipeline."""

    pipeline_name: str
    pipeline_version: str
    pipeline_type: str
    new_config_dir: Path
    new_variables: dict[str, str]
    new_files: dict[str, FileEntry]
    reference_version: str
    reference_config_dir: Path
    reference_files: dict[str, FileEntry]
    reference_config_data: dict
    starting_config: dict
    diff: str | None
    # per reference step, the fields it leaves out, with Nipoppy's defaults
    reference_step_defaults: list[dict[str, Any]] = field(default_factory=list)
    diff_summary: LazyDiffSummary | None = None
    descriptor_diff: str | None = None
    substitutions: dict | None = None
    llm_model: str | None = None
    max_retries: int = DEFAULT_N_MAX_RETRIES
    # GitHub repository of the pipeline as "owner/name", for links to its changes
    github_repo: str | None = None
    # "releases" if the pipeline publishes GitHub releases, "tags" if only tags
    version_source: str | None = None
    file_outcomes: list[FileOutcome] = field(default_factory=list)
    # invocation JSON Schemas already generated, keyed by descriptor path
    invocation_schemas: dict[Path, str] = field(default_factory=dict)
    pipeline_tools: PipelineToolsResult | None = None
    # authoring repo whose settings the pipeline-tools checks use
    repo_root: Path = field(default_factory=Path)
    config_dir: Path | None = None


def read_config_data(config_dir: str | Path) -> dict[str, Any]:
    """Read the pipeline config.json in ``config_dir`` as a dict."""
    config_path = Path(config_dir) / CONFIG_FILENAME
    if not config_path.is_file():
        raise FileNotFoundError(f"Config file not found at {config_path}.")
    return json5.loads(config_path.read_text())


def parse_config(data: dict[str, Any]) -> BasePipelineConfig:
    """Validate config ``data`` with the Nipoppy model for its pipeline type."""
    config = BasePipelineConfig(**data)
    return PIPELINE_TYPE_TO_CLASS[config.PIPELINE_TYPE](**data)


def read_config(config_dir: str | Path) -> BasePipelineConfig:
    """Read and validate the pipeline config.json in ``config_dir``."""
    return parse_config(read_config_data(config_dir))


def file_key(step_name: str, role: str) -> str:
    """Build a unique key for a step config file."""
    return f"{step_name}:{role}"


def enumerate_step_files(
    config: BasePipelineConfig, config_dir: str | Path
) -> dict[str, FileEntry]:
    """Return the step files named in ``config``, keyed by step name and role.

    The files are not required to exist in ``config_dir``.
    """
    files = {}
    for step in config.STEPS:
        step_name = step.NAME
        descriptor_path = None
        if step.DESCRIPTOR_FILE is not None:
            descriptor_path = Path(config_dir) / str(step.DESCRIPTOR_FILE)
        for role in [*STEP_FILE_KEYS, PYBIDS_IGNORE_FILE_KEY]:
            file_name = getattr(step, role, None)
            if file_name is None:
                continue
            file_path = Path(config_dir) / str(file_name)
            files[file_key(step_name, role)] = FileEntry(
                role=role,
                path=file_path,
                step_name=step_name,
                descriptor_path=descriptor_path,
            )
    return files


def _read_descriptor_path(
    config: BasePipelineConfig, config_dir: str | Path
) -> Path | None:
    """Return the path of the first descriptor file in ``config``, or None."""
    for step in config.STEPS:
        file_name = getattr(step, "DESCRIPTOR_FILE", None)
        if file_name is not None:
            return Path(config_dir) / str(file_name)
    return None


def _normalized_json_lines(path: Path) -> list[str]:
    """Return the JSON in ``path`` with sorted keys and fixed indentation, as lines."""
    return json.dumps(
        json5.loads(path.read_text()), indent=2, sort_keys=True
    ).splitlines()


def _descriptor_diff(
    reference_dir: Path,
    reference_config: BasePipelineConfig,
    config_dir: Path,
    config: BasePipelineConfig,
) -> str | None:
    """Build a unified diff of the pipeline descriptors between versions.

    Returns None if either config has no descriptor file.
    """
    reference_path = _read_descriptor_path(reference_config, reference_dir)
    new_path = _read_descriptor_path(config, config_dir)
    if reference_path is None or new_path is None:
        return None
    return "\n".join(
        difflib.unified_diff(
            _normalized_json_lines(reference_path),
            _normalized_json_lines(new_path),
            fromfile=str(reference_path),
            tofile=str(new_path),
            lineterm="",
        )
    )


def step_defaults(
    config: BasePipelineConfig, data: dict[str, Any]
) -> list[dict[str, Any]]:
    """Return, for each step of ``config``, the fields its ``data`` leaves out.

    Each field has the value Nipoppy uses by default. Only single-valued fields
    other than the step name and files are included.
    """
    skipped = {"NAME", "DESCRIPTOR_FILE", *STEP_FILE_KEYS, PYBIDS_IGNORE_FILE_KEY}
    defaults = []
    for step, step_data in zip(config.STEPS, data.get("STEPS", []), strict=True):
        defaults.append(
            {
                key: value
                for key, value in step.model_dump(mode="json").items()
                if key not in step_data
                and key not in skipped
                and not isinstance(value, dict | list)
            }
        )
    return defaults


def _read_diff_file(diff_path: str | Path | None) -> str | None:
    """Read the diff text from a file, if provided."""
    if diff_path is None:
        return None
    return Path(diff_path).read_text()


def read_substitutions_reference(path: str | Path | None = None) -> dict[str, Any]:
    """Read the substitutions reference JSON file."""
    if path is None:
        path = DEFAULT_SUBSTITUTIONS_REFERENCE
    return json5.loads(Path(path).read_text())


def build_context(
    config_dir: str | Path,
    reference_dir: str | Path,
    diff_path: str | Path | None = None,
) -> Context:
    """Build the prompt context from reference configs and pipeline metadata."""
    config_dir = Path(config_dir)
    reference_dir = Path(reference_dir)
    starting_config = read_config_data(config_dir)
    config = parse_config(starting_config)
    reference_config_data = read_config_data(reference_dir)
    reference_config = parse_config(reference_config_data)
    descriptor_diff = _descriptor_diff(
        reference_dir, reference_config, config_dir, config
    )
    return Context(
        pipeline_name=config.NAME,
        pipeline_version=config.VERSION,
        pipeline_type=config.PIPELINE_TYPE.value,
        new_config_dir=config_dir,
        new_variables=config.VARIABLES,
        new_files=enumerate_step_files(config, config_dir),
        reference_version=reference_config.VERSION,
        reference_config_dir=reference_dir,
        reference_files=enumerate_step_files(reference_config, reference_dir),
        reference_config_data=reference_config_data,
        starting_config=starting_config,
        reference_step_defaults=step_defaults(reference_config, reference_config_data),
        diff=_read_diff_file(diff_path),
        descriptor_diff=descriptor_diff,
    )
