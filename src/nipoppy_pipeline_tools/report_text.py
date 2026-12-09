"""Plain-text and GitHub Actions annotation output of a report."""

from __future__ import annotations

from collections.abc import Iterator

from nipoppy_pipeline_tools.bundle import CONFIG_FILENAME
from nipoppy_pipeline_tools.findings import Finding, Report


def _located(report: Report) -> Iterator[tuple[str, Finding]]:
    """Yield the path of each finding's file (or pipeline) and the finding."""
    for pipeline, finding in report.all_findings():
        path = pipeline.path
        if finding.file:
            path = f"{path}/{finding.file}"
        yield path, finding


def blocking_lines(report: Report) -> list[str]:
    """Return a line per blocking finding: ``  <path>: <check id>: <message>``."""
    return [
        f"  {path}: {finding.check_id}: {finding.message}"
        for path, finding in _located(report)
        if finding.blocking
    ]


def _warning_lines(report: Report) -> list[str]:
    return [
        f"  {path}: {finding.check_id}: {finding.message}"
        for path, finding in _located(report)
        if finding.is_warning
    ]


def text_summary(report: Report) -> str:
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
        ("Failures:", blocking_lines(report)),
        ("Warnings:", _warning_lines(report)),
    ):
        if items:
            lines += [title, *items]
    return "\n".join(lines)


def annotation_lines(report: Report) -> list[str]:
    """Return GitHub Actions error and warning commands for ``report``'s findings.

    Failures become errors and other warnings become warnings; each points at
    the finding's file, or the pipeline's config.json if it has none.
    """
    lines = []
    for path, finding in _located(report):
        if finding.blocking:
            level = "error"
        elif finding.is_warning:
            level = "warning"
        else:
            continue
        if not finding.file:
            path = f"{path}/{CONFIG_FILENAME}"
        properties = f"file={escape(path, True)},title={escape(finding.check_id, True)}"
        lines.append(f"::{level} {properties}::{escape(finding.message)}")
    return lines


def escape(text: str, is_property: bool = False) -> str:
    """Escape ``text`` for a GitHub Actions workflow command."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if is_property:
        text = text.replace(":", "%3A").replace(",", "%2C")
    return text
