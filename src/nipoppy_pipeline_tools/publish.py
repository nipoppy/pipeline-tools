"""Check pipelines, then upload them to Zenodo with Nipoppy."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory

import click
import httpx
from nipoppy.zenodo_api import ZenodoAPIError

from nipoppy_pipeline_tools.bundle import Bundle, relative_path
from nipoppy_pipeline_tools.checking import (
    PublicationOptions,
    add_end_to_end,
    run_checks,
    work_dir_name,
)
from nipoppy_pipeline_tools.config import ChecksConfig
from nipoppy_pipeline_tools.errors import (
    EXIT_BLOCKING,
    EXIT_USAGE,
    SetupError,
    internal_errors,
)
from nipoppy_pipeline_tools.findings import Report, Tier
from nipoppy_pipeline_tools.nipoppy_cli import upload_pipeline
from nipoppy_pipeline_tools.paths import is_under
from nipoppy_pipeline_tools.report_text import blocking_lines
from nipoppy_pipeline_tools.schemas.zenodo_ids import ZenodoIds
from nipoppy_pipeline_tools.sync import Mirror, SyncError, published_records
from nipoppy_pipeline_tools.zenodo import request_inclusion


def zenodo_id_to_update(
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


def refuse_existing_record(bundle: Bundle, mirror: Mirror) -> None:
    """Raise SetupError if the mirror has a record of ``bundle``'s pipeline version."""
    try:
        existing = published_records(
            mirror.read_index(),
            bundle.pipeline_type_value,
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


class Outcome(str, Enum):
    """What happened to one pipeline; the value is shown in the summary."""

    UPLOADED = "uploaded"
    CHECKS_FAILED = "checks failed; not uploaded"
    DECLINED = "declined; not uploaded"
    ERROR = "failed before upload; see the output above"
    UPLOAD_FAILED = "upload failed"
    INCLUSION_FAILED = "uploaded, but a community inclusion request failed"
    NEW_RECORD = "no entry in zenodo_ids.json; publish it locally to create its record"


@dataclass
class Publisher:
    """Checks and uploads pipelines with the same settings."""

    config: ChecksConfig
    config_dir: Path
    repo_root: Path
    all_bundles: list[Bundle]
    work_dir: Path | None
    token_file: Path
    community: bool
    yes: bool
    publication: PublicationOptions
    # zenodo_ids.json to write new versions' record ids to; None to leave it.
    update_ids_path: Path | None = None

    def publish(
        self,
        bundle: Bundle,
        zenodo_id: str | None,
        e2e_report: Report | None = None,
        report_path: Path | None = None,
    ) -> Outcome:
        """Check ``bundle``, then upload it as a new version of ``zenodo_id``.

        Without ``zenodo_id`` it is uploaded as a new record.
        """
        report = self._check(bundle, e2e_report)
        if report_path:
            report.write_json(report_path)
        if report.blocking:
            click.echo("Not publishing; these checks failed:", err=True)
            click.echo("\n".join(blocking_lines(report)), err=True)
            return Outcome.CHECKS_FAILED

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
            return Outcome.DECLINED
        community = self.community or self.config.setup.nipoppy_community_for(
            bundle.pipeline_name, bundle.pipeline_version
        )
        result = upload_pipeline(bundle.path, self.token_file, zenodo_id, community)
        if not result.succeeded:
            return Outcome.UPLOAD_FAILED
        if zenodo_id and self.update_ids_path is not None:
            self._record_new_version(bundle, result.record_id)
        communities = self.config.setup.communities_for(
            bundle.pipeline_name, bundle.pipeline_version
        )
        if zenodo_id is None and communities:
            return self._request_inclusion(result.record_id, communities)
        return Outcome.UPLOADED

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
    ) -> Outcome:
        """Ask ``communities`` to include the new record."""
        if record_id is None:
            click.echo(
                "Couldn't read the new record's id from Nipoppy's output; request "
                "its inclusion with: nipoppy-pipeline-tools request-inclusion "
                "<record id>",
                err=True,
            )
            return Outcome.INCLUSION_FAILED
        try:
            request_inclusion(record_id, communities, self.token_file)
        except (ZenodoAPIError, httpx.HTTPError) as error:
            click.echo(f"Community inclusion request failed: {error}", err=True)
            return Outcome.INCLUSION_FAILED
        click.echo(
            f"Requested inclusion of Zenodo record {record_id} in "
            f"{len(communities)} communit{'y' if len(communities) == 1 else 'ies'}."
        )
        return Outcome.UPLOADED

    def _check(self, bundle: Bundle, e2e_report: Report | None) -> Report:
        """Run the validation tiers, then the publication tier, on ``bundle``."""
        path = relative_path(bundle.path, self.repo_root)
        with internal_errors():
            with ExitStack() as stack:
                work_dir = self.work_dir
                if work_dir is None:
                    work_dir = Path(stack.enter_context(TemporaryDirectory()))
                work_dir = work_dir / work_dir_name(bundle, path)

                def run(tiers, subdir, publication=None):
                    return run_checks(
                        self.config,
                        self.config_dir,
                        tiers,
                        self.repo_root,
                        self.all_bundles,
                        [bundle],
                        work_dir / subdir,
                        publication=publication,
                    )

                validation = run([Tier.STATIC, Tier.SIMULATION], "validation")
                if e2e_report is not None:
                    add_end_to_end(validation, e2e_report)
                publication = run(
                    [Tier.PUBLICATION],
                    "publication",
                    self.publication.with_report(validation),
                )

        validation.tiers_requested = [
            t.value for t in (Tier.STATIC, Tier.SIMULATION, Tier.PUBLICATION)
        ]
        for entry, published in zip(
            validation.pipelines, publication.pipelines, strict=True
        ):
            entry.tiers.update(published.tiers)
        return validation


def publish_changed(
    publisher: Publisher,
    ref: str,
    changed: list[str],
    ids_path: Path,
    summary_path: Path | None,
) -> None:
    """Publish the pipelines with ``changed`` files that have a Zenodo record.

    ``changed`` are the files changed since ``ref``, relative to the repo root.
    Exits with the most severe outcome's exit code.
    """
    repo_root = publisher.repo_root
    try:
        ids = ZenodoIds.read(ids_path)
    except ValueError as error:
        raise SetupError(f"{ids_path}: {error}") from None
    outcomes: dict[str, Outcome] = {}
    for bundle in publisher.all_bundles:
        path = relative_path(bundle.path, repo_root)
        if not any(is_under(f, path) for f in changed):
            continue
        found = ids.by_path(path)
        if found is None:
            outcomes[path] = Outcome.NEW_RECORD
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
            outcomes[path] = Outcome.ERROR

    if not outcomes:
        click.echo(f"No pipelines changed since {ref}; nothing to publish.")
    summary = _summary(ref, outcomes)
    click.echo(summary)
    if summary_path:
        summary_path.write_text(summary)
    failed = {Outcome.ERROR, Outcome.UPLOAD_FAILED, Outcome.INCLUSION_FAILED}
    if failed & set(outcomes.values()):
        raise SystemExit(EXIT_USAGE)
    if Outcome.CHECKS_FAILED in outcomes.values():
        raise SystemExit(EXIT_BLOCKING)


def _summary(ref: str, outcomes: dict[str, Outcome]) -> str:
    """Return the Markdown list of each pipeline's outcome."""
    lines = [f"# Pipelines changed since {ref}", ""]
    if not outcomes:
        lines.append("None; nothing was published.")
    lines.extend(f"- `{path}`: {outcome.value}" for path, outcome in outcomes.items())
    return "\n".join(lines) + "\n"
