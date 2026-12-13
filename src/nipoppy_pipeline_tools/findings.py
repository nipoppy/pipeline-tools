"""Findings, tier results and reports produced by the checks."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, TypedDict

from nipoppy_pipeline_tools.schemas.versioning import require_major_version

# Version of the JSON report format. Readers refuse another major version and
# ignore unknown fields within the same major version. New tier, status or
# severity values need a new major version, because older readers reject them.
REPORT_SCHEMA_VERSION = "2.1"

# Check id for a check that crashed. It always blocks and can't be overridden or
# exempted.
CRASH_CHECK_ID = "crash"


class Tier(str, Enum):
    """Validation tiers, in the order they run."""

    STATIC = "static"
    SIMULATION = "simulation"
    END_TO_END = "end-to-end"
    PUBLICATION = "publication"
    COMPATIBILITY = "compatibility"


TIER_ORDER = list(Tier)

# Tiers whose results never affect the exit code.
REPORT_ONLY_TIERS = frozenset({Tier.COMPATIBILITY})


class Severity(str, Enum):
    """Severity of a finding, before policy is applied."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class TierStatus(str, Enum):
    """Outcome of one tier for one bundle. Only PASSED counts as passing."""

    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class Finding:
    """One problem or observation reported by a check.

    ``file`` is relative to the bundle directory. ``subject`` is the exact value
    the finding is about, e.g. the image repository for
    ``static/safety/image-registry``; exemptions match on it. ``severity``,
    ``exempted`` and ``blocking`` are set by the tier runner, not by the check.
    """

    check_id: str
    message: str
    file: str | None = None
    subject: str | None = None
    severity: Severity = Severity.INFO
    exempted: bool = False
    blocking: bool = False

    @property
    def is_warning(self) -> bool:
        """Whether this is a non-blocking, non-exempted warning to show."""
        return (
            not self.blocking
            and not self.exempted
            and self.severity == Severity.WARNING
        )


def _now() -> str:
    """Return the local time with its UTC offset, e.g. 2026-12-09T16:18:56-05:00."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


class SimulationExtras(TypedDict, total=False):
    """Keys that the simulation tier writes to ``TierResult.extras``."""

    image_digest: str  # e.g. docker.io/nipreps/fmriprep@sha256:...
    rendered_commands: dict[str, str]  # step name -> full command line
    container_command: dict[str, str]  # step name -> container part only
    reference_path: str  # reference bundle used for the diff
    # step name -> one "+flag", "-flag" or "~flag" line per change, or "no changes"
    command_diff: dict[str, str]


class StepRun(TypedDict, total=False):
    """Outcome of running one pipeline step in the end-to-end tier."""

    exit_code: int
    runtime_seconds: float
    peak_memory_mb: float
    log_path: str  # relative to the work directory
    timed_out: bool  # the step was killed at its timeout
    invocation_overrides: dict[str, Any]  # merged over the invocation for this run


class EndToEndExtras(TypedDict, total=False):
    """Keys that the end-to-end tier writes to ``TierResult.extras``."""

    dataset: str  # e.g. openneuro:ds000114@1.0.2
    participant_id: str
    session_id: str
    image: str  # CONTAINER_INFO.URI, e.g. docker://nipreps/mriqc:24.0.2
    image_digest: str  # digest of the image that actually ran
    steps: dict[str, StepRun]  # step name -> outcome
    untracked_outputs: list[str]
    output_dir: str  # relative to the study, e.g. derivatives/mriqc/24.0.2/output
    output_files: list[str]  # relative to output_dir
    # log path relative to the work directory -> its last lines, for each
    # simulation or run that failed
    log_excerpts: dict[str, str]


@dataclass
class TierResult:
    """Findings of one tier for one bundle.

    ``checks_run`` lists the checks that ran to completion. ``skipped_checks`` maps
    checks that skipped themselves to the reason. ``not_applicable`` is True if
    the tier was skipped because the bundle has nothing for it to check.
    ``extras`` holds tier outputs; their keys are defined by ``SimulationExtras``
    and ``EndToEndExtras``.
    """

    tier: Tier
    status: TierStatus
    findings: list[Finding] = field(default_factory=list)
    skipped_reason: str | None = None
    not_applicable: bool = False
    checks_run: list[str] = field(default_factory=list)
    skipped_checks: dict[str, str] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass
class PipelineReport:
    """Results of all tiers run on one bundle.

    ``path`` is relative to the repo root, in POSIX form. ``files`` maps each file
    name to its MD5 checksum, as Zenodo stores them; it is None if the bundle has
    a subdirectory.
    """

    path: str
    pipeline_type: str
    pipeline_name: str
    pipeline_version: str
    files: dict[str, str] | None
    tiers: dict[str, TierResult] = field(default_factory=dict)

    @property
    def blocking(self) -> bool:
        """Return True if any tier failed, ignoring report-only tiers."""
        return any(
            t.status == TierStatus.FAILED
            for t in self.tiers.values()
            if t.tier not in REPORT_ONLY_TIERS
        )


@dataclass
class Report:
    """Report of one ``nipoppy-pipeline-tools`` run.

    ``policy_sha256`` and ``setup_sha256`` are None when that file doesn't
    exist and defaults were used. ``git_dirty`` is True if the repo had
    uncommitted changes. ``warnings`` holds run-level problems, e.g.
    setup entries that match no bundle.
    """

    tool_version: str
    nipoppy_version: str
    tiers_requested: list[str]
    git_commit: str | None = None
    git_dirty: bool | None = None
    policy_sha256: str | None = None
    setup_sha256: str | None = None
    warnings: list[str] = field(default_factory=list)
    pipelines: list[PipelineReport] = field(default_factory=list)
    schema_version: str = REPORT_SCHEMA_VERSION
    # Local time of the machine that wrote the report, with its UTC offset.
    created: str = field(default_factory=_now)

    @property
    def blocking(self) -> bool:
        """Return True if any bundle has a failed tier."""
        return any(b.blocking for b in self.pipelines)

    def all_findings(self) -> Iterator[tuple[PipelineReport, Finding]]:
        """Yield each finding with its pipeline, pipeline by pipeline."""
        for pipeline in self.pipelines:
            for result in pipeline.tiers.values():
                for finding in result.findings:
                    yield pipeline, finding

    def to_dict(self) -> dict[str, Any]:
        """Return the report as plain JSON values."""
        return json.loads(json.dumps(asdict(self)))

    def write_json(self, path: str | Path) -> None:
        """Write the report to ``path`` as JSON."""
        Path(path).write_text(json.dumps(self.to_dict(), indent=2) + "\n")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Report:
        """Build a report from data written by :meth:`to_dict`.

        Unknown fields are ignored. Raises ValueError if the major schema version
        differs.
        """
        require_major_version(data, REPORT_SCHEMA_VERSION, "The report")
        bundles = []
        for bundle in data["pipelines"]:
            tiers = {}
            for name, tier in bundle["tiers"].items():
                findings = [
                    Finding(
                        **{
                            **_known(Finding, f),
                            "severity": Severity(f["severity"]),
                        }
                    )
                    for f in tier["findings"]
                ]
                tiers[name] = TierResult(
                    **{
                        **_known(TierResult, tier),
                        "tier": Tier(tier["tier"]),
                        "status": TierStatus(tier["status"]),
                        "findings": findings,
                    }
                )
            bundles.append(
                PipelineReport(**{**_known(PipelineReport, bundle), "tiers": tiers})
            )
        return cls(**{**_known(cls, data), "pipelines": bundles})

    @classmethod
    def read_json(cls, path: str | Path) -> Report:
        """Read a report written by :meth:`write_json`."""
        return cls.from_dict(json.loads(Path(path).read_text()))

    def to_markdown(self) -> str:
        """Return a Markdown summary for PR comments and job summaries."""
        from nipoppy_pipeline_tools.markdown import render_markdown

        return render_markdown(self)


def _known(cls: type, data: dict[str, Any]) -> dict[str, Any]:
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in data.items() if k in names}
