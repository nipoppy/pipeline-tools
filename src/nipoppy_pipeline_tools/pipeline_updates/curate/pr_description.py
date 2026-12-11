"""Markdown description of the draft pull request."""

from __future__ import annotations

import difflib
import logging
import os
import time
from collections.abc import Sequence
from pathlib import Path

from nipoppy_pipeline_tools.pipeline_updates.curate import llm
from nipoppy_pipeline_tools.pipeline_updates.curate.context import (
    CURATED_STEP_FILE_KEYS,
    ROLE_LABELS,
    Context,
)
from nipoppy_pipeline_tools.pipeline_updates.curate.logs import count
from nipoppy_pipeline_tools.pipeline_updates.curate.review import review_notes
from nipoppy_pipeline_tools.pipeline_updates.curate.validate import (
    PIPELINE_TOOLS_COMMAND,
    format_finding,
)

logger = logging.getLogger(__name__)

# GitHub limit
PR_DESCRIPTION_MAX_CHARS = 65536


def format_bullets(items: Sequence[str]) -> str:
    """Format ``items`` as a Markdown list, indenting their continuation lines."""
    return "\n".join("- " + item.replace("\n", "\n  ") for item in items)


def format_duration(seconds: float) -> str:
    """Format ``seconds`` as minutes and seconds, e.g. "3 min 05 s"."""
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes} min {seconds:02d} s"


def _file_diff(path: Path, reference_path: Path, context: Context) -> str:
    """Return the unified diff from ``reference_path`` to ``path``.

    Returns an empty string if the contents are the same.
    """
    return "\n".join(
        difflib.unified_diff(
            reference_path.read_text().splitlines(),
            path.read_text().splitlines(),
            fromfile=f"{context.reference_version}/{reference_path.name}",
            tofile=f"{context.pipeline_version}/{path.name}",
            lineterm="",
        )
    )


def _format_diff_block(name: str, diff: str, max_chars: int, is_open: bool) -> str:
    """Format ``diff`` as a collapsible Markdown block, expanded if ``is_open``.

    Diffs longer than ``max_chars`` characters are cut off.
    """
    if len(diff) > max_chars:
        diff = diff[:max_chars] + "\n... (diff cut off, too long)"
    details = "<details open>" if is_open else "<details>"
    return f"{details}<summary>{name}</summary>\n\n```diff\n{diff}\n```\n</details>"


def format_line_changes(diff: str | None) -> str:
    """Summarize ``diff`` as added and removed line counts, e.g. "+3 / -1".

    Returns "identical" for an empty diff and an empty string for None.
    """
    if diff is None:
        return ""
    if not diff:
        return "identical"
    lines = diff.splitlines()
    n_added = sum(1 for line in lines if line[:1] == "+" and line[:3] != "+++")
    n_removed = sum(1 for line in lines if line[:1] == "-" and line[:3] != "---")
    return f"+{n_added} / -{n_removed}"


def _format_upstream_changes(context: Context) -> str:
    """Format the LLM summaries of the changes between pipeline versions."""
    intro = (
        "Summarized by the LLM from the descriptor and source code diffs, not checked."
    )
    if context.github_repo is not None:
        url = f"https://github.com/{context.github_repo}"
        compare_url = (
            f"{url}/compare/{context.reference_version}...{context.pipeline_version}"
        )
        if context.version_source == "releases":
            release_url = f"{url}/releases/tag/{context.pipeline_version}"
            intro += (
                f" See the [release notes]({release_url})"
                f" and [all changes]({compare_url})."
            )
        else:
            # tagged versions may have no release page
            intro += f" See [all changes]({compare_url})."
    computed = context.diff_summary.computed_sections() if context.diff_summary else {}
    not_computed = "_not computed_"
    return "\n\n".join(
        [
            "### Upstream changes",
            intro,
            "#### Command line",
            computed.get("cli") or not_computed,
            "<details><summary>Output files</summary>",
            computed.get("output_files") or not_computed,
            "</details>",
        ]
    )


def _format_files_table(context: Context, diffs: dict[Path, str]) -> str:
    """Format a table of what the run did with each file.

    ``diffs`` maps file paths to their diff against the reference version. The
    step column is left out if there is only one step.
    """
    rows = []
    for outcome in context.file_outcomes:
        attempts = str(outcome.n_attempts) if outcome.n_attempts else ""
        if outcome.passed is False:
            attempts += " (failed)"
        rows.append(
            [
                outcome.path.name,
                outcome.step_name,
                ROLE_LABELS.get(outcome.role, outcome.role),
                outcome.action,
                format_line_changes(diffs.get(outcome.path)),
                attempts,
            ]
        )
    descriptor_paths = [
        entry.descriptor_path
        for entry in context.new_files.values()
        if entry.descriptor_path is not None
    ]
    if descriptor_paths:
        rows.append(
            [
                descriptor_paths[0].name,
                "",
                ROLE_LABELS["DESCRIPTOR_FILE"],
                "generated, not curated",
                format_line_changes(context.descriptor_diff),
                "",
            ]
        )

    header = ["File", "Step", "Role", "Action", "Changes", "LLM attempts"]
    if len({row[1] for row in rows if row[1]}) <= 1:
        # a single step does not need its own column
        header.pop(1)
        for row in rows:
            row.pop(1)
    lines = [
        "### Files",
        "| " + " | ".join(header) + " |",
        "|" + " --- |" * len(header),
    ]
    for name, *cells in rows:
        lines.append("| " + " | ".join([f"`{name}`", *cells]) + " |")
    return "\n".join(lines)


def _format_run_details() -> str:
    """Format the LLM usage of the run, with a link to the GitHub Actions run."""
    lines = [
        "### Run details",
        "",
        f"- Total time: {format_duration(time.monotonic() - llm.RUN_STATS.start_time)}",
        f"- LLM calls: {llm.RUN_STATS.n_llm_calls}",
        f"- Time spent on LLM requests: {format_duration(llm.RUN_STATS.llm_seconds)}",
        f"- Retried API requests: {llm.RUN_STATS.n_request_retries}",
    ]
    run_variables = ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")
    if all(os.getenv(name) for name in run_variables):
        server_url, repository, run_id = (os.environ[name] for name in run_variables)
        lines.append(
            f"- [Workflow run]({server_url}/{repository}/actions/runs/{run_id})"
        )
    return "\n".join(lines)


def _format_pipeline_tools(context: Context) -> str | None:
    """Format the warnings and command-line changes found by nipoppy-pipeline-tools.

    Returns None if it didn't run or found neither.
    """
    result = context.pipeline_tools
    if result is None or not (result.warnings or result.command_diff):
        return None
    parts = [f"### {PIPELINE_TOOLS_COMMAND}"]
    if result.warnings:
        parts.append(
            "Warnings:\n\n"
            + format_bullets([format_finding(f) for f in result.warnings])
        )
    if result.command_diff:
        diff_lines = []
        for step, diff in result.command_diff.items():
            diff_lines += [f"# {step}", diff]
        parts.append(
            f"Rendered command line compared with {context.reference_version}:\n\n"
            "```diff\n" + "\n".join(diff_lines) + "\n```"
        )
    return "\n\n".join(parts)


def _review_notes(context: Context) -> dict[Path, list[str]]:
    """Return the entries the LLM removed or retyped, per curated file."""
    notes = {}
    for outcome in context.file_outcomes:
        if (
            outcome.role in ("CONFIG_FILE", *CURATED_STEP_FILE_KEYS)
            and outcome.reference_path is not None
            and outcome.path not in notes
            and outcome.path.exists()
        ):
            notes[outcome.path] = review_notes(outcome.path, outcome.reference_path)
    return {path: file_notes for path, file_notes in notes.items() if file_notes}


def _format_review_notes(context: Context, notes: dict[Path, list[str]]) -> str:
    """Format ``notes`` as one line per file."""
    lines = [
        f"`{path.name}`: " + "; ".join(file_notes) for path, file_notes in notes.items()
    ]
    return (
        f"### Changes to check\n\nCompared with {context.reference_version}, these "
        "entries were removed or changed type. Their diffs are expanded below.\n\n"
        + format_bullets(lines)
    )


def build_pr_description(context: Context, issues: Sequence[str]) -> str:
    """Build a Markdown PR description of the run.

    ``issues`` are the problems left in the curated config. The description stays
    under PR_DESCRIPTION_MAX_CHARS characters by cutting off long diffs.
    """
    diffs = {}
    for outcome in context.file_outcomes:
        # removed files have no reference path
        if outcome.reference_path is not None and outcome.path.exists():
            diffs[outcome.path] = _file_diff(
                outcome.path, outcome.reference_path, context
            )

    sections = [
        f"## Add {context.pipeline_name} {context.pipeline_version}",
        (
            f"Config files for the {context.pipeline_type} pipeline "
            f"{context.pipeline_name} {context.pipeline_version}, curated by the LLM "
            f"`{context.llm_model}` using version {context.reference_version} as "
            f"the reference, with up to {context.max_retries} retries per file."
        ),
        _format_upstream_changes(context),
        _format_files_table(context, diffs),
    ]

    setup_error = context.pipeline_tools and context.pipeline_tools.setup_error
    if setup_error:
        sections.append(
            f"### Validation\n\n:warning: {PIPELINE_TOOLS_COMMAND} couldn't run, so "
            "the config wasn't checked:\n\n" + format_bullets([setup_error])
        )
    if issues:
        # paths relative to the output directory are shorter and runner-independent
        prefixes = {
            f"{context.new_config_dir.resolve()}/",
            f"{context.new_config_dir}/",
        }
        for prefix in prefixes:
            issues = [issue.replace(prefix, "") for issue in issues]
        heading = "" if setup_error else "### Validation\n\n"
        sections.append(
            f"{heading}:x: The curated config still has issues:\n\n"
            f"{format_bullets(issues)}"
        )
    elif not setup_error:
        sections.append("### Validation\n\n:white_check_mark: All checks passed.")
    pipeline_tools_section = _format_pipeline_tools(context)
    if pipeline_tools_section is not None:
        sections.append(pipeline_tools_section)
    notes = _review_notes(context)
    if notes:
        sections.append(_format_review_notes(context, notes))

    run_details = _format_run_details()
    changed = [(path, diff) for path, diff in diffs.items() if diff]
    if changed:
        heading = f"### Config file diffs against {context.reference_version}"
        # room left for the diff blocks, shared equally between them
        overhead = len("\n\n".join([*sections, heading, run_details]))
        overhead += 200 * len(changed)
        max_chars = max((PR_DESCRIPTION_MAX_CHARS - overhead) // len(changed), 0)
        blocks = [
            _format_diff_block(path.name, diff, max_chars, path in notes)
            for path, diff in changed
        ]
        sections.append("\n\n".join([heading, *blocks]))
    sections.append(run_details)

    return "\n\n".join(sections) + "\n"


def format_run_summary(context: Context, issues: Sequence[str]) -> str:
    """Summarize the run in one line, with the validation result."""
    n_curated = sum(1 for outcome in context.file_outcomes if outcome.n_attempts)
    n_copied = sum(
        1 for outcome in context.file_outcomes if outcome.action.startswith("copied")
    )
    n_removed = sum(
        1 for outcome in context.file_outcomes if outcome.action == "removed"
    )
    validation = (
        f"validation found {count(len(issues), 'issue')}"
        if issues
        else "validation passed"
    )
    return (
        f"Finished in {format_duration(time.monotonic() - llm.RUN_STATS.start_time)} "
        f"with {count(llm.RUN_STATS.n_llm_calls, 'LLM call')}: {n_curated} files "
        f"curated, {n_copied} copied, {n_removed} removed; {validation}."
    )


def write_pr_description(
    path: str | Path, context: Context, issues: Sequence[str]
) -> None:
    """Write the PR description of the run to ``path``."""
    Path(path).write_text(build_pr_description(context, issues))
    logger.info(f"Wrote the PR description to {path}.")
