"""Curate the config files of a new pipeline version with an LLM."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from pathlib import Path

from nipoppy_pipeline_tools.pipeline_updates.curate import llm
from nipoppy_pipeline_tools.pipeline_updates.curate.context import (
    CONFIG_FILENAME,
    COPIED_STEP_FILE_KEYS,
    DEFAULT_N_MAX_RETRIES,
    OTHER_FILE_ROLE,
    ROLE_LABELS,
    Context,
    FileEntry,
    FileOutcome,
    build_context,
    enumerate_step_files,
    file_key,
    read_config,
    read_substitutions_reference,
)
from nipoppy_pipeline_tools.pipeline_updates.curate.logs import (
    count,
    format_issues,
    log_group,
)
from nipoppy_pipeline_tools.pipeline_updates.curate.pr_description import (
    format_run_summary,
    write_pr_description,
)
from nipoppy_pipeline_tools.pipeline_updates.curate.prompts import (
    SYSTEM_PROMPT,
    LazyDiffSummary,
    build_curation_prompt,
    build_retry_prompt,
)
from nipoppy_pipeline_tools.pipeline_updates.curate.validate import (
    PIPELINE_TOOLS_COMMAND,
    files_with_errors,
    run_pipeline_tools,
    validate_config_file,
    validate_file,
    validate_output,
)

logger = logging.getLogger(__name__)


def _copy_reference_file(context: Context, entry: FileEntry) -> None:
    """Copy the reference version of ``entry`` to ``entry.path``."""
    reference_entry = context.reference_files[file_key(entry.step_name, entry.role)]
    entry.path.parent.mkdir(parents=True, exist_ok=True)
    entry.path.write_text(reference_entry.path.read_text())


def _write_response(path: Path, text: str) -> None:
    """Write the LLM's reply ``text`` to ``path``, ending with a newline."""
    path.write_text(text if text.endswith("\n") else text + "\n")


def _curate_file(
    llm_config: llm.LLMConfig,
    path: Path,
    build_prompt: Callable[[], str],
    validate: Callable[[], list[str]],
    max_retries: int,
) -> tuple[bool, int]:
    """Curate a single file using the LLM, retrying on validation failures.

    Returns whether the file passed validation and the number of LLM attempts.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    n_attempts = max_retries + 1
    user_prompt = build_prompt()
    retry_prompt = user_prompt
    for attempt in range(n_attempts):
        logger.info(
            f"Requesting {path.name} from the LLM "
            f"(attempt {attempt + 1} of {n_attempts})."
        )
        response_text = llm.call_llm(llm_config, SYSTEM_PROMPT, retry_prompt)
        _write_response(path, response_text)
        issues = validate()
        if not issues:
            logger.info(f"Curated {path.name} in {count(attempt + 1, 'attempt')}.")
            return True, attempt + 1
        logger.warning(
            f"{path.name} has issues (attempt {attempt + 1} of {n_attempts}):\n"
            f"{format_issues(issues)}"
        )
        retry_prompt = build_retry_prompt(user_prompt, response_text, issues)
    logger.error(f"Failed to curate {path.name} after {n_attempts} attempts.")
    return False, n_attempts


def _curate_config_file(
    llm_config: llm.LLMConfig, context: Context, max_retries: int
) -> None:
    """Curate the pipeline config.json using the LLM, retrying on failure.

    Raises RuntimeError if the config is still invalid after all retries.
    """
    config_path = context.new_config_dir / CONFIG_FILENAME
    title = f"{CONFIG_FILENAME} ({ROLE_LABELS['CONFIG_FILE']})"
    with log_group(title):
        logger.info(f"Curating {title}.")
        passed, n_attempts = _curate_file(
            llm_config,
            config_path,
            lambda: build_curation_prompt(
                context,
                FileEntry(role="CONFIG_FILE", path=config_path, step_name=""),
            ),
            lambda: validate_config_file(context),
            max_retries,
        )
    context.file_outcomes.append(
        FileOutcome(
            path=config_path,
            role="CONFIG_FILE",
            step_name="",
            action="curated",
            reference_path=context.reference_config_dir / CONFIG_FILENAME,
            n_attempts=n_attempts,
            passed=passed,
        )
    )
    if not passed:
        # the step files are matched to the reference using this config
        raise RuntimeError(
            f"Failed to curate {config_path}, so the step files were not curated."
        )


def _refresh_context_from_config(context: Context) -> None:
    """Refresh context metadata from the curated config.json."""
    config = read_config(context.new_config_dir)
    context.new_variables = config.VARIABLES
    context.new_files = enumerate_step_files(config, context.new_config_dir)


def _curate_config_files(
    llm_config: llm.LLMConfig, context: Context, max_retries: int
) -> None:
    """Curate the step config files using the LLM, retrying on validation failures."""
    for entry in context.new_files.values():
        outcome = FileOutcome(
            path=entry.path,
            role=entry.role,
            step_name=entry.step_name,
            action="curated",
            reference_path=context.reference_files[
                file_key(entry.step_name, entry.role)
            ].path,
        )
        context.file_outcomes.append(outcome)
        title = (
            f"{entry.path.name} ({ROLE_LABELS.get(entry.role, entry.role)}, "
            f"step {entry.step_name})"
        )
        if entry.role in COPIED_STEP_FILE_KEYS:
            _copy_reference_file(context, entry)
            outcome.action = "copied from reference"
            logger.info(f"Copied {title} from the reference.")
            continue
        with log_group(title):
            # if a file is missing from the starting config, copy the reference
            if not entry.path.exists():
                _copy_reference_file(context, entry)
                outcome.action = "created from reference, then curated"
                logger.info(
                    f"{entry.path.name} is not in the starting config, so curating "
                    "a copy of the reference version."
                )
            logger.info(f"Curating {title}.")
            outcome.passed, outcome.n_attempts = _curate_file(
                llm_config,
                entry.path,
                # called right away, so binding the loop variable is safe
                lambda: build_curation_prompt(context, entry),  # noqa: B023
                lambda: validate_file(entry),  # noqa: B023
                max_retries,
            )


def _remove_unused_files(
    starting_files: dict[str, FileEntry], files: dict[str, FileEntry]
) -> list[FileEntry]:
    """Delete the paths of ``starting_files`` that are not used in ``files``.

    Returns the entries of the deleted files.
    """
    used_paths = {entry.path for entry in files.values()}
    removed = []
    for entry in starting_files.values():
        if entry.path not in used_paths and entry.path.exists():
            entry.path.unlink()
            removed.append(entry)
            logger.info(f"Removed {entry.path.name}: not used by the curated config.")
    return removed


def _copy_other_reference_files(context: Context) -> list[Path]:
    """Copy the reference files that the reference config doesn't name.

    These are files such as a README or a BIDS filter that an invocation points
    to. Files already in the new directory are kept. Returns the copied paths.
    """
    named = {CONFIG_FILENAME}
    for entry in context.reference_files.values():
        named.add(entry.path.name)
        if entry.descriptor_path is not None:
            named.add(entry.descriptor_path.name)
    copied = []
    for path in sorted(context.reference_config_dir.iterdir()):
        target = context.new_config_dir / path.name
        if not path.is_file() or path.name in named or target.exists():
            continue
        shutil.copy2(path, target)
        copied.append(target)
        logger.info(f"Copied {path.name} from the reference.")
    return copied


def _check_and_fix_with_pipeline_tools(
    llm_config: llm.LLMConfig, context: Context, max_retries: int
) -> None:
    """Check the curated config with nipoppy-pipeline-tools and fix what it reports.

    Each round asks the LLM once for every curated step file that has errors,
    with the errors as feedback, then checks again. Stops when no curated file
    has errors or after ``max_retries`` rounds. The last result is stored in
    ``context.pipeline_tools``.
    """
    outcomes = {outcome.path: outcome for outcome in context.file_outcomes}
    with log_group(f"{PIPELINE_TOOLS_COMMAND} checks"):
        logger.info(f"Checking the curated config with {PIPELINE_TOOLS_COMMAND}.")
        result = run_pipeline_tools(context)
        for i_round in range(max_retries):
            files = files_with_errors(context, result)
            if not files:
                break
            for key, issues in files.items():
                entry = context.new_files[key]
                logger.warning(
                    f"{entry.path.name} has issues (check {i_round + 1}):\n"
                    f"{format_issues(issues)}"
                )
                prompt = build_retry_prompt(
                    build_curation_prompt(context, entry),
                    entry.path.read_text(),
                    issues,
                )
                _write_response(
                    entry.path, llm.call_llm(llm_config, SYSTEM_PROMPT, prompt)
                )
                if entry.path in outcomes:
                    outcomes[entry.path].n_attempts += 1
            result = run_pipeline_tools(context)
    still_failing = {
        context.new_files[key].path for key in files_with_errors(context, result)
    }
    for path, outcome in outcomes.items():
        if outcome.passed and path in still_failing:
            outcome.passed = False
    context.pipeline_tools = result


def curate_config(
    starting_dir: str | Path,
    output_dir: str | Path,
    reference_dir: str | Path,
    diff_path: str | Path,
    max_retries: int = DEFAULT_N_MAX_RETRIES,
    substitutions_reference_path: str | Path | None = None,
    pr_description_path: str | Path | None = None,
    github_repo: str | None = None,
    version_source: str | None = None,
    repo_root: str | Path = ".",
    config_dir: str | Path | None = None,
) -> None:
    """Write curated pipeline config files to ``output_dir`` using an LLM.

    The files in ``starting_dir`` are copied to ``output_dir`` and curated there,
    using the curated config in ``reference_dir`` as an example. The result is
    checked with the settings of the authoring repo at ``repo_root``, in
    ``config_dir`` (default: ``.nipoppy-pipeline-tools`` in ``repo_root``).
    Raises FileExistsError if ``output_dir`` already exists, and RuntimeError if
    the curated config still has issues.

    If ``pr_description_path`` is given, a Markdown PR description is written there
    once curation has started, even if it fails. ``github_repo`` ("owner/name") adds
    links to the pipeline's changes to the description, including its release
    notes if ``version_source`` is "releases".
    """
    llm_config = llm.llm_config_from_env()
    llm.reset_stats()

    starting_dir = Path(starting_dir)
    output_dir = Path(output_dir)
    if not (starting_dir / CONFIG_FILENAME).is_file():
        raise FileNotFoundError(f"{CONFIG_FILENAME} not found in {starting_dir}.")
    logger.info(f"Found starting directory: {starting_dir}")
    if diff_path is None or not Path(diff_path).is_file():
        raise FileNotFoundError(f"Diff file not found: {diff_path}.")
    if output_dir.exists():
        raise FileExistsError(f"Output directory already exists: {output_dir}.")

    shutil.copytree(starting_dir, output_dir)
    logger.info(f"Copied starting files to output directory: {output_dir}")
    try:
        context = build_context(output_dir, reference_dir, diff_path)
    except Exception:
        # Nothing was curated yet, so remove the copy to allow a re-run.
        shutil.rmtree(output_dir)
        raise
    context.substitutions = read_substitutions_reference(substitutions_reference_path)
    context.diff_summary = LazyDiffSummary(llm_config, context, max_retries)
    context.llm_model = llm_config.model
    context.max_retries = max_retries
    context.github_repo = github_repo
    context.version_source = version_source
    context.repo_root = Path(repo_root)
    context.config_dir = None if config_dir is None else Path(config_dir)
    try:
        _curate_config_file(llm_config, context, max_retries)
        starting_files = context.new_files
        _refresh_context_from_config(context)
        for entry in _remove_unused_files(starting_files, context.new_files):
            context.file_outcomes.append(
                FileOutcome(
                    path=entry.path,
                    role=entry.role,
                    step_name=entry.step_name,
                    action="removed",
                )
            )
        _curate_config_files(llm_config, context, max_retries)
        for path in _copy_other_reference_files(context):
            context.file_outcomes.append(
                FileOutcome(
                    path=path,
                    role=OTHER_FILE_ROLE,
                    step_name="",
                    action="copied from reference",
                    reference_path=context.reference_config_dir / path.name,
                )
            )
        _check_and_fix_with_pipeline_tools(llm_config, context, max_retries)
        logger.info("Validating the curated config.")
        issues = validate_output(context)
    except Exception as error:
        if pr_description_path is not None:
            write_pr_description(
                pr_description_path, context, [f"The run stopped early: {error}"]
            )
        raise
    if pr_description_path is not None:
        write_pr_description(pr_description_path, context, issues)
    logger.info(format_run_summary(context, issues))
    setup_error = context.pipeline_tools and context.pipeline_tools.setup_error
    if setup_error:
        raise RuntimeError(
            f"{PIPELINE_TOOLS_COMMAND} couldn't run, so the curated config wasn't "
            f"checked: {setup_error}\nThe curated files were left in {output_dir}."
        )
    if issues:
        raise RuntimeError(
            "Config still has issues after curation:\n"
            f"{format_issues(issues)}\n"
            f"The curated files were left in {output_dir}."
        )
