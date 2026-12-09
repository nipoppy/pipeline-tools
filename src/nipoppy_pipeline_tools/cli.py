"""Command-line interface: ``nipoppy-pipeline-tools``.

Exit codes: 0 if all checks passed, 1 if a check failed, 2 if the checks couldn't
run (invalid input or an internal error).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass
from enum import Enum
from importlib.metadata import version as package_version
from pathlib import Path
from tempfile import TemporaryDirectory

import click
import httpx
from nipoppy.zenodo_api import ZenodoAPIError

from nipoppy_pipeline_tools import __version__
from nipoppy_pipeline_tools.bundle import (
    CONFIG_FILENAME,
    Bundle,
    bundle_files,
    discover_bundles,
    relative_path,
    resolve_reference,
)
from nipoppy_pipeline_tools.config import (
    CONFIG_DIRNAME,
    POLICY_FILENAME,
    SETUP_FILENAME,
    ChecksConfig,
    load_config,
)
from nipoppy_pipeline_tools.findings import (
    TIER_ORDER,
    PipelineReport,
    Report,
    Severity,
    Tier,
)
from nipoppy_pipeline_tools.markdown import merge_reports, render_markdown
from nipoppy_pipeline_tools.nipoppy_cli import upload_pipeline
from nipoppy_pipeline_tools.schemas.zenodo_ids import ZENODO_IDS_FILENAME, ZenodoIds
from nipoppy_pipeline_tools.sync import (
    DEFAULT_MIRROR,
    Mirror,
    SyncError,
    published_records,
    pull_from_mirror,
)
from nipoppy_pipeline_tools.tiers.base import CheckContext
from nipoppy_pipeline_tools.tiers.runner import run_tier
from nipoppy_pipeline_tools.zenodo import request_inclusion

EXIT_OK, EXIT_BLOCKING, EXIT_USAGE = 0, 1, 2
TIER_NAMES = ", ".join(t.value for t in TIER_ORDER)


class SetupError(click.ClickException):
    """A problem with the inputs that stops the run before any check."""

    exit_code = EXIT_USAGE


def _parse_tiers(ctx: click.Context, param: click.Parameter, value: str) -> list[Tier]:
    names = [t.strip() for t in value.split(",") if t.strip()]
    if not names:
        raise click.BadParameter("Give at least one tier.")
    try:
        tiers = {Tier(name) for name in names}
    except ValueError as error:
        raise click.BadParameter(f"{error}. Tiers: {TIER_NAMES}.") from None
    return [t for t in TIER_ORDER if t in tiers]


def _sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _git(repo_root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip()


def _changed_files(repo_root: Path, ref: str) -> list[str]:
    """Return files changed since the merge base with ``ref``, relative to the root."""
    if ref.startswith("-"):
        raise SetupError(f"--changed-since: invalid ref {ref!r}.")
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "--name-only", "-z", "--relative"]
            + ["--merge-base", ref, "--"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        detail = getattr(error, "stderr", "") or error
        raise SetupError(f"--changed-since {ref}: {str(detail).strip()}") from None
    return [name for name in result.stdout.split("\0") if name]


def _is_under(file: str, directory: str) -> bool:
    return file.startswith(directory.rstrip("/") + "/")


def _path_in_repo(path: Path, repo_root: Path) -> str | None:
    """Return ``path`` relative to ``repo_root`` in POSIX form, or None if outside."""
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return None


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
@click.option(
    "--repo-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=".",
    help="Repo root. pipeline_globs in setup.yml is relative to it, and pipelines "
    "must be inside it.",
)
@click.option(
    "--config-dir",
    type=click.Path(file_okay=False, path_type=Path),
    show_default=f"<repo root>/{CONFIG_DIRNAME}",
    help="Directory with policy.yml and setup.yml. Missing files mean default "
    "settings.",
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
    "request's base branch. Uncommitted changes count. If a file in the config "
    "directory changed, every pipeline is checked. If no pipeline changed, "
    "nothing is checked and the exit code is 0.",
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
    if config_dir is not None and not config_dir.is_dir():
        raise SetupError(f"Config directory not found: {config_dir}")
    config_dir = config_dir or repo_root / CONFIG_DIRNAME
    try:
        config = load_config(config_dir)
        all_bundles = discover_bundles(repo_root, config.setup.pipeline_globs)
        if any(b.startswith("zenodo:") for b in bundles):
            raise SetupError("zenodo:<id> pipelines aren't supported yet.")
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
        config_path = _path_in_repo(config_dir, repo_root)
        if config_path is not None and any(_is_under(f, config_path) for f in changed):
            # policy.yml and setup.yml apply to every pipeline.
            click.echo(
                f"{config_path} changed since {changed_since}; checking every "
                "selected pipeline."
            )
        else:
            selected = [
                b
                for b in selected
                if any(_is_under(f, bundle_paths[b.path]) for f in changed)
            ]
        if not selected:
            click.echo(f"No pipelines changed since {changed_since}; nothing to check.")
    publication = _publication_context(
        _load_report(validated_report),
        zenodo_ids_path,
        default_branch,
        no_clean_tree_check,
    )

    try:
        with ExitStack() as stack:
            if work_dir is None:
                work_dir = Path(stack.enter_context(TemporaryDirectory()))
            report = _run(
                config,
                config_dir,
                tiers,
                repo_root,
                all_bundles,
                selected,
                bundle_paths,
                reference,
                work_dir,
                publication,
            )
    except click.ClickException:
        raise
    except Exception as error:
        raise SetupError(f"Internal error: {error!r}") from error

    if report_path:
        report.write_json(report_path)
    if markdown_path:
        markdown_path.write_text(report.to_markdown())
    if report.pipelines:
        click.echo(_text_summary(report))
    if github_annotations:
        for line in _annotation_lines(report):
            click.echo(line)
    raise SystemExit(EXIT_BLOCKING if report.blocking else EXIT_OK)


def _work_dir_name(bundle: Bundle, path: str) -> str:
    """Return the name of ``bundle``'s work directory: its repo path, flattened.

    Paths are unique within a repo, so the names are too.
    """
    name = path.replace("/", "_")
    if name in ("", "."):
        return f"{bundle.pipeline_name}-{bundle.pipeline_version}"
    return name


def _run(
    config: ChecksConfig,
    config_dir: Path,
    tiers: list[Tier],
    repo_root: Path,
    all_bundles: list[Bundle],
    selected: list[Bundle],
    bundle_paths: dict[Path, str],
    reference: str | None,
    work_dir: Path,
    publication: dict | None = None,
) -> Report:
    """Run ``tiers`` on the ``selected`` bundles and return the report.

    ``publication`` holds the publication tier's ``CheckContext`` fields.
    """
    warnings = [
        f"No {path}; default settings were used."
        for path, loaded in (
            (config_dir / POLICY_FILENAME, config.policy_path),
            (config_dir / SETUP_FILENAME, config.setup_path),
        )
        if loaded is None
    ]
    warnings.extend(
        f"Setup entry matches no pipeline: {entry}"
        for entry in config.setup.unmatched_entries(
            {(b.pipeline_name, b.pipeline_version) for b in all_bundles}
        )
    )
    status = _git(repo_root, "status", "--porcelain")
    report = Report(
        tool_version=__version__,
        nipoppy_version=package_version("nipoppy"),
        tiers_requested=[t.value for t in tiers],
        git_commit=_git(repo_root, "rev-parse", "HEAD") or None,
        git_dirty=None if status is None else bool(status),
        policy_sha256=_sha256(config.policy_path),
        setup_sha256=_sha256(config.setup_path),
        warnings=warnings,
    )
    for bundle in selected:
        settings = config.setup.for_pipeline(
            bundle.pipeline_name, bundle.pipeline_version
        )
        try:
            reference_bundle = resolve_reference(
                bundle,
                repo_root,
                all_bundles,
                cli_reference=reference,
                config_reference=settings.reference if settings else None,
            )
        except (NotImplementedError, FileNotFoundError) as error:
            raise SetupError(f"Reference for {bundle.path}: {error}") from None
        # One pipeline uses the work directory itself.
        bundle_work_dir = (
            work_dir
            if len(selected) == 1
            else work_dir / _work_dir_name(bundle, bundle_paths[bundle.path])
        )
        bundle_work_dir.mkdir(parents=True, exist_ok=True)
        ctx = CheckContext(
            repo_root=repo_root,
            config=config,
            bundles=all_bundles,
            reference=reference_bundle,
            mirror_root=(
                repo_root / config.setup.mirror_path
                if config.setup.mirror_path
                else None
            ),
            work_dir=bundle_work_dir,
            **(publication or {}),
        )
        try:
            files = bundle_files(bundle.path)
        except ValueError:
            files = None  # static/nipoppy/pipeline-layout reports the subdirectory
        bundle_report = PipelineReport(
            path=bundle_paths[bundle.path],
            pipeline_type=bundle.pipeline_type.value if bundle.pipeline_type else "",
            pipeline_name=bundle.pipeline_name,
            pipeline_version=bundle.pipeline_version,
            files=files,
        )
        for tier in tiers:
            run_tier(tier, bundle, ctx)
        # Includes tiers run as preconditions, e.g. static before end-to-end.
        bundle_report.tiers = {
            tier.value: ctx.prior_results[tier]
            for tier in TIER_ORDER
            if tier in ctx.prior_results
        }
        report.pipelines.append(bundle_report)
    return report


def _publication_context(
    validated_report: Report | None,
    zenodo_ids_path: Path | None,
    default_branch: str,
    no_clean_tree_check: bool,
) -> dict:
    return {
        "validated_report": validated_report,
        "zenodo_ids_path": zenodo_ids_path,
        "default_branch": default_branch,
        "require_clean_tree": not no_clean_tree_check,
    }


def _zenodo_id_to_update(
    zenodo_id: str | None, ids_path: Path, pipeline_path: str
) -> str | None:
    """Return the Zenodo id to publish a new version of, or None for a new record.

    Without ``zenodo_id``, it is the pipeline's concept id in ``ids_path``, if
    listed. Raises SetupError if ``zenodo_id`` is neither that concept id nor its
    recorded record id.
    """
    found = ZenodoIds.read(ids_path).by_path(pipeline_path)
    if found is None:
        return zenodo_id
    concept_id, entry = found
    if zenodo_id is None:
        return concept_id
    if zenodo_id.removeprefix("zenodo.") not in (concept_id, entry.record_id):
        raise SetupError(
            f"--zenodo-id {zenodo_id} doesn't match {ids_path.name}, which has "
            f"concept {concept_id} (record {entry.record_id}) for {pipeline_path}."
        )
    return zenodo_id


def _refuse_existing_record(bundle: Bundle, mirror: Mirror) -> None:
    """Raise SetupError if the mirror has a record of ``bundle``'s pipeline version."""
    pipeline_type = bundle.pipeline_type.value if bundle.pipeline_type else None
    try:
        existing = published_records(
            mirror.read_index(),
            pipeline_type,
            bundle.pipeline_name,
            bundle.pipeline_version,
        )
    except SyncError as error:
        raise SetupError(
            f"{error}\nCan't check for existing records; pass --zenodo-id or "
            "--new-record."
        ) from None
    if existing:
        records = ", ".join(
            f"concept {e.concept_id} (record {e.latest_record_id})" for e in existing
        )
        raise SetupError(
            f"Zenodo already has {bundle.pipeline_name} {bundle.pipeline_version}: "
            f"{records}. Pass --zenodo-id to publish a new version of it, or "
            "--new-record to create a separate record."
        )


def _add_end_to_end(report: Report, end_to_end: Report) -> None:
    """Copy the end-to-end result of ``end_to_end`` into ``report``.

    Raises SetupError if the report has no end-to-end result for the bundle or
    was made on different files.
    """
    entry = report.pipelines[0]
    for other in end_to_end.pipelines:
        if other.path != entry.path:
            continue
        result = other.tiers.get(Tier.END_TO_END.value)
        if result is None:
            break
        if other.files != entry.files:
            raise SetupError(
                f"The end-to-end report was made on different files of {entry.path}."
            )
        entry.tiers[Tier.END_TO_END.value] = result
        return
    raise SetupError(
        f"The end-to-end report has no end-to-end result for {entry.path}."
    )


def _findings(report: Report):
    """Yield the path of each finding's file (or bundle) and the finding."""
    for bundle in report.pipelines:
        for result in bundle.tiers.values():
            for finding in result.findings:
                path = bundle.path
                if finding.file:
                    path = f"{path}/{finding.file}"
                yield path, finding


def _blocking_lines(report: Report) -> list[str]:
    return [
        f"  {path}: {finding.check_id}: {finding.message}"
        for path, finding in _findings(report)
        if finding.blocking
    ]


def _warning_lines(report: Report) -> list[str]:
    return [
        f"  {path}: {finding.check_id}: {finding.message}"
        for path, finding in _findings(report)
        if not finding.blocking
        and not finding.exempted
        and finding.severity == Severity.WARNING
    ]


def _text_summary(report: Report) -> str:
    """Return the failures and warnings of ``report`` as plain text."""
    failed = sum(
        any(f.blocking for r in bundle.tiers.values() for f in r.findings)
        for bundle in report.pipelines
    )
    count = len(report.pipelines)
    lines = [
        f"Checked {count} pipeline{'' if count == 1 else 's'}: "
        + (f"{failed} failed." if failed else "all passed.")
    ]
    for title, items in (
        ("Failures:", _blocking_lines(report)),
        ("Warnings:", _warning_lines(report)),
    ):
        if items:
            lines += [title, *items]
    return "\n".join(lines)


def _annotation_lines(report: Report) -> list[str]:
    """Return GitHub Actions error and warning commands for ``report``'s findings.

    Failures become errors and other warnings become warnings; each points at
    the finding's file, or the pipeline's config.json if it has none.
    """
    lines = []
    for path, finding in _findings(report):
        if finding.blocking:
            level = "error"
        elif not finding.exempted and finding.severity == Severity.WARNING:
            level = "warning"
        else:
            continue
        if not finding.file:
            path = f"{path}/{CONFIG_FILENAME}"
        properties = (
            f"file={_escape(path, True)},title={_escape(finding.check_id, True)}"
        )
        lines.append(f"::{level} {properties}::{_escape(finding.message)}")
    return lines


def _escape(text: str, is_property: bool = False) -> str:
    """Escape ``text`` for a GitHub Actions workflow command."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if is_property:
        text = text.replace(":", "%3A").replace(",", "%2C")
    return text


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
@click.option(
    "--repo-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=".",
    help="Repo root. PIPELINE must be inside it.",
)
@click.option(
    "--config-dir",
    type=click.Path(file_okay=False, path_type=Path),
    show_default=f"<repo root>/{CONFIG_DIRNAME}",
    help="Directory with policy.yml and setup.yml.",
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
    if config_dir is not None and not config_dir.is_dir():
        raise SetupError(f"Config directory not found: {config_dir}")
    config_dir = config_dir or repo_root / CONFIG_DIRNAME
    ids_path = zenodo_ids_path or repo_root / ZENODO_IDS_FILENAME
    e2e_report = _load_report(end_to_end_report)
    try:
        config = load_config(config_dir)
        all_bundles = discover_bundles(repo_root, config.setup.pipeline_globs)
    except (ValueError, FileNotFoundError) as error:
        raise SetupError(str(error)) from None
    publisher = _Publisher(
        config=config,
        config_dir=config_dir,
        repo_root=repo_root,
        all_bundles=all_bundles,
        work_dir=work_dir,
        token_file=zenodo_token_file,
        community=community,
        yes=yes,
        publication_options=(zenodo_ids_path, default_branch, no_clean_tree_check),
        update_ids_path=ids_path if update_zenodo_ids else None,
    )
    if changed_since is not None:
        _publish_changed(publisher, changed_since, ids_path, summary_path)
        return

    try:
        selected = Bundle.from_dir(bundle)
        path = relative_path(selected.path, repo_root)
        zenodo_id = _zenodo_id_to_update(zenodo_id, ids_path, path)
    except (ValueError, FileNotFoundError) as error:
        raise SetupError(str(error)) from None
    if zenodo_id is None and not new_record:
        _refuse_existing_record(selected, Mirror(mirror))
    outcome = publisher.publish(selected, zenodo_id, e2e_report, report_path)
    if outcome == _Outcome.DECLINED:
        raise click.Abort()
    if outcome == _Outcome.CHECKS_FAILED:
        raise SystemExit(EXIT_BLOCKING)
    if outcome == _Outcome.UPLOAD_FAILED:
        raise SetupError("Upload failed; see Nipoppy's output above.")
    if outcome == _Outcome.INCLUSION_FAILED:
        raise SystemExit(EXIT_USAGE)


class _Outcome(str, Enum):
    UPLOADED = "uploaded"
    CHECKS_FAILED = "checks failed; not uploaded"
    DECLINED = "declined; not uploaded"
    ERROR = "failed before upload; see the output above"
    UPLOAD_FAILED = "upload failed"
    INCLUSION_FAILED = "uploaded, but a community inclusion request failed"
    NEW_RECORD = "no entry in zenodo_ids.json; publish it locally to create its record"


@dataclass
class _Publisher:
    """Checks and uploads pipelines with the same settings."""

    config: ChecksConfig
    config_dir: Path
    repo_root: Path
    all_bundles: list[Bundle]
    work_dir: Path | None
    token_file: Path
    community: bool
    yes: bool
    publication_options: tuple[Path | None, str, bool]
    # zenodo_ids.json to write new versions' record ids to; None to leave it.
    update_ids_path: Path | None = None

    def publish(
        self,
        bundle: Bundle,
        zenodo_id: str | None,
        e2e_report: Report | None = None,
        report_path: Path | None = None,
    ) -> _Outcome:
        """Check ``bundle``, then upload it as a new version of ``zenodo_id``.

        Without ``zenodo_id`` it is uploaded as a new record.
        """
        report = self._check(bundle, e2e_report)
        if report_path:
            report.write_json(report_path)
        if report.blocking:
            click.echo("Not publishing; these checks failed:", err=True)
            click.echo("\n".join(_blocking_lines(report)), err=True)
            return _Outcome.CHECKS_FAILED

        entry = report.pipelines[0]
        click.echo(
            f"All checks passed for {entry.path} "
            f"({entry.pipeline_name} {entry.pipeline_version})."
        )
        if zenodo_id:
            click.echo(
                f"It will be uploaded as a new version of Zenodo record {zenodo_id}."
            )
        else:
            click.echo("It will be uploaded as a new Zenodo record.")
        click.echo("The upload is permanent and publishes immediately.")
        if not self.yes and not click.confirm("Upload now?"):
            return _Outcome.DECLINED
        result = upload_pipeline(
            bundle.path, self.token_file, zenodo_id, self.community
        )
        if not result.succeeded:
            return _Outcome.UPLOAD_FAILED
        if zenodo_id and self.update_ids_path is not None:
            self._record_new_version(bundle, result.record_id)
        communities = self.config.setup.communities_for(
            bundle.pipeline_name, bundle.pipeline_version
        )
        if zenodo_id is None and communities:
            return self._request_inclusion(result.record_id, communities)
        return _Outcome.UPLOADED

    def _record_new_version(self, bundle: Bundle, record_id: str | None) -> None:
        """Set the record id of ``bundle``'s entry in zenodo_ids.json."""
        path = relative_path(bundle.path, self.repo_root)
        ids_path = self.update_ids_path
        if record_id is None:
            click.echo(
                f"Nipoppy reported no new record id for {path} (e.g. because the "
                f"files are unchanged); {ids_path.name} isn't updated.",
                err=True,
            )
            return
        ids = ZenodoIds.read(ids_path)
        found = ids.by_path(path)
        if found is None:
            click.echo(f"{path} has no entry in {ids_path.name} to update.", err=True)
            return
        found[1].record_id = record_id
        ids.write(ids_path)
        click.echo(f"Set the record id of {path} in {ids_path.name} to {record_id}.")

    def _request_inclusion(
        self, record_id: str | None, communities: list[str]
    ) -> _Outcome:
        """Ask ``communities`` to include the new record."""
        if record_id is None:
            click.echo(
                "Couldn't read the new record's id from Nipoppy's output; request "
                "its inclusion with: nipoppy-pipeline-tools request-inclusion "
                "<record id>",
                err=True,
            )
            return _Outcome.INCLUSION_FAILED
        try:
            request_inclusion(record_id, communities, self.token_file)
        except (ZenodoAPIError, httpx.HTTPError) as error:
            click.echo(f"Community inclusion request failed: {error}", err=True)
            return _Outcome.INCLUSION_FAILED
        click.echo(
            f"Requested inclusion of Zenodo record {record_id} in "
            f"{len(communities)} communit{'y' if len(communities) == 1 else 'ies'}."
        )
        return _Outcome.UPLOADED

    def _check(self, bundle: Bundle, e2e_report: Report | None) -> Report:
        """Run the validation tiers, then the publication tier, on ``bundle``."""
        bundle_paths = {bundle.path: relative_path(bundle.path, self.repo_root)}
        try:
            with ExitStack() as stack:
                work_dir = self.work_dir
                if work_dir is None:
                    work_dir = Path(stack.enter_context(TemporaryDirectory()))
                work_dir = work_dir / bundle_paths[bundle.path].replace("/", "_")

                def run(tiers, subdir, publication=None):
                    return _run(
                        self.config,
                        self.config_dir,
                        tiers,
                        self.repo_root,
                        self.all_bundles,
                        [bundle],
                        bundle_paths,
                        None,
                        work_dir / subdir,
                        publication,
                    )

                validation = run([Tier.STATIC, Tier.SIMULATION], "validation")
                if e2e_report is not None:
                    _add_end_to_end(validation, e2e_report)
                publication = run(
                    [Tier.PUBLICATION],
                    "publication",
                    _publication_context(validation, *self.publication_options),
                )
        except click.ClickException:
            raise
        except Exception as error:
            raise SetupError(f"Internal error: {error!r}") from error

        validation.tiers_requested = [
            t.value for t in (Tier.STATIC, Tier.SIMULATION, Tier.PUBLICATION)
        ]
        for entry, published in zip(
            validation.pipelines, publication.pipelines, strict=True
        ):
            entry.tiers.update(published.tiers)
        return validation


def _publish_changed(
    publisher: _Publisher, ref: str, ids_path: Path, summary_path: Path | None
) -> None:
    """Publish the pipelines changed since ``ref`` that have a Zenodo record.

    Exits with the most severe outcome's exit code.
    """
    repo_root = publisher.repo_root
    changed = _changed_files(repo_root, ref)
    try:
        ids = ZenodoIds.read(ids_path)
    except ValueError as error:
        raise SetupError(f"{ids_path}: {error}") from None
    outcomes: dict[str, _Outcome] = {}
    for bundle in publisher.all_bundles:
        path = relative_path(bundle.path, repo_root)
        if not any(_is_under(f, path) for f in changed):
            continue
        found = ids.by_path(path)
        if found is None:
            outcomes[path] = _Outcome.NEW_RECORD
            continue
        click.echo(f"--- {path} (Zenodo concept {found[0]})")
        try:
            outcomes[path] = publisher.publish(bundle, found[0])
        except (click.ClickException, ValueError, OSError) as error:
            message = (
                error.format_message()
                if isinstance(error, click.ClickException)
                else str(error)
            )
            click.echo(f"Error: {message}", err=True)
            outcomes[path] = _Outcome.ERROR

    if not outcomes:
        click.echo(f"No pipelines changed since {ref}; nothing to publish.")
    summary = _publish_summary(ref, outcomes)
    click.echo(summary)
    if summary_path:
        summary_path.write_text(summary)
    failed = {_Outcome.ERROR, _Outcome.UPLOAD_FAILED, _Outcome.INCLUSION_FAILED}
    if failed & set(outcomes.values()):
        raise SystemExit(EXIT_USAGE)
    if _Outcome.CHECKS_FAILED in outcomes.values():
        raise SystemExit(EXIT_BLOCKING)


def _publish_summary(ref: str, outcomes: dict[str, _Outcome]) -> str:
    lines = [f"# Pipelines changed since {ref}", ""]
    if not outcomes:
        lines.append("None; nothing was published.")
    lines.extend(f"- `{path}`: {outcome.value}" for path, outcome in outcomes.items())
    return "\n".join(lines) + "\n"


@main.command("pull")
@click.option(
    "--repo-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=".",
    help="Repo root. pipeline_globs in setup.yml and --zenodo-ids are relative to it.",
)
@click.option(
    "--mirror",
    default=DEFAULT_MIRROR,
    help="Local checkout of the pipeline-store-mirror repo, or the base URL of "
    "its raw files.",
)
@click.option(
    "--zenodo-ids",
    type=click.Path(dir_okay=False, path_type=Path),
    default="zenodo_ids.json",
    help="File that maps pipeline directories to their Zenodo records, relative "
    "to the repo root. Created if missing.",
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
    zenodo_ids: Path,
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
    try:
        config = load_config(repo_root / CONFIG_DIRNAME)
        result = pull_from_mirror(
            repo_root,
            source,
            repo_root / zenodo_ids,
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
@click.option(
    "--repo-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=".",
    help="Repo root, for setup.yml and zenodo_ids.json.",
)
@click.option(
    "--config-dir",
    type=click.Path(file_okay=False, path_type=Path),
    show_default=f"<repo root>/{CONFIG_DIRNAME}",
    help="Directory with setup.yml.",
)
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
    record and communities in setup.yml are used. RECORD_ID is any Zenodo
    record id, asked with the repo-wide communities in setup.yml. --community
    replaces the communities from setup.yml. A community that already includes
    the record, or already has a request for it, is skipped.

    \b
    Exit codes:
      0  requested
      2  invalid input, or a request failed
    """
    try:
        config = load_config(config_dir or repo_root / CONFIG_DIRNAME)
    except (ValueError, FileNotFoundError) as error:
        raise SetupError(str(error)) from None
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
@click.option(
    "--repo-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=".",
    help="Repo root. Pipelines must be inside it.",
)
@click.option(
    "--config-dir",
    type=click.Path(file_okay=False, path_type=Path),
    show_default=f"<repo root>/{CONFIG_DIRNAME}",
    help="Directory with setup.yml.",
)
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
    try:
        config = load_config(config_dir or repo_root / CONFIG_DIRNAME)
        all_bundles = discover_bundles(repo_root, config.setup.pipeline_globs)
        if pipeline.startswith("zenodo:"):
            raise SetupError("zenodo:<id> pipelines aren't supported yet.")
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
