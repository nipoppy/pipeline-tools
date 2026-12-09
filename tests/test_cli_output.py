"""Tests for the plain-text summary and GitHub annotations of check."""

from nipoppy_pipeline_tools import report_text
from nipoppy_pipeline_tools.findings import (
    Finding,
    PipelineReport,
    Report,
    Severity,
    Tier,
    TierResult,
    TierStatus,
)

PETPREP = "pipelines/processing/petprep-0.0.10"
QSIPREP = "pipelines/processing/qsiprep-1.0.1"


def make_report() -> Report:
    failure = Finding(
        "simulation/variables",
        "[[NO_SUBMM_RECON]] is left in the descriptor of step default.",
        file="descriptor.json",
        severity=Severity.ERROR,
        blocking=True,
    )
    warning = Finding(
        "static/convention/unreferenced-files",
        "invocation_gpu.json isn't used by config.json or the step files.",
        file="invocation_gpu.json",
        severity=Severity.WARNING,
    )
    info = Finding("simulation/command-diff", "+ --level full", severity=Severity.INFO)
    exempted = Finding(
        "static/safety/image-registry",
        "Image from an unlisted registry.",
        severity=Severity.ERROR,
        exempted=True,
    )

    def pipeline(path, findings):
        blocking = any(f.blocking for f in findings)
        status = TierStatus.FAILED if blocking else TierStatus.PASSED
        return PipelineReport(
            path=path,
            pipeline_type="processing",
            pipeline_name=path.rsplit("/", 1)[1].split("-")[0],
            pipeline_version="1",
            files={},
            tiers={"simulation": TierResult(Tier.SIMULATION, status, findings)},
        )

    return Report(
        tool_version="0",
        nipoppy_version="0",
        tiers_requested=["simulation"],
        pipelines=[
            pipeline(PETPREP, [failure]),
            pipeline(QSIPREP, [warning, info, exempted]),
        ],
    )


def test_text_summary():
    assert report_text.text_summary(make_report()).splitlines() == [
        "Checked 2 pipelines: 1 failed.",
        "Failures:",
        f"  {PETPREP}/descriptor.json: simulation/variables: "
        "[[NO_SUBMM_RECON]] is left in the descriptor of step default.",
        "Warnings:",
        f"  {QSIPREP}/invocation_gpu.json: static/convention/unreferenced-files: "
        "invocation_gpu.json isn't used by config.json or the step files.",
    ]


def test_annotations():
    assert report_text.annotation_lines(make_report()) == [
        f"::error file={PETPREP}/descriptor.json,title=simulation/variables::"
        "[[NO_SUBMM_RECON]] is left in the descriptor of step default.",
        f"::warning file={QSIPREP}/invocation_gpu.json,"
        "title=static/convention/unreferenced-files::"
        "invocation_gpu.json isn't used by config.json or the step files.",
    ]


def test_annotation_without_file_points_at_config():
    report = make_report()
    report.pipelines[0].tiers["simulation"].findings[0].file = None
    [line, _] = report_text.annotation_lines(report)
    assert line.startswith(f"::error file={PETPREP}/config.json,")


def test_annotation_escaping():
    assert report_text.escape("100%\nnext") == "100%25%0Anext"
    assert report_text.escape("a:b,c", is_property=True) == "a%3Ab%2Cc"
