"""Prompts for the LLM, and the summaries of the changes between versions."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

import json5

from nipoppy_pipeline_tools.nipoppy_cli import executable
from nipoppy_pipeline_tools.pipeline_updates.curate import llm
from nipoppy_pipeline_tools.pipeline_updates.curate.context import (
    CONFIG_FILENAME,
    Context,
    FileEntry,
    file_key,
)
from nipoppy_pipeline_tools.pipeline_updates.curate.logs import format_issues

logger = logging.getLogger(__name__)

# keys of the structured diff summary produced by the LLM
DIFF_SUMMARY_KEYS = ("cli", "output_files")
DIFF_SUMMARY_LABELS = {"cli": "command-line", "output_files": "output file"}

# which diff summary sections are relevant to each curated file role
DIFF_SUMMARY_SECTIONS_BY_ROLE = {
    "INVOCATION_FILE": ("cli",),
    "TRACKER_CONFIG_FILE": ("output_files",),
    "CONFIG_FILE": (),
}

SYSTEM_PROMPT = (
    "You are an expert at standardizing and processing neuroimaging (e.g., MRI) data. "
    "You are well-versed in the open neuroinformatics ecosystem and familiar with "
    "standard pipelines in the field. "
    "You always follow the user's instructions exactly and "
    "always output only valid JSON5 content ('//' comments are allowed) "
    "without markdown, explanations, or code fences."
)

ROLE_GUIDANCE = {
    "INVOCATION_FILE": (
        "This is a Boutiques invocation file for the pipeline's descriptor. "
        "Provide a concrete value for every required input, replacing placeholders "
        "such as 'example_<name>' and '/path/to/<name>'. Include an optional input "
        "only if its value differs from the default in the descriptor. Use the "
        "Nipoppy template variables in the substitutions section below for dataset "
        "paths. Never hardcode paths."
    ),
    "HPC_CONFIG_FILE": (
        "This is a job scheduler configuration file. Provide sensible values "
        "for walltime, CPU core count, and memory."
    ),
    "TRACKER_CONFIG_FILE": (
        "This file lists the output files that show a participant and session were "
        "processed, as paths relative to the pipeline's output directory. Start "
        "from the paths in the reference file and do not add new tracked outputs. "
        "Use the summary of changes to update the paths: change a path if the file "
        "was renamed or moved, and remove a path if the pipeline no longer produces "
        "the file. Keep all other paths unchanged. Replace the example output "
        "filename '*_example.txt' with these paths."
    ),
    "CONFIG_FILE": (
        "This is the main pipeline configuration file. Keep the NAME, VERSION, "
        "PIPELINE_TYPE, and SCHEMA_VERSION fields unchanged. Make changes only to "
        "CONTAINER_CONFIG (for example BIND_PATHS and ENV_VARS), STEPS and "
        "VARIABLES. Prefer reusing existing variables from the reference file. "
        "The STEPS field must have the same number of steps as the reference file, "
        "with the same step names. File names must have the .json5 extension, "
        "except DESCRIPTOR_FILE, which must keep the file name from the current "
        "file, and PYBIDS_IGNORE_FILE, which must keep the file name from the "
        "reference file. Other non-file fields must keep their current value "
        "unless the reference file defines a value."
    ),
}

# sections of the substitutions reference relevant to each curated file role
SUBSTITUTIONS_SECTIONS_BY_ROLE = {
    "INVOCATION_FILE": ("common-substitutions", "pipeline-configuration-files"),
    "TRACKER_CONFIG_FILE": (
        "common-substitutions",
        "pipeline-configuration-files",
        "tracker-configuration-files",
    ),
    "CONFIG_FILE": ("common-substitutions", "pipeline-configuration-files"),
}

# pipeline type to invocation-file substitution section
PIPELINE_TYPE_SUBSTITUTIONS_SECTIONS = {
    "bidsification": "bidsification-pipeline-invocation-files",
    "processing": "processing-pipeline-invocation-files",
    "extraction": "extraction-pipeline-invocation-files",
}


class LazyDiffSummary:
    """A diff summary whose sections are computed on first access."""

    def __init__(
        self, llm_config: llm.LLMConfig, context: "Context", max_retries: int
    ) -> None:
        self.llm_config = llm_config
        self.context = context
        self.max_retries = max_retries
        self._cli: str | None = None
        self._output_files: str | None = None

    @property
    def cli(self) -> str:
        """Summarize CLI changes, computing and caching on first access."""
        if self._cli is None:
            if self.context.descriptor_diff:
                self._cli = summarize_section(
                    self.llm_config,
                    _build_cli_summary_prompt(self.context),
                    "cli",
                    self.max_retries,
                )
            else:
                self._cli = "No changes"
        return self._cli

    @property
    def output_files(self) -> str:
        """Summarize output file changes, computing and caching on first access."""
        if self._output_files is None:
            if self.context.diff is None:
                raise ValueError(
                    "A diff file is required to summarize the differences between "
                    "versions."
                )
            self._output_files = summarize_section(
                self.llm_config,
                _build_output_files_summary_prompt(self.context),
                "output_files",
                self.max_retries,
            )
        return self._output_files

    def computed_sections(self) -> dict[str, str | None]:
        """Return the sections computed so far, as a dict with None if not computed."""
        return {"cli": self._cli, "output_files": self._output_files}


def _build_cli_summary_prompt(context: Context) -> str:
    """Build the LLM prompt to summarize CLI changes from the descriptor diff."""
    return (
        f"Here is the diff between the reference version {context.reference_version} "
        f"and the current version {context.pipeline_version} of the pipeline's "
        "Boutiques descriptor:\n"
        f"{context.descriptor_diff}\n\n"
        "List the command-line arguments that were added, removed or renamed, or "
        "whose default or allowed values changed. Write one short line per "
        "argument, e.g. '- added --example-option (choices: a, b)'. "
        "Ignore changes to descriptions and documentation links. "
        'Produce a JSON response with key "cli", whose value is a string. '
        "If there are no relevant changes, report 'No changes'."
    )


def _build_output_files_summary_prompt(context: Context) -> str:
    """Build the LLM prompt to summarize output changes from the source diff."""
    return (
        f"Here is the diff between the reference version {context.reference_version} "
        f"and the current version {context.pipeline_version} of the pipeline's source "
        "code:\n"
        f"{context.diff}\n\n"
        "List the changes in this diff to the paths of the output files the pipeline "
        "writes: files that are added, removed, renamed or moved. Write one short "
        "line per change with the path patterns relative to the output directory, "
        "e.g. '- renamed: sub-<label>/sub-<label>_qc.json -> "
        "sub-<label>/sub-<label>_desc-qc.json'. "
        "Do not describe workflows, options or other code changes. "
        'Produce a JSON response with key "output_files", whose value is a string. '
        "If no output paths changed, report 'No changes'."
    )


def parse_summary_section(response_text: str, key: str) -> str | list[str]:
    """Parse an LLM response, returning the section string or a list of issues."""
    try:
        data = json5.loads(response_text)
    except ValueError as error:
        return [f"Not valid JSON ({error})."]
    if not isinstance(data, dict):
        return ["JSON response must be an object."]
    if key not in data:
        return [f"JSON object must contain the key {key!r}."]
    if not isinstance(data[key], str):
        return [f"Summary value for '{key}' must be a string."]
    return data[key]


def build_retry_prompt(
    user_prompt: str, response_text: str, issues: Sequence[str]
) -> str:
    """Add the previous ``response_text`` and its ``issues`` to ``user_prompt``."""
    feedback = "\n".join(f"- {issue}" for issue in issues)
    return (
        f"{user_prompt}\n\n"
        "Your previous attempt was not valid. It produced this:\n"
        f"{response_text or '(empty response)'}\n\n"
        "Fix these issues and provide the full corrected content:\n"
        f"{feedback}"
    )


def summarize_section(
    llm_config: llm.LLMConfig, user_prompt: str, key: str, max_retries: int
) -> str:
    """Summarize one aspect of the diff using the LLM, retrying on failure."""
    label = f"{DIFF_SUMMARY_LABELS.get(key, key)} summary"
    n_attempts = max_retries + 1
    retry_prompt = user_prompt
    for attempt in range(n_attempts):
        logger.info(
            f"Requesting the {label} from the LLM "
            f"(attempt {attempt + 1} of {n_attempts})."
        )
        response_text = llm.call_llm(llm_config, SYSTEM_PROMPT, retry_prompt)
        summary_section = parse_summary_section(response_text, key)
        if isinstance(summary_section, str):
            return summary_section
        logger.warning(
            f"The {label} has issues (attempt {attempt + 1} of {n_attempts}):\n"
            f"{format_issues(summary_section)}"
        )
        retry_prompt = build_retry_prompt(user_prompt, response_text, summary_section)
    raise RuntimeError(
        f"Failed to summarize the {key} diff after {max_retries + 1} attempts."
    )


def _format_diff_summary(
    summary: LazyDiffSummary, sections: Sequence[str] | None = None
) -> str | None:
    """Format selected sections of a diff summary for a prompt."""
    if sections is None:
        sections = DIFF_SUMMARY_KEYS
    if len(sections) == 0:
        return None
    section_labels = {
        "cli": "CLI",
        "output_files": "Output files",
    }
    parts = ["Here is the summary of the differences between the versions:"]
    for key in sections:
        parts.append(f"- {section_labels[key]}: {getattr(summary, key)}")
    parts.append(
        "Use this summary to determine whether the new content should differ from "
        "the reference file. If no relevant changes are present, the new content "
        "should be identical to the reference file."
    )
    return "\n".join(parts)


def substitutions_section(context: Context, role: str) -> str | None:
    """Format the substitutions relevant to a file role for a prompt."""
    if context.substitutions is None:
        return None
    section_names = list(SUBSTITUTIONS_SECTIONS_BY_ROLE.get(role, ()))
    if role == "INVOCATION_FILE":
        section_names.append(
            PIPELINE_TYPE_SUBSTITUTIONS_SECTIONS[context.pipeline_type]
        )
    if not section_names:
        return None
    sections = context.substitutions["sections"]
    missing = [name for name in section_names if name not in sections]
    if missing:
        raise ValueError(
            f"Substitutions reference is missing section(s): {', '.join(missing)}."
        )
    bullets = [bullet for name in section_names for bullet in sections[name]]
    return "Available Nipoppy substitutions:\n" + "\n".join(
        f"- {bullet}" for bullet in bullets
    )


def invocation_schema(descriptor_path: Path) -> str:
    """Return the invocation JSON Schema of a Boutiques descriptor, as JSON text.

    Runs ``bosh invocation -w`` on a copy of the descriptor, which writes the
    schema into the copy.
    """
    error_prefix = f"Cannot generate the invocation schema for {descriptor_path}"
    with tempfile.TemporaryDirectory() as tmp_dir:
        copy_path = Path(tmp_dir) / descriptor_path.name
        shutil.copyfile(descriptor_path, copy_path)
        try:
            process = subprocess.run(
                [executable("bosh"), "invocation", str(copy_path), "-w"],
                capture_output=True,
                text=True,
            )
        except FileNotFoundError as exception:
            raise RuntimeError(f"{error_prefix}: bosh is not installed.") from exception
        if process.returncode != 0:
            raise RuntimeError(
                f"{error_prefix}: bosh invocation exited with code "
                f"{process.returncode}:\n{process.stderr.strip()}"
            )
        try:
            schema = json.loads(copy_path.read_text())["invocation-schema"]
        except (ValueError, KeyError) as exception:
            raise RuntimeError(
                f"{error_prefix}: bosh invocation did not write an "
                f"'invocation-schema' field ({exception!r})."
            ) from exception
    return json.dumps(schema, indent=2)


def _get_invocation_schema(context: Context, descriptor_path: Path) -> str:
    """Return the invocation schema for ``descriptor_path``."""
    if descriptor_path not in context.invocation_schemas:
        context.invocation_schemas[descriptor_path] = invocation_schema(descriptor_path)
    return context.invocation_schemas[descriptor_path]


def _reference_defaults_section(context: Context) -> str | None:
    """List the step fields that the reference config leaves at their default.

    Returns None if it leaves none out.
    """
    steps = context.reference_config_data.get("STEPS", [])
    lines = []
    for i_step, defaults in enumerate(context.reference_step_defaults):
        if not defaults:
            continue
        name = steps[i_step].get("NAME", f"STEPS[{i_step}]")
        values = ", ".join(f"{k}: {json.dumps(v)}" for k, v in defaults.items())
        lines.append(f"- {name}: {values}")
    if not lines:
        return None
    return (
        "The reference file leaves out these step fields, so Nipoppy uses their "
        "default values. Treat them as defined by the reference file with these "
        "values:\n" + "\n".join(lines)
    )


def build_curation_prompt(context: Context, entry: FileEntry) -> str:
    """Build the LLM prompt to curate a single config file."""
    if entry.role == "CONFIG_FILE":
        preamble = (
            "Produce the complete content of the main pipeline configuration file."
        )
        reference_path = context.reference_config_dir / CONFIG_FILENAME
    else:
        preamble = (
            f"Produce the complete content of the {entry.role} for the "
            f"'{context.pipeline_name}' pipeline, version "
            f"{context.pipeline_version}, step {entry.step_name}."
        )
        reference_path = context.reference_files[
            file_key(entry.step_name, entry.role)
        ].path
    sections = [
        preamble,
        (
            "Here is the current content of the file whose content should be replaced:"
            f"\n{entry.path.read_text()}"
        ),
        "Preserve top-level comments in this file. Add new comments as needed.",
        ROLE_GUIDANCE[entry.role],
    ]
    if entry.role == "INVOCATION_FILE":
        if entry.descriptor_path is None:
            raise ValueError(
                f"Step {entry.step_name} has an invocation file but no descriptor."
            )
        sections.append(
            "Here is the JSON Schema that the invocation must satisfy:\n"
            f"{_get_invocation_schema(context, entry.descriptor_path)}"
        )
    sections.append(
        "Here is the reference file from a previous version "
        f"to follow:\n{reference_path.read_text()}"
    )
    if entry.role == "CONFIG_FILE":
        defaults_text = _reference_defaults_section(context)
        if defaults_text is not None:
            sections.append(defaults_text)
    sections_for_role = DIFF_SUMMARY_SECTIONS_BY_ROLE.get(entry.role)
    if sections_for_role:
        if context.diff_summary is None:
            raise ValueError(
                "Diff summary is required when a reference file is present."
            )
        formatted_diff_summary = _format_diff_summary(
            context.diff_summary, sections_for_role
        )
        if formatted_diff_summary is not None:
            sections.append(formatted_diff_summary)
    if entry.role != "CONFIG_FILE" and context.new_variables:
        variable_list = "\n".join(
            f"- {name}: {description}"
            for name, description in context.new_variables.items()
        )
        sections.append(
            f"Reserved variables defined in {CONFIG_FILENAME} "
            "(usable as [[VARIABLE]]):\n"
            f"{variable_list}"
        )
    substitutions_text = substitutions_section(context, entry.role)
    if substitutions_text is not None:
        sections.append(substitutions_text)
    return "\n\n".join(sections)
