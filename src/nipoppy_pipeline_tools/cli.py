"""Command-line interface: ``nipoppy-pipeline-tools``.

Exit codes: 0 if all checks passed, 1 if a check failed, 2 if the checks couldn't
run (invalid input or an internal error).
"""

from __future__ import annotations

import json
import logging
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import click
import httpx
from nipoppy.zenodo_api import ZenodoAPIError

from nipoppy_pipeline_tools import __version__
from nipoppy_pipeline_tools.bundle import (
    Bundle,
    discover_bundles,
    path_in_repo,
    relative_path,
)
from nipoppy_pipeline_tools.checking import PublicationOptions, run_checks
from nipoppy_pipeline_tools.config import CONFIG_DIRNAME, ChecksConfig, load_config
from nipoppy_pipeline_tools.config_changes import ConfigChanges, config_changes
from nipoppy_pipeline_tools.errors import (
    EXIT_BLOCKING,
    EXIT_OK,
    EXIT_USAGE,
    SetupError,
    internal_errors,
)
from nipoppy_pipeline_tools.findings import TIER_ORDER, Report, Tier
from nipoppy_pipeline_tools.git import GitError, changed_files
from nipoppy_pipeline_tools.markdown import merge_reports, render_markdown
from nipoppy_pipeline_tools.paths import is_under
from nipoppy_pipeline_tools.publish import (
    Outcome,
    Publisher,
    publish_changed,
    refuse_existing_record,
    zenodo_id_to_update,
)
from nipoppy_pipeline_tools.report_text import annotation_lines, text_summary
from nipoppy_pipeline_tools.schemas.zenodo_ids import ZENODO_IDS_FILENAME, ZenodoIds
from nipoppy_pipeline_tools.sync import (
    DEFAULT_MIRROR,
    Mirror,
    SyncError,
    pull_from_mirror,
)
from nipoppy_pipeline_tools.tiers.base import CheckContext
from nipoppy_pipeline_tools.zenodo import NIPOPPY_COMMUNITY_ID, request_inclusion

TIER_NAMES = ", ".join(t.value for t in TIER_ORDER)


def _parse_tiers(ctx: click.Context, param: click.Parameter, value: str) -> list[Tier]:
    names = [t.strip() for t in value.split(",") if t.strip()]
    if not names:
        raise click.BadParameter("Give at least one tier.")
    try:
        tiers = {Tier(name) for name in names}
    except ValueError as error:
        raise click.BadParameter(f"{error}. Tiers: {TIER_NAMES}.") from None
    return [t for t in TIER_ORDER if t in tiers]


def _changed_files(repo_root: Path, ref: str) -> list[str]:
    """Return ``changed_files``, raising SetupError if git can't tell."""
    try:
        return changed_files(repo_root, ref)
    except (GitError, ValueError) as error:
        raise SetupError(f"--changed-since {ref}: {error}") from None


def _config_changes(
    repo_root: Path, config_dir: Path, changed: list[str], ref: str
) -> ConfigChanges:
    """Return ``config_changes``, raising SetupError if git can't tell."""
    config_path = path_in_repo(config_dir, repo_root)
    if config_path is None:
        return ConfigChanges()
    try:
        return config_changes(repo_root, config_path, changed, ref)
    except GitError as error:
        raise SetupError(f"--changed-since {ref}: {error}") from None


def _repo_root_option(help: str):
    """Return the --repo-root option, with ``help`` for this command."""
    return click.option(
        "--repo-root",
        type=click.Path(exists=True, file_okay=False, path_type=Path),
        default=".",
        help=help,
    )


def _config_dir_option(help: str):
    """Return the --config-dir option, with ``help`` for this command."""
    return click.option(
        "--config-dir",
        type=click.Path(exists=True, file_okay=False, path_type=Path),
        show_default=f"<repo root>/{CONFIG_DIRNAME}",
        help=help,
    )


def _load_config(repo_root: Path, config_dir: Path | None) -> tuple[Path, ChecksConfig]:
    """Return the config directory and its settings. Raises SetupError if invalid."""
    config_dir = config_dir or repo_root / CONFIG_DIRNAME
    try:
        return config_dir, load_config(config_dir)
    except (ValueError, FileNotFoundError) as error:
        raise SetupError(str(error)) from None


def _load_repo(
    repo_root: Path, config_dir: Path | None
) -> tuple[Path, ChecksConfig, list[Bundle]]:
    """Return the config directory, its settings and every bundle of the repo.

    Raises SetupError if the settings are invalid.
    """
    config_dir, config = _load_config(repo_root, config_dir)
    try:
        bundles = discover_bundles(repo_root, config.setup.pipeline_globs)
    except (ValueError, FileNotFoundError) as error:
        raise SetupError(str(error)) from None
    return config_dir, config, bundles


def _refuse_zenodo_pipelines(pipelines: tuple[str, ...] | list[str]) -> None:
    if any(p.startswith("zenodo:") for p in pipelines):
        raise SetupError("zenodo:<id> pipelines aren't supported yet.")


def _require_parent(path: Path | None, option: str) -> None:
    if path is not None and not path.parent.is_dir():
        raise SetupError(f"{option}: directory {path.parent} doesn't exist.")


def _publication_options(function):
    """Add the options that configure the publication tier."""
    for option in reversed(
        [
            click.option(
                "--zenodo-ids",
                "zenodo_ids_path",
                type=click.Path(dir_okay=False, path_type=Path),
                show_default="<repo root>/zenodo_ids.json",
                help="File that maps pipeline directories to their Zenodo records, "
                "used to check that the pipeline is based on the latest Zenodo "
                "version.",
            ),
            click.option(
                "--default-branch",
                default="main",
                help="Branch the repo must be on to publish.",
            ),
            click.option(
                "--no-clean-tree-check",
                is_flag=True,
                help="Don't require the default branch and a pipeline without "
                "uncommitted changes, e.g. in CI on a fresh checkout.",
            ),
        ]
    ):
        function = option(function)
    return function


def _load_report(path: Path | None) -> Report | None:
    if path is None:
        return None
    try:
        return Report.read_json(path)
    except (OSError, ValueError, KeyError) as error:
        raise SetupError(f"--validated-report {path}: {error}") from None


@click.group(context_settings={"show_default": True})
@click.version_option(__version__)
def main() -> None:
    """Validate, publish and update Nipoppy pipeline configs.

    Each pipeline is a directory with the config files of one pipeline version
    (config.json, descriptors, invocations, tracker files), as uploaded to Zenodo.
    """


@main.command()
@click.argument("bundles", nargs=-1, metavar="[PIPELINES]...")
@click.option(
    "--tiers",
    default="static,simulation",
    callback=_parse_tiers,
    help=f"Comma-separated tiers to run, from: {TIER_NAMES}.",
)
@_repo_root_option(
    "Repo root. pipeline_globs in setup.yml is relative to it, and pipelines "
    "must be inside it."
)
@_config_dir_option(
    "Directory with policy.yml and setup.yml. Missing files mean default settings."
)
@click.option(
    "--reference",
    show_default="the reference in setup.yml, else the previous version of the "
    "same pipeline in the repo",
    help="Pipeline directory whose rendered command lines the simulation tier "
    "compares against. Only valid with a single pipeline.",
)
@click.option(
    "--work-dir",
    type=click.Path(file_okay=False, path_type=Path),
    show_default="a temporary directory, deleted afterwards",
    help="Directory for temporary studies and logs.",
)
@click.option(
    "--report",
    "report_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the JSON report to this path.",
)
@click.option(
    "--markdown",
    "markdown_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write a Markdown summary to this path.",
)
@click.option(
    "--changed-since",
    metavar="REF",
    help="Only check pipelines with files changed since git ref REF, e.g. a pull "
    "request's base branch. Uncommitted changes count. A changed entry under "
    "pipelines in setup.yml also selects the pipelines of that name; other "
    "changes to setup.yml, and to policy.yml, select every pipeline. If no "
    "pipeline changed, nothing is checked and the exit code is 0.",
)
@click.option(
    "--validated-report",
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    help="JSON report of an earlier check run on the same files. Only used by "
    "the publication tier, which requires that its required tiers passed there.",
)
@click.option(
    "--github-annotations",
    is_flag=True,
    help="Also print failures and warnings as GitHub Actions annotations.",
)
@_publication_options
def check(
    bundles: tuple[str, ...],
    tiers: list[Tier],
    repo_root: Path,
    config_dir: Path | None,
    reference: str | None,
    work_dir: Path | None,
    report_path: Path | None,
    markdown_path: Path | None,
    changed_since: str | None,
    validated_report: Path | None,
    github_annotations: bool,
    zenodo_ids_path: Path | None,
    default_branch: str,
    no_clean_tree_check: bool,
) -> None:
    """Run validation tiers on PIPELINES and print or write a report.

    PIPELINES are pipeline directories inside the repo root. If none are given,
    every pipeline matched by pipeline_globs in setup.yml is checked.

    \b
    Tiers:
      static         read the files: Nipoppy's validation, conventions, safety
      simulation     render every step's command line in a temporary study
      end-to-end     run the pipeline on test data (end-to-end runner VM only)
      publication    pre-upload checks; normally run by the publish command
      compatibility  check against another Nipoppy version; never fails

    \b
    Exit codes:
      0  all checks passed; the report may still list warnings
      1  at least one check failed
      2  the checks couldn't run: invalid input or an internal error
    """
    _require_parent(report_path, "--report")
    _require_parent(markdown_path, "--markdown")
    config_dir, config, all_bundles = _load_repo(repo_root, config_dir)
    _refuse_zenodo_pipelines(bundles)
    try:
        selected = [Bundle.from_dir(b) for b in bundles] if bundles else all_bundles
        bundle_paths = {b.path: relative_path(b.path, repo_root) for b in selected}
    except (ValueError, FileNotFoundError) as error:
        raise SetupError(str(error)) from None
    if not selected:
        raise SetupError(
            f"No pipelines found under {repo_root} for {config.setup.pipeline_globs}."
        )
    if reference and len(selected) != 1:
        raise SetupError("--reference needs exactly one pipeline.")
    if changed_since:
        changed = _changed_files(repo_root, changed_since)
        changes = _config_changes(repo_root, config_dir, changed, changed_since)
        if changes.every_pipeline:
            click.echo(
                f"{changes.every_pipeline} since {changed_since}; checking every "
                "selected pipeline."
            )
        else:
            selected = [
                b
                for b in selected
                if b.pipeline_name in changes.pipeline_names
                or any(is_under(f, bundle_paths[b.path]) for f in changed)
            ]
        if not selected:
            click.echo(f"No pipelines changed since {changed_since}; nothing to check.")
    publication = PublicationOptions(
        zenodo_ids_path=zenodo_ids_path,
        default_branch=default_branch,
        require_clean_tree=not no_clean_tree_check,
        validated_report=_load_report(validated_report),
    )

    with internal_errors(), ExitStack() as stack:
        if work_dir is None:
            work_dir = Path(stack.enter_context(TemporaryDirectory()))
        report = run_checks(
            config,
            config_dir,
            tiers,
            repo_root,
            all_bundles,
            selected,
            work_dir,
            reference=reference,
            publication=publication,
        )

    if report_path:
        report.write_json(report_path)
    if markdown_path:
        markdown_path.write_text(report.to_markdown())
    if report.pipelines:
        click.echo(text_summary(report))
    if github_annotations:
        for line in annotation_lines(report):
            click.echo(line)
    raise SystemExit(EXIT_BLOCKING if report.blocking else EXIT_OK)


@main.command()
@click.argument(
    "bundle",
    metavar="[PIPELINE]",
    required=False,
    type=click.Path(file_okay=False, path_type=Path),
)
@click.option(
    "--changed-since",
    metavar="REF",
    help="Instead of PIPELINE, publish every pipeline with files changed since git "
    "ref REF that has an entry in zenodo_ids.json, as a new version of that "
    "record. Changed pipelines without an entry are listed and skipped.",
)
@click.option(
    "--summary",
    "summary_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="With --changed-since, write a Markdown summary of what was published to "
    "this path.",
)
@click.option(
    "--zenodo-token-file",
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    required=True,
    help="File containing your Zenodo personal access token (scopes "
    "deposit:write and deposit:actions).",
)
@click.option(
    "--zenodo-id",
    show_default="the pipeline's concept in zenodo_ids.json, else a new record",
    help="Zenodo record (or concept) id to publish a new version of. It must match "
    "the pipeline's entry in zenodo_ids.json, if there is one.",
)
@click.option(
    "--community",
    is_flag=True,
    help="Also request inclusion in the Nipoppy Zenodo community.",
)
@_repo_root_option("Repo root. PIPELINE must be inside it.")
@_config_dir_option("Directory with policy.yml and setup.yml.")
@click.option(
    "--work-dir",
    type=click.Path(file_okay=False, path_type=Path),
    show_default="a temporary directory, deleted afterwards",
    help="Directory for temporary studies and logs.",
)
@click.option(
    "--report",
    "report_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the JSON report (validation and publication tiers) to this path.",
)
@click.option(
    "--end-to-end-report",
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    help="JSON report of a check --tiers end-to-end run on PIPELINE. Needed when "
    "required_tiers in policy.yml includes end-to-end. It must have been made on "
    "the same files.",
)
@click.option(
    "--mirror",
    default=DEFAULT_MIRROR,
    help="Local checkout of the pipeline-store-mirror repo, or the base URL of "
    "its raw files. Used to find existing records of the pipeline version.",
)
@click.option(
    "--new-record",
    is_flag=True,
    help="Create a new record even if Zenodo already has one of this pipeline "
    "version, e.g. one owned by someone else.",
)
@click.option(
    "--update-zenodo-ids",
    is_flag=True,
    help="After uploading a new version, set the pipeline's record_id in "
    "zenodo_ids.json to it.",
)
@click.option("--yes", is_flag=True, help="Don't ask for confirmation before upload.")
@_publication_options
def publish(
    bundle: Path | None,
    changed_since: str | None,
    summary_path: Path | None,
    zenodo_token_file: Path,
    zenodo_id: str | None,
    community: bool,
    repo_root: Path,
    config_dir: Path | None,
    work_dir: Path | None,
    report_path: Path | None,
    end_to_end_report: Path | None,
    mirror: str,
    new_record: bool,
    update_zenodo_ids: bool,
    yes: bool,
    zenodo_ids_path: Path | None,
    default_branch: str,
    no_clean_tree_check: bool,
) -> None:
    """Check PIPELINE, then upload it to Zenodo with your token.

    Runs the static and simulation tiers, then the publication tier: the files
    are unchanged since validation, the tiers required by policy.yml passed, the
    pipeline's Zenodo record in zenodo_ids.json is the latest version, and the
    repo is on the default branch with no uncommitted changes in PIPELINE. Nothing is
    uploaded if any check fails. The upload uses nipoppy pipeline upload, is
    permanent and publishes immediately. Nipoppy skips the upload if the files
    are the same as the record's latest version.

    With --changed-since, each changed pipeline is checked and uploaded in turn;
    one failing, or declining its upload, doesn't stop the others.

    With --update-zenodo-ids, each new version's record id is written to
    zenodo_ids.json; commit the change so that the next publish accepts it.

    \b
    Exit codes:
      0  uploaded, or nothing to upload
      1  a check failed; nothing was uploaded for that pipeline
      2  invalid input, or an upload failed
    """
    _require_parent(report_path, "--report")
    _require_parent(summary_path, "--summary")
    if (bundle is None) == (changed_since is None):
        raise SetupError("Give either PIPELINE or --changed-since.")
    if changed_since is not None:
        for name, value in (
            ("--zenodo-id", zenodo_id),
            ("--end-to-end-report", end_to_end_report),
            ("--report", report_path),
            ("--new-record", new_record),
        ):
            if value:
                raise SetupError(f"{name} needs a single PIPELINE.")
    elif summary_path is not None:
        raise SetupError("--summary needs --changed-since.")
    ids_path = zenodo_ids_path or repo_root / ZENODO_IDS_FILENAME
    e2e_report = _load_report(end_to_end_report)
    config_dir, config, all_bundles = _load_repo(repo_root, config_dir)
    publisher = Publisher(
        config=config,
        config_dir=config_dir,
        repo_root=repo_root,
        all_bundles=all_bundles,
        work_dir=work_dir,
        token_file=zenodo_token_file,
        community=community,
        yes=yes,
        publication=PublicationOptions(
            zenodo_ids_path=zenodo_ids_path,
            default_branch=default_branch,
            require_clean_tree=not no_clean_tree_check,
        ),
        update_ids_path=ids_path if update_zenodo_ids else None,
    )
    if changed_since is not None:
        changed = _changed_files(repo_root, changed_since)
        publish_changed(publisher, changed_since, changed, ids_path, summary_path)
        return

    try:
        selected = Bundle.from_dir(bundle)
        path = relative_path(selected.path, repo_root)
        zenodo_id = zenodo_id_to_update(zenodo_id, ids_path, path)
    except (ValueError, FileNotFoundError) as error:
        raise SetupError(str(error)) from None
    if zenodo_id is None and not new_record:
        refuse_existing_record(selected, Mirror(mirror))
    outcome = publisher.publish(selected, zenodo_id, e2e_report, report_path)
    if outcome == Outcome.DECLINED:
        raise click.Abort()
    if outcome == Outcome.CHECKS_FAILED:
        raise SystemExit(EXIT_BLOCKING)
    if outcome == Outcome.UPLOAD_FAILED:
        raise SetupError("Upload failed; see Nipoppy's output above.")
    if outcome == Outcome.INCLUSION_FAILED:
        raise SystemExit(EXIT_USAGE)


@main.command("pull")
@_repo_root_option("Repo root. pipeline_globs in setup.yml are relative to it.")
@click.option(
    "--mirror",
    default=DEFAULT_MIRROR,
    help="Local checkout of the pipeline-store-mirror repo, or the base URL of "
    "its raw files.",
)
@click.option(
    "--zenodo-ids",
    "zenodo_ids_path",
    type=click.Path(dir_okay=False, path_type=Path),
    show_default="<repo root>/zenodo_ids.json",
    help="File that maps pipeline directories to their Zenodo records. Created "
    "if missing.",
)
@click.option(
    "--dry-run", is_flag=True, help="Report what would change; write nothing."
)
@click.option(
    "--summary",
    "summary_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write a Markdown summary (for a PR body) to this path.",
)
def pull_command(
    repo_root: Path,
    mirror: str,
    zenodo_ids_path: Path | None,
    dry_run: bool,
    summary_path: Path | None,
) -> None:
    """Update the repo's pipelines from Zenodo through the mirror.

    The mirror is the pipeline-store-mirror repo, a copy of every Nipoppy record
    on Zenodo; Zenodo itself is not called.

    \b
    For each pipeline listed in the --zenodo-ids file:
      - a newer Zenodo version of the same pipeline version replaces its files;
      - unpublished local changes, and records removed from Zenodo, are only
        reported.
    A pipeline not yet in the file is added when its files match exactly one
    Zenodo record of the same pipeline version.

    Prints a Markdown summary.

    \b
    Exit codes:
      0  done, including when nothing changed
      2  the mirror or zenodo_ids.json couldn't be read
    """
    _require_parent(summary_path, "--summary")
    source = Mirror(mirror)
    _, config = _load_config(repo_root, None)
    try:
        result = pull_from_mirror(
            repo_root,
            source,
            zenodo_ids_path or repo_root / ZENODO_IDS_FILENAME,
            config.setup.pipeline_globs,
            dry_run=dry_run,
        )
    except (SyncError, ValueError) as error:
        raise SetupError(str(error)) from None
    summary = result.to_markdown(dry_run, source)
    click.echo(summary)
    if summary_path:
        summary_path.write_text(summary)


@main.command("request-inclusion")
@click.argument("target", metavar="PIPELINE|RECORD_ID")
@click.option(
    "--zenodo-token-file",
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    required=True,
    help="File containing your Zenodo personal access token.",
)
@click.option(
    "--community",
    "community_ids",
    multiple=True,
    show_default="the communities in setup.yml",
    help="Id of a Zenodo community to ask: its UUID, the id in "
    "https://zenodo.org/api/communities/<name>. Repeat for several.",
)
@_repo_root_option("Repo root, for setup.yml and zenodo_ids.json.")
@_config_dir_option("Directory with setup.yml.")
@click.option(
    "--zenodo-ids",
    "zenodo_ids_path",
    type=click.Path(dir_okay=False, path_type=Path),
    show_default="<repo root>/zenodo_ids.json",
    help="File that maps pipeline directories to their Zenodo records.",
)
def request_inclusion_command(
    target: str,
    zenodo_token_file: Path,
    community_ids: tuple[str, ...],
    repo_root: Path,
    config_dir: Path | None,
    zenodo_ids_path: Path | None,
) -> None:
    """Ask Zenodo communities to include a published record.

    PIPELINE is a pipeline directory with an entry in zenodo_ids.json; its
    record and communities in setup.yml are used, and the Nipoppy community if
    the pipeline has nipoppy_community. RECORD_ID is any Zenodo
    record id, asked with the repo-wide communities in setup.yml. --community
    replaces the communities from setup.yml. A community that already includes
    the record, or already has a request for it, is skipped.

    \b
    Exit codes:
      0  requested
      2  invalid input, or a request failed
    """
    _, config = _load_config(repo_root, config_dir)
    if target.isdigit():
        record_id = target
        communities = config.setup.communities
    else:
        try:
            bundle = Bundle.from_dir(target)
            path = relative_path(bundle.path, repo_root)
            found = ZenodoIds.read(
                zenodo_ids_path or repo_root / ZENODO_IDS_FILENAME
            ).by_path(path)
        except (ValueError, FileNotFoundError) as error:
            raise SetupError(str(error)) from None
        if found is None:
            raise SetupError(f"{path} has no entry in zenodo_ids.json.")
        record_id = found[1].record_id
        communities = config.setup.communities_for(
            bundle.pipeline_name, bundle.pipeline_version
        )
        if config.setup.nipoppy_community_for(
            bundle.pipeline_name, bundle.pipeline_version
        ):
            communities = [*communities, NIPOPPY_COMMUNITY_ID]
    communities = list(community_ids) or communities
    if not communities:
        raise SetupError("Give --community, or list communities in setup.yml.")
    try:
        request_inclusion(record_id, communities, zenodo_token_file)
    except ValueError as error:
        raise SetupError(str(error)) from None
    except (ZenodoAPIError, httpx.HTTPError) as error:
        raise SetupError(f"Community inclusion request failed: {error}") from None
    click.echo(f"Requested inclusion of Zenodo record {record_id}.")


@main.command("e2e-inputs")
@click.argument("pipeline", metavar="PIPELINE")
@_repo_root_option("Repo root. Pipelines must be inside it.")
@_config_dir_option("Directory with setup.yml.")
@click.option(
    "--output",
    "output_path",
    type=click.Path(dir_okay=False, path_type=Path),
    show_default="standard output",
    help="Write the JSON to this path.",
)
def e2e_inputs_command(
    pipeline: str,
    repo_root: Path,
    config_dir: Path | None,
    output_path: Path | None,
) -> None:
    """Write, as JSON, what the end-to-end tier needs for PIPELINE.

    That is the image digest, the cache-fetch arguments of the image and the
    dataset, and the Slurm resources. Image tags are resolved to digests here, so
    this needs network access. Give the file to the end-to-end run in
    $PIPELINE_TOOLS_E2E_INPUTS to make it use the same digest. If the tier would
    skip the pipeline, the file gives the reason under "skipped" instead.

    \b
    Exit codes:
      0  written
      2  invalid input
    """
    # Imported here: importing a tier registers its checks.
    from nipoppy_pipeline_tools.tiers.end_to_end import inputs as e2e_inputs

    _require_parent(output_path, "--output")
    _, config, all_bundles = _load_repo(repo_root, config_dir)
    _refuse_zenodo_pipelines([pipeline])
    try:
        bundle = Bundle.from_dir(pipeline)
        relative_path(bundle.path, repo_root)
    except (ValueError, FileNotFoundError) as error:
        raise SetupError(str(error)) from None
    ctx = CheckContext(repo_root=repo_root, config=config, bundles=all_bundles)
    text = json.dumps(e2e_inputs.inputs_file(bundle, ctx), indent=2) + "\n"
    if output_path:
        output_path.write_text(text)
    else:
        click.echo(text, nl=False)


def _setup_logging(level: str) -> None:
    """Log to stderr, as GitHub Actions annotations when run there."""
    from nipoppy_pipeline_tools.pipeline_updates.curate.logs import (
        LOG_DATE_FORMAT,
        LOG_FORMAT,
        GitHubActionsFormatter,
    )

    logging.basicConfig(
        level=level, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT, stream=sys.stderr
    )
    # Nipoppy's logger logs DEBUG messages regardless of the root level.
    logging.getLogger("nipoppy").setLevel(level)
    if os.getenv("GITHUB_ACTIONS") == "true":
        for handler in logging.getLogger().handlers:
            handler.setFormatter(
                GitHubActionsFormatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
            )


def _log_level_option(function):
    return click.option(
        "--log-level",
        type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]),
        default="INFO",
        help="Lowest level of the log messages printed.",
    )(function)


@main.command("detect-versions")
@_repo_root_option("Repo root. pipeline_globs in setup.yml are relative to it.")
@_config_dir_option("Directory with setup.yml and update_history.json.")
@click.option(
    "--pr-branch-prefix",
    help="Prefix of the branches that pull requests for new versions are opened "
    "from, e.g. bot/draft-. Versions with an open pull request from "
    "<prefix><name>-<version> are left out.",
)
@click.option(
    "--github-output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Append the matrix as matrix=<JSON> to this file, e.g. $GITHUB_OUTPUT, "
    "instead of printing it.",
)
@_log_level_option
def detect_versions_command(
    repo_root: Path,
    config_dir: Path | None,
    pr_branch_prefix: str | None,
    github_output: Path | None,
    log_level: str,
) -> None:
    """Find new versions of the pipelines with updates settings in setup.yml.

    A new version is a GitHub release or tag (no pre-releases) newer than the
    pipeline's latest version in update_history.json. Prints a JSON list with
    one entry per new version, for a GitHub Actions job matrix. With
    --github-output, also writes descriptor-matrix, with one entry per
    descriptor to generate for each version. Needs the gh command, logged in.

    \b
    Exit codes:
      0  done, including when there is no new version
      2  invalid settings, or gh failed
    """
    from nipoppy_pipeline_tools.pipeline_updates.detect import (
        GitHubError,
        descriptor_matrix,
        detect_new_versions,
    )
    from nipoppy_pipeline_tools.schemas.update_history import (
        UPDATE_HISTORY_FILENAME,
        UpdateHistory,
    )

    _setup_logging(log_level)
    config_dir, config, bundles = _load_repo(repo_root, config_dir)
    try:
        history = UpdateHistory.read(config_dir / UPDATE_HISTORY_FILENAME)
        entries = detect_new_versions(
            repo_root, config, history, bundles, pr_branch_prefix
        )
    except (ValueError, GitHubError) as error:
        raise SetupError(str(error)) from None
    matrix = json.dumps(entries)
    if github_output:
        with github_output.open("a") as file:
            file.write(f"matrix={matrix}\n")
            file.write(f"descriptor-matrix={json.dumps(descriptor_matrix(entries))}\n")
    else:
        click.echo(matrix)


def _parse_descriptors(values: tuple[str, ...]) -> dict[str | None, Path]:
    """Map the file names given in ``--descriptor`` values to their paths.

    A value without a file name maps from None. Raises UsageError for a missing
    file, a file name given twice, or several values without a file name.
    """
    paths: dict[str | None, Path] = {}
    for value in values:
        file_name, _, path = value.rpartition("=")
        key = file_name or None
        if key in paths:
            raise click.UsageError(
                "--descriptor needs FILE=PATH for each of several descriptors, "
                "with different file names."
            )
        if not Path(path).is_file():
            raise click.UsageError(f"--descriptor: {path} is not a file.")
        paths[key] = Path(path)
    if None in paths and len(paths) > 1:
        raise click.UsageError("--descriptor needs FILE=PATH with several descriptors.")
    return paths


@main.command("draft-config")
@click.argument("name")
@click.argument("version")
@click.option(
    "--descriptor",
    "descriptors",
    multiple=True,
    required=True,
    metavar="[FILE=]PATH",
    help="Boutiques descriptor of VERSION, in schema 0.5 or 0.5+styx. FILE is "
    "its file name in the pipeline directory, as in the reference config; it "
    "can be left out if the reference has one descriptor. Repeat for each "
    "descriptor.",
)
@click.option(
    "--pipeline-repo",
    type=click.Path(file_okay=False, exists=True, path_type=Path),
    required=True,
    help="Git checkout of the pipeline's source code, with the tags of VERSION "
    "and of the reference version.",
)
@_repo_root_option("Repo root. pipeline_globs in setup.yml are relative to it.")
@_config_dir_option("Directory with policy.yml, setup.yml and update_history.json.")
@click.option(
    "--pr-description",
    "pr_description_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write a Markdown pull request description to this path. It is written "
    "once curation has started, even if it fails.",
)
@click.option(
    "--max-retries",
    type=click.IntRange(min=0),
    default=3,
    help="Times the LLM is asked again for a file that fails validation.",
)
@click.option(
    "--substitutions-reference",
    "substitutions_reference_path",
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    show_default="the reference that comes with pipeline-tools",
    help="JSON file that describes Nipoppy's [[...]] substitutions.",
)
@_log_level_option
def draft_config_command(
    name: str,
    version: str,
    descriptors: tuple[str, ...],
    pipeline_repo: Path,
    repo_root: Path,
    config_dir: Path | None,
    pr_description_path: Path | None,
    max_retries: int,
    substitutions_reference_path: Path | None,
    log_level: str,
) -> None:
    """Draft the config files of pipeline NAME at VERSION with an LLM.

    Starts from config files that Nipoppy generates from each descriptor, with
    the steps of the reference version (the latest one in update_history.json).
    The LLM then curates them, following the files of the reference version and
    the changes to the pipeline's source code.
    The files are written next to the reference version, and VERSION is added
    to update_history.json once curation has started.

    The LLM is set with the LLM_API_KEY, LLM_MODEL and LLM_BASE_URL environment
    variables, for an OpenAI-compatible chat completions API.

    \b
    Exit codes:
      0  the curated files passed every check
      1  curation failed, or the curated files still have issues
      2  invalid input
    """
    from nipoppy_pipeline_tools.nipoppy_cli import NipoppyCLIError
    from nipoppy_pipeline_tools.pipeline_updates.draft import draft_config

    _setup_logging(log_level)
    _require_parent(pr_description_path, "--pr-description")
    descriptor_paths = _parse_descriptors(descriptors)
    try:
        draft_config(
            repo_root,
            name,
            version,
            descriptor_paths,
            pipeline_repo,
            config_dir=config_dir,
            pr_description_path=pr_description_path,
            max_retries=max_retries,
            substitutions_reference_path=substitutions_reference_path,
        )
    except click.ClickException:
        raise
    except (FileNotFoundError, FileExistsError, NipoppyCLIError, GitError) as error:
        raise SetupError(str(error)) from None
    except Exception as error:
        logging.getLogger(__name__).error(f"Drafting {name} {version} failed: {error}")
        raise SystemExit(EXIT_BLOCKING) from None


@main.command("render-report")
@click.argument(
    "reports",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.option(
    "--title",
    default="Pipeline checks",
    help="Heading of the summary, followed by the verdict.",
)
@click.option(
    "--missing",
    multiple=True,
    metavar="PIPELINE",
    help="Pipeline that should have a report but has none, e.g. because its job "
    "timed out. Counts as failed. Can be repeated.",
)
@click.option("--link", metavar="URL", help="URL shown under the heading.")
@click.option(
    "--hide-tiers",
    is_flag=True,
    help="Leave the requested tiers out of the heading, e.g. when the title "
    "already names the tier.",
)
@click.option(
    "--output",
    "output_path",
    type=click.Path(dir_okay=False, path_type=Path),
    show_default="standard output",
    help="Write the Markdown to this path.",
)
def render_report_command(
    reports: tuple[Path, ...],
    title: str,
    missing: tuple[str, ...],
    link: str | None,
    hide_tiers: bool,
    output_path: Path | None,
) -> None:
    """Write a Markdown summary of one or more JSON reports, as one report.

    For PR comments and job summaries, e.g. of an end-to-end run with one
    report per pipeline.

    \b
    Exit codes:
      0  written, whatever the reports' results
      2  no report or --missing given, or a report couldn't be read
    """
    _require_parent(output_path, "--output")
    if not reports and not missing:
        raise SetupError("Give at least one report or --missing pipeline.")
    loaded = []
    for path in reports:
        try:
            loaded.append(Report.read_json(path))
        except (OSError, ValueError, KeyError) as error:
            raise SetupError(f"{path}: {error}") from None
    if loaded:
        report = merge_reports(loaded)
    else:
        report = Report(
            tool_version=__version__, nipoppy_version="unknown", tiers_requested=[]
        )
    text = render_markdown(
        report,
        title=title,
        missing=list(missing),
        link=link,
        show_tiers=not hide_tiers,
    )
    if output_path:
        output_path.write_text(text)
    else:
        click.echo(text, nl=False)
