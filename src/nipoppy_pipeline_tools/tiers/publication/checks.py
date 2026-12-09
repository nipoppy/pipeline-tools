"""The ``publication/*`` checks, run right before the upload.

The tier is gated by the report of the validation it publishes
(``CheckContext.validated_report``). Every check fails closed, because an upload
can't be undone: a missing report, an unreadable ``zenodo_ids.json``, no git or
an unreachable Zenodo is a blocking finding, not a skip.
"""

from __future__ import annotations

import subprocess

import httpx
from nipoppy.zenodo_api import ZenodoAPIError

from nipoppy_pipeline_tools.bundle import Bundle, bundle_files, relative_path
from nipoppy_pipeline_tools.findings import (
    Finding,
    PipelineReport,
    TierStatus,
)
from nipoppy_pipeline_tools.schemas.zenodo_ids import ZENODO_IDS_FILENAME, ZenodoIds
from nipoppy_pipeline_tools.tiers.base import CheckContext, register_check
from nipoppy_pipeline_tools.zenodo import ZenodoClient


def _validated(
    check_id: str, bundle: Bundle, ctx: CheckContext
) -> PipelineReport | Finding:
    """Return the validated report's entry for ``bundle``, or a finding."""
    if ctx.validated_report is None:
        return Finding(check_id, "No validated report was given.")
    path = relative_path(bundle.path, ctx.repo_root)
    for entry in ctx.validated_report.pipelines:
        if entry.path == path:
            return entry
    return Finding(check_id, f"The validated report has no entry for {path}.")


@register_check("publication/unchanged-files")
def check_unchanged_files(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report files that differ from the ones in the validated report."""
    entry = _validated("publication/unchanged-files", bundle, ctx)
    if isinstance(entry, Finding):
        return [entry]
    if entry.files is None:
        return [
            Finding(
                "publication/unchanged-files",
                "The validated report has no file checksums for the pipeline.",
            )
        ]
    try:
        current = bundle_files(bundle.path)
    except ValueError as error:
        return [Finding("publication/unchanged-files", str(error))]
    findings = []
    for name in sorted(set(entry.files) | set(current)):
        if name not in current:
            what = "was removed"
        elif name not in entry.files:
            what = "was added"
        elif current[name] != entry.files[name]:
            what = "changed"
        else:
            continue
        findings.append(
            Finding(
                "publication/unchanged-files",
                f"{name} {what} after validation.",
                file=name,
                subject=name,
            )
        )
    return findings


@register_check("publication/required-tiers")
def check_required_tiers(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report each required tier that didn't pass in the validated report."""
    entry = _validated("publication/required-tiers", bundle, ctx)
    if isinstance(entry, Finding):
        return [entry]
    findings = []
    for tier in ctx.config.policy.required_tiers:
        result = entry.tiers.get(tier.value)
        if result is None:
            outcome = "didn't run"
        elif result.status == TierStatus.FAILED:
            outcome = "failed"
        elif result.status == TierStatus.SKIPPED and not result.not_applicable:
            outcome = "was skipped"
        else:
            continue
        findings.append(
            Finding(
                "publication/required-tiers",
                f"Required tier {tier.value} {outcome}.",
                subject=tier.value,
            )
        )
    return findings


@register_check("publication/latest-base")
def check_latest_base(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report a bundle whose recorded Zenodo version isn't the latest one.

    A bundle without an entry in ``zenodo_ids.json`` is a new record.
    """
    check_id = "publication/latest-base"
    ids_path = ctx.zenodo_ids_path or ctx.repo_root / ZENODO_IDS_FILENAME
    try:
        found = ZenodoIds.read(ids_path).by_path(
            relative_path(bundle.path, ctx.repo_root)
        )
    except (OSError, ValueError) as error:
        return [Finding(check_id, f"Can't read {ids_path}: {error}")]
    if found is None:
        return []
    concept_id, entry = found
    try:
        latest = _latest_version_id(ctx, entry.record_id)
    except (ZenodoAPIError, httpx.HTTPError, ValueError, KeyError) as error:
        return [
            Finding(
                check_id,
                f"Can't get the latest version of Zenodo record {entry.record_id} "
                f"(concept {concept_id}): {error}",
                subject=entry.record_id,
            )
        ]
    if str(latest) != entry.record_id:
        return [
            Finding(
                check_id,
                f"{ids_path.name} has record {entry.record_id} but the latest "
                f"version is {latest}. Update the repo before publishing.",
                subject=entry.record_id,
            )
        ]
    return []


def _latest_version_id(ctx: CheckContext, record_id: str) -> str:
    """Return the latest version of ``record_id``, closing a client made here."""
    if ctx.zenodo is not None:
        return ctx.zenodo.get_latest_version_id(record_id)
    zenodo = ZenodoClient()
    try:
        return zenodo.get_latest_version_id(record_id)
    finally:
        zenodo.close()


@register_check("publication/clean-tree")
def check_clean_tree(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report uncommitted changes in the bundle, or HEAD not on the default branch."""
    check_id = "publication/clean-tree"
    if not ctx.require_clean_tree:
        return []
    try:
        branch = _git(ctx, "rev-parse", "--abbrev-ref", "HEAD")
        changes = _git(ctx, "status", "--porcelain", "--", str(bundle.path.resolve()))
    except (OSError, subprocess.CalledProcessError) as error:
        return [Finding(check_id, f"Can't read the git state: {error}")]
    findings = []
    if branch != ctx.default_branch:
        findings.append(
            Finding(
                check_id,
                f"HEAD is on {branch}, not {ctx.default_branch}.",
                subject=branch,
            )
        )
    if changes:
        findings.append(
            Finding(
                check_id,
                "The pipeline has uncommitted changes:\n" + changes,
            )
        )
    return findings


def _git(ctx: CheckContext, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(ctx.repo_root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()
