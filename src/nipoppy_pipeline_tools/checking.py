"""Run tiers on a repo's bundles and build the report."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

from nipoppy_pipeline_tools import __version__
from nipoppy_pipeline_tools.bundle import (
    Bundle,
    bundle_files,
    relative_path,
    resolve_reference,
)
from nipoppy_pipeline_tools.config import POLICY_FILENAME, SETUP_FILENAME, ChecksConfig
from nipoppy_pipeline_tools.errors import SetupError
from nipoppy_pipeline_tools.findings import TIER_ORDER, PipelineReport, Report, Tier
from nipoppy_pipeline_tools.git import git_or_none
from nipoppy_pipeline_tools.tiers.base import CheckContext
from nipoppy_pipeline_tools.tiers.runner import run_tier


@dataclass(frozen=True)
class PublicationOptions:
    """Settings of the publication tier.

    ``validated_report`` is the report of the validation being published.
    """

    zenodo_ids_path: Path | None = None
    default_branch: str = "main"
    require_clean_tree: bool = True
    validated_report: Report | None = None

    def with_report(self, report: Report | None) -> PublicationOptions:
        """Return these options with ``validated_report`` set to ``report``."""
        return replace(self, validated_report=report)

    def context_fields(self) -> dict[str, Any]:
        """Return the ``CheckContext`` fields these options set."""
        return {
            "validated_report": self.validated_report,
            "zenodo_ids_path": self.zenodo_ids_path,
            "default_branch": self.default_branch,
            "require_clean_tree": self.require_clean_tree,
        }


def work_dir_name(bundle: Bundle, path: str) -> str:
    """Return the name of ``bundle``'s work directory: its repo path, flattened.

    Paths are unique within a repo, so the names are too.
    """
    name = path.replace("/", "_")
    if name in ("", "."):
        return f"{bundle.pipeline_name}-{bundle.pipeline_version}"
    return name


def run_checks(
    config: ChecksConfig,
    config_dir: Path,
    tiers: list[Tier],
    repo_root: Path,
    all_bundles: list[Bundle],
    selected: list[Bundle],
    work_dir: Path,
    reference: str | None = None,
    publication: PublicationOptions | None = None,
) -> Report:
    """Run ``tiers`` on the ``selected`` bundles and return the report.

    ``all_bundles`` are every bundle of the repo, for references and
    dependencies. With one selected bundle, ``work_dir`` is its work directory;
    with several, each gets a subdirectory. Raises SetupError if a reference
    can't be resolved.
    """
    bundle_paths = {b.path: relative_path(b.path, repo_root) for b in selected}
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
    status = git_or_none(repo_root, "status", "--porcelain")
    report = Report(
        tool_version=__version__,
        nipoppy_version=package_version("nipoppy"),
        tiers_requested=[t.value for t in tiers],
        git_commit=git_or_none(repo_root, "rev-parse", "HEAD") or None,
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
            else work_dir / work_dir_name(bundle, bundle_paths[bundle.path])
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
            **(publication.context_fields() if publication else {}),
        )
        try:
            files = bundle_files(bundle.path)
        except ValueError:
            files = None  # static/nipoppy/pipeline-layout reports the subdirectory
        bundle_report = PipelineReport(
            path=bundle_paths[bundle.path],
            pipeline_type=bundle.pipeline_type_value or "",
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


def add_end_to_end(report: Report, end_to_end: Report) -> None:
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


def _sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
