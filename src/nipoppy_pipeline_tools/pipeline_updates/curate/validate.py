"""Validation of the curated config files, including the pipeline-tools checks."""

from __future__ import annotations

import logging
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import json5

from nipoppy_pipeline_tools.bundle import Bundle, discover_bundles
from nipoppy_pipeline_tools.checking import run_checks
from nipoppy_pipeline_tools.config import CONFIG_DIRNAME, load_config
from nipoppy_pipeline_tools.findings import Report, Tier
from nipoppy_pipeline_tools.nipoppy_cli import executable
from nipoppy_pipeline_tools.pipeline_updates.curate.context import (
    CONFIG_FILENAME,
    CURATED_STEP_FILE_KEYS,
    STEP_FILE_EXTENSION,
    STEP_FILE_KEYS,
    Context,
    FileEntry,
    PipelineToolsResult,
    ToolFinding,
    parse_config,
    step_defaults,
)

logger = logging.getLogger(__name__)

# config fields that must be kept identical to the starting config
IMMUTABLE_CONFIG_FIELDS = ("NAME", "VERSION", "PIPELINE_TYPE", "SCHEMA_VERSION")

# leftover markers in starting files that indicate unfilled values
INVOCATION_PLACEHOLDER_PATTERN = re.compile(
    r"example_[a-zA-Z0-9_]+|/path/to/[a-zA-Z0-9_]+"
)
TRACKER_PLACEHOLDER_MARKER = "_example.txt"

# pipeline-tools checks of the curated config, named as in the PR description
PIPELINE_TOOLS_COMMAND = "nipoppy-pipeline-tools"
PIPELINE_TOOLS_TIERS = [Tier.STATIC, Tier.SIMULATION]
# shown in the PR description instead of as a warning
PIPELINE_TOOLS_COMMAND_DIFF_CHECK = "simulation/command-diff"


def validate_file(entry: FileEntry) -> list[str]:
    """Check that a single curated file is JSON5 without leftover placeholders.

    Returns a list of issues. nipoppy-pipeline-tools checks the contents once
    every file is curated.
    """
    issues = []
    content = entry.path.read_text()
    try:
        json5.loads(content)
    except ValueError as exception:
        issues.append(f"File is not valid JSON: {entry.path} ({exception})")
        return issues
    if entry.role == "INVOCATION_FILE" and INVOCATION_PLACEHOLDER_PATTERN.search(
        content
    ):
        issues.append(f"Invocation file contains unfilled placeholders: {entry.path}")
    if entry.role == "TRACKER_CONFIG_FILE" and TRACKER_PLACEHOLDER_MARKER in content:
        issues.append(
            f"Tracker config file contains unfilled example placeholders: {entry.path}"
        )
    return issues


def validate_config_file(context: Context) -> list[str]:
    """Check the curated config.json and return a list of issues."""
    config_path = context.new_config_dir / CONFIG_FILENAME
    try:
        content = config_path.read_text()
    except FileNotFoundError:
        return [f"File not found: {config_path}"]
    try:
        data = json5.loads(content)
    except ValueError as error:
        return [f"File is not valid JSON: {config_path} ({error})"]
    try:
        parse_config(data)
    except Exception as error:
        return [f"Config file is invalid: {config_path} ({error})"]
    # a field left out has Nipoppy's default, as in the reference steps
    steps = _with_defaults(data)
    issues = [
        f"Config field '{field}' must remain unchanged."
        for field in IMMUTABLE_CONFIG_FIELDS
        if data.get(field) != context.starting_config.get(field)
    ]
    issues.extend(_validate_steps(context, steps, reference_steps(context)))
    return issues


def _with_defaults(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the steps of config ``data`` with the defaults they leave out."""
    steps = data.get("STEPS", [])
    defaults = step_defaults(parse_config(data), data)
    return [{**d, **step} for step, d in zip(steps, defaults, strict=True)]


def reference_steps(context: Context) -> list[dict[str, Any]]:
    """Return the reference config's steps, with the defaults they leave out."""
    steps = context.reference_config_data.get("STEPS", [])
    defaults = context.reference_step_defaults or [{} for _ in steps]
    return [
        {**step_defaults, **step}
        for step, step_defaults in zip(steps, defaults, strict=True)
    ]


def _validate_steps(
    context: Context, steps: list[dict[str, Any]], reference_steps: list[dict[str, Any]]
) -> list[str]:
    """Check the curated ``steps`` against ``reference_steps`` and the starting config.

    Returns a list of issues.
    """
    if len(steps) != len(reference_steps):
        return [
            f"Config field 'STEPS' is missing or has {len(steps)} elements, "
            f"but the reference config has {len(reference_steps)} elements."
        ]
    starting_steps = _with_defaults(context.starting_config)
    issues = []
    for i_step, (step, reference_step) in enumerate(
        zip(steps, reference_steps, strict=True)
    ):
        label = f"STEPS[{i_step}]"
        if step.get("NAME") != reference_step.get("NAME"):
            issues.append(
                f"{label}.NAME must be {reference_step.get('NAME')!r} like in the "
                f"reference config, got {step.get('NAME')!r}."
            )
        issues.extend(_validate_step_descriptor(context, step, label))
        issues.extend(_validate_step_files(step, reference_step, label))
        # Steps beyond the starting config only have the reference to compare with.
        starting_step = starting_steps[i_step] if i_step < len(starting_steps) else None
        issues.extend(_validate_step_fields(step, reference_step, starting_step, label))
    return issues


def _is_descriptor(path: Path) -> bool:
    """Return True if ``path`` is a valid Boutiques descriptor."""
    process = subprocess.run(
        [executable("bosh"), "validate", str(path)], capture_output=True
    )
    return process.returncode == 0


def _validate_step_descriptor(
    context: Context, step: dict[str, Any], label: str
) -> list[str]:
    """Check that the step's DESCRIPTOR_FILE names a valid descriptor file.

    The file must be in the new config directory. Returns a list of issues.
    """
    # The descriptor is not curated, so it must point to an existing file.
    descriptor_file = step.get("DESCRIPTOR_FILE")
    if descriptor_file is None:
        return []
    descriptor_path = context.new_config_dir / descriptor_file
    if (
        Path(descriptor_file).name == descriptor_file
        and descriptor_path.is_file()
        and _is_descriptor(descriptor_path)
    ):
        return []
    candidates = sorted(
        path.name
        for path in context.new_config_dir.glob("*.json")
        if _is_descriptor(path)
    )
    return [
        f"{label}.DESCRIPTOR_FILE must be the name of one of these descriptor files: "
        f"{candidates}, got {descriptor_file!r}."
    ]


def _validate_step_files(
    step: dict[str, Any], reference_step: dict[str, Any], label: str
) -> list[str]:
    """Check the step's curated file names against ``reference_step``.

    Each file must be set if and only if the reference sets it, be a file name
    without a directory, keep the reference base name and use the curated file
    extension. Returns a list of issues.
    """
    issues = []
    for key in STEP_FILE_KEYS:
        file_name = step.get(key)
        reference_file_name = reference_step.get(key)
        if (file_name is None) != (reference_file_name is None):
            expected = "unset" if reference_file_name is None else "set"
            issues.append(
                f"{label}.{key} must be {expected} like in the reference config."
            )
            continue
        if file_name is None or reference_file_name is None:
            continue
        if Path(file_name).name != file_name:
            issues.append(
                f"{label}.{key} must be a file name without a directory, "
                f"got {file_name!r}."
            )
            continue
        reference_stem = Path(reference_file_name).stem
        if Path(file_name).stem != reference_stem:
            issues.append(
                f"{label}.{key}: expected base name {reference_stem!r} like in "
                f"the reference config, got {file_name!r}."
            )
        if Path(file_name).suffix != STEP_FILE_EXTENSION:
            issues.append(
                f"{label}.{key} must have a {STEP_FILE_EXTENSION} extension, "
                f"got {file_name!r}."
            )
    return issues


def _validate_step_fields(
    step: dict[str, Any],
    reference_step: dict[str, Any],
    starting_step: dict[str, Any] | None,
    label: str,
) -> list[str]:
    """Check the step's non-file fields against the reference and starting steps.

    A field must have the reference value if the reference sets it, and otherwise
    the starting value. If ``starting_step`` is None, only fields set in the
    reference are checked. Returns a list of issues.
    """
    checked_keys = {"NAME", "DESCRIPTOR_FILE", *STEP_FILE_KEYS}
    all_keys = step.keys() | reference_step.keys() | (starting_step or {}).keys()
    issues = []
    for key in sorted(all_keys - checked_keys):
        if key in reference_step:
            expected_value = reference_step[key]
        elif starting_step is not None:
            expected_value = starting_step.get(key)
        else:
            continue
        if step.get(key) != expected_value:
            issues.append(
                f"{label}.{key} must be {expected_value!r}, got {step.get(key)!r}."
            )
    return issues


def validate_output(context: Context) -> list[str]:
    """Validate the curated config directory and return a list of issues.

    The errors of the last nipoppy-pipeline-tools run, if any, are included.
    """
    issues = validate_config_file(context)
    for entry in context.new_files.values():
        issues.extend(validate_file(entry))
    if context.pipeline_tools is not None:
        issues.extend(format_finding(f) for f in context.pipeline_tools.errors)
    return issues


def check_report(context: Context) -> Report:
    """Run the pipeline-tools checks on the curated config and return the report.

    Uses the settings in the repo's config directory. Raises SetupError if the
    checks can't run.
    """
    config_dir = context.config_dir or context.repo_root / CONFIG_DIRNAME
    config = load_config(config_dir)
    bundle = Bundle.from_dir(context.new_config_dir)
    # The curated directory isn't tracked by git yet, so discovery leaves it out.
    bundles = [
        b
        for b in discover_bundles(context.repo_root, config.setup.pipeline_globs)
        if b.path.resolve() != bundle.path.resolve()
    ]
    with tempfile.TemporaryDirectory() as work_dir:
        return run_checks(
            config,
            config_dir,
            PIPELINE_TOOLS_TIERS,
            context.repo_root,
            [*bundles, bundle],
            [bundle],
            Path(work_dir),
            reference=str(context.reference_config_dir.resolve()),
        )


def run_pipeline_tools(context: Context) -> PipelineToolsResult:
    """Check the curated config with the static and simulation tiers.

    Blocking findings are errors and other warnings are warnings. If the checks
    can't run, the result has no findings and its ``setup_error`` says why.
    """
    try:
        report = check_report(context)
    except Exception as error:
        logger.error(f"{PIPELINE_TOOLS_COMMAND} couldn't run the checks: {error}")
        return PipelineToolsResult(setup_error=str(error))
    result = PipelineToolsResult()
    for pipeline in report.pipelines:
        for tier in pipeline.tiers.values():
            for finding in tier.findings:
                tool_finding = ToolFinding(
                    finding.check_id, finding.message, finding.file
                )
                if finding.blocking:
                    result.errors.append(tool_finding)
                elif (
                    finding.is_warning
                    and finding.check_id != PIPELINE_TOOLS_COMMAND_DIFF_CHECK
                ):
                    result.warnings.append(tool_finding)
            result.command_diff.update(tier.extras.get("command_diff", {}))
    return result


def format_finding(finding: ToolFinding) -> str:
    """Format ``finding`` as one issue, with the file it is about, if any."""
    where = f" in {finding.file}" if finding.file else ""
    return f"{finding.check_id}{where}: {finding.message}"


def files_with_errors(
    context: Context, result: PipelineToolsResult
) -> dict[str, list[str]]:
    """Return the curated step files that ``result`` has errors for.

    Maps keys of ``context.new_files`` to the formatted errors of that file.
    """
    keys_by_name = {
        entry.path.name: key
        for key, entry in context.new_files.items()
        if entry.role in CURATED_STEP_FILE_KEYS
    }
    files: dict[str, list[str]] = {}
    for finding in result.errors:
        key = keys_by_name.get(finding.file or "")
        if key is not None:
            files.setdefault(key, []).append(format_finding(finding))
    return files
