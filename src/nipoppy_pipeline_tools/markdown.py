"""Markdown summary of a report, for PR comments and job summaries."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nipoppy_pipeline_tools.findings import (
    TIER_ORDER,
    Finding,
    PipelineReport,
    TierResult,
    TierStatus,
)
from nipoppy_pipeline_tools.registry import parse_image

if TYPE_CHECKING:
    from nipoppy_pipeline_tools.findings import Report

# GitHub rejects comments over 65,536 characters; stay below with some margin.
MAX_CHARS = 60_000
MAX_TABLE_ROWS = 100
# Above this many pipelines, the table and summaries leave out those that
# passed with no warnings.
FULL_TABLE_MAX_ROWS = 10
MAX_MESSAGE_CHARS = 500
MAX_CELL_CHARS = 120
MAX_TREE_LINES = 300
# Space kept for truncation notes.
_RESERVE = 1_000
# A dataset as the end-to-end tier records it, e.g. openneuro:ds000114@1.0.2.
_OPENNEURO = re.compile(r"openneuro:(ds\d+)@([A-Za-z0-9.+-]+)")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")

_STATUS_LABELS = {
    TierStatus.PASSED: "passed",
    TierStatus.FAILED: "**failed**",
    TierStatus.SKIPPED: "skipped",
}


def render_markdown(
    report: Report,
    max_chars: int = MAX_CHARS,
    title: str = "Pipeline checks",
    missing: Sequence[str] = (),
    link: str | None = None,
    show_tiers: bool = True,
) -> str:
    """Return the Markdown summary of ``report``, at most ``max_chars`` long.

    ``missing`` lists pipelines that have no result in the report; they count
    as failed. ``link`` is a URL shown under the heading, e.g. the CI run.
    ``show_tiers`` adds the requested tiers to the provenance line.

    Sections are written in priority order (table, failures, warnings,
    details); each one gets what the earlier ones left, and is cut with a note
    when it doesn't fit.
    """
    shown = _shown_pipelines(report, missing)
    head = _heading(report, title, missing, link, show_tiers) + _table(
        report, shown, missing
    )
    remaining = max_chars - len(head) - _RESERVE
    parts = [head]
    sections = (
        (
            "Failures",
            [_finding_line(b, f) for b, f in _findings(report, blocking=True)],
        ),
        (
            "Warnings",
            [_finding_line(b, f) for b, f in _findings(report, blocking=False)],
        ),
        ("Report summary", _pipeline_summaries(shown)),
    )
    for title, items in sections:
        if not items:
            continue
        text, used = _fit(title, items, remaining)
        remaining -= used
        parts.append(text)
    return "".join(parts)[:max_chars].rstrip() + "\n"


def merge_reports(reports: Sequence[Report]) -> Report:
    """Return one report with the pipelines of all ``reports``.

    Provenance (versions, commit) comes from the first report; tiers and
    warnings are combined.
    """
    if not reports:
        raise ValueError("No reports to merge.")
    first = reports[0]
    return replace(
        first,
        tiers_requested=list(
            dict.fromkeys(t for r in reports for t in r.tiers_requested)
        ),
        warnings=list(dict.fromkeys(w for r in reports for w in r.warnings)),
        pipelines=[b for r in reports for b in r.pipelines],
    )


def _heading(
    report: Report,
    title: str,
    missing: Sequence[str],
    link: str | None,
    show_tiers: bool,
) -> str:
    failed = report.blocking or bool(missing)
    verdict = "checks failed" if failed else "all checks passed"
    commit = f"`{report.git_commit[:10]}`" if report.git_commit else "unknown"
    if report.git_dirty:
        commit += " (uncommitted changes)"
    lines = [f"## {title}: {verdict}", ""]
    if link:
        lines += [f"[Workflow run]({link})", ""]
    provenance = (
        f"nipoppy-pipeline-tools {report.tool_version}, "
        f"Nipoppy {report.nipoppy_version}, commit {commit}"
    )
    if show_tiers:
        provenance += f", tiers: {', '.join(report.tiers_requested)}"
    lines += [provenance, ""]
    lines.extend(f"> {_inline(w, MAX_MESSAGE_CHARS)}" for w in report.warnings)
    if report.warnings:
        lines.append("")
    return "\n".join(lines) + "\n"


def _shown_pipelines(report: Report, missing: Sequence[str]) -> list[PipelineReport]:
    """Return the pipelines to show: all of them, unless there are many.

    Above FULL_TABLE_MAX_ROWS, only pipelines with failures or warnings.
    """
    if len(report.pipelines) + len(missing) <= FULL_TABLE_MAX_ROWS:
        return list(report.pipelines)
    noted = {
        id(bundle)
        for bundle, finding in report.all_findings()
        if finding.blocking or finding.is_warning
    }
    return [b for b in report.pipelines if b.blocking or id(b) in noted]


def _table(
    report: Report, shown: Sequence[PipelineReport], missing: Sequence[str] = ()
) -> str:
    if not report.pipelines and not missing:
        return "No pipelines were checked.\n"
    hidden = len(report.pipelines) - len(shown)
    hidden_note = (
        f"{hidden} other pipelines passed with no warnings.\n" if hidden else ""
    )
    if not shown and not missing:
        return hidden_note
    tiers = (
        [
            t.value
            for t in TIER_ORDER
            if any(t.value in b.tiers for b in report.pipelines)
        ]
        or list(report.tiers_requested)
        or ["result"]
    )
    rows = ["| Bundle | " + " | ".join(tiers) + " |"]
    rows.append("| --- |" + " --- |" * len(tiers))
    for bundle in shown[:MAX_TABLE_ROWS]:
        cells = [_status(bundle.tiers.get(t)) for t in tiers]
        rows.append(f"| `{_cell(bundle.path)}` | " + " | ".join(cells) + " |")
    for path in missing[: max(0, MAX_TABLE_ROWS - len(shown))]:
        cells = [f"{_STATUS_LABELS[TierStatus.FAILED]}: no report"] * len(tiers)
        rows.append(f"| `{_cell(path)}` | " + " | ".join(cells) + " |")
    text = "\n".join(rows) + "\n"
    if missing:
        text += (
            "\nNo report means the job failed, timed out or was cancelled before "
            "writing one. See the job's log.\n"
        )
    omitted = len(shown) + len(missing) - MAX_TABLE_ROWS
    if omitted > 0:
        text += f"\n{omitted} more pipelines are not shown. See the JSON report.\n"
    if hidden_note:
        text += "\n" + hidden_note
    return text


def _status(result: TierResult | None) -> str:
    if result is None:
        return "-"
    label = _STATUS_LABELS[result.status]
    if result.status == TierStatus.FAILED:
        count = sum(f.blocking for f in result.findings)
        return f"{label} ({count})"
    if result.status == TierStatus.SKIPPED and result.skipped_reason:
        return f"{label}: {_cell(result.skipped_reason)}"
    return label


def _findings(report: Report, blocking: bool) -> list[tuple[PipelineReport, Finding]]:
    return [
        (bundle, finding)
        for bundle, finding in report.all_findings()
        if (finding.blocking if blocking else finding.is_warning)
    ]


def _finding_line(bundle: PipelineReport, finding: Finding) -> str:
    where = bundle.path + (f"/{finding.file}" if finding.file else "")
    first, _, rest = finding.message.strip().partition("\n")
    line = f"- `{finding.check_id}` in `{_cell(where)}`: "
    line += _inline(first, MAX_MESSAGE_CHARS) + "\n"
    if rest.strip():
        # Lists and other long text go in a collapsed block under the item.
        count = len(rest.strip().splitlines())
        body = rest.strip()[: MAX_MESSAGE_CHARS * 4]
        block = _details_block(f"Show {count} more line(s)", _fence(body))
        line += "".join(f"  {x}" if x.strip() else x for x in block.splitlines(True))
    return line


def _pipeline_summaries(pipelines: Sequence[PipelineReport]) -> list[str]:
    """Return one block per pipeline with tier outputs, under its own heading."""
    blocks = []
    for bundle in pipelines:
        parts = []
        for result in bundle.tiers.values():
            diff = result.extras.get("command_diff")
            if diff:
                parts.append(_diff_part(diff, result.extras.get("reference_path")))
            if result.extras.get("steps"):
                parts.append(_steps_part(result.extras))
            if result.extras.get("output_files"):
                parts.append(_output_files_part(result.extras))
            parts.extend(
                _details_block(f"End of <code>{_inline(path)}</code>", _fence(text))
                for path, text in result.extras.get("log_excerpts", {}).items()
            )
        if parts:
            blocks.append(f"#### `{_cell(bundle.path)}`\n\n" + "\n".join(parts) + "\n")
    return blocks


def _diff_part(diff: dict[str, str], reference: str | None) -> str:
    body = "\n".join(f"# {step}\n{text}" for step, text in diff.items())
    against = f" against `{_cell(reference)}`" if reference else ""
    return f"Command diff{against}:\n\n" + _fence(body, "diff")


def _steps_part(extras: dict[str, Any]) -> str:
    lines = []
    for key in ("dataset", "participant_id", "session_id", "image_digest"):
        if extras.get(key):
            value = f"`{_cell(str(extras[key]))}`"
            if key == "dataset":
                value = _dataset_link(str(extras[key]), value)
            elif key == "image_digest":
                value = _image_link(str(extras[key]), extras.get("image"), value)
            lines.append(f"- {key}: {value}")
    lines += ["", "| Step | Exit code | Runtime (s) | Peak memory (MB) |"]
    lines.append("| --- | --- | --- | --- |")
    for step, run in extras["steps"].items():
        keys = ("exit_code", "runtime_seconds", "peak_memory_mb")
        cells = [_number(run.get(k)) for k in keys]
        lines.append(f"| `{_cell(step)}` | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def _output_files_part(extras: dict[str, Any]) -> str:
    """Return a collapsed tree of ``extras["output_files"]``."""
    files = extras["output_files"]
    lines = _tree(files)
    if len(lines) > MAX_TREE_LINES:
        more = len(lines) - MAX_TREE_LINES
        lines = lines[:MAX_TREE_LINES]
        lines.append(f"... {more} more line(s); see output_files in the JSON report")
    summary = f"Output files ({len(files)})"
    if extras.get("output_dir"):
        summary += f" in <code>{_inline(extras['output_dir'])}</code>"
    return _details_block(summary, _fence("\n".join(lines)))


def _tree(paths: list[str]) -> list[str]:
    """Return ``paths`` as an indented tree, with each directory once."""
    lines: list[str] = []
    previous: list[str] = []
    for path in sorted(paths, key=lambda p: p.split("/")):
        *dirs, name = path.split("/")
        same = 0
        while same < min(len(dirs), len(previous)) and dirs[same] == previous[same]:
            same += 1
        lines += [f"{'  ' * depth}{dirs[depth]}/" for depth in range(same, len(dirs))]
        lines.append("  " * len(dirs) + name)
        previous = dirs
    return lines


def _dataset_link(dataset: str, text: str) -> str:
    """Return ``text`` linked to the dataset's OpenNeuro page, if it has one."""
    match = _OPENNEURO.fullmatch(dataset)
    if not match:
        return text
    dataset_id, version = match.groups()
    return f"[{text}](https://openneuro.org/datasets/{dataset_id}/versions/{version})"


def _image_link(digest: str, image: str | None, text: str) -> str:
    """Return ``text`` linked to the Docker Hub page of image ``digest``.

    The page of the digest needs the tag of ``image``; without one, link to the
    repository. Images from other registries aren't linked.
    """
    pinned = parse_image(digest)
    if pinned is None or pinned.registry != "docker.io":
        return text
    if not _DIGEST.fullmatch(pinned.reference):
        return text
    tagged = parse_image(image) if image else None
    if tagged and tagged.name == pinned.name and _TAG.fullmatch(tagged.reference):
        url = (
            f"https://hub.docker.com/layers/{pinned.repository}/{tagged.reference}"
            f"/images/{pinned.reference.replace(':', '-')}"
        )
    else:
        owner, _, name = pinned.repository.partition("/")
        # Official images are at /_/NAME, not /r/library/NAME.
        page = f"_/{name}" if owner == "library" else f"r/{pinned.repository}"
        url = f"https://hub.docker.com/{page}"
    return f"[{text}]({url})"


def _details_block(summary: str, body: str) -> str:
    return f"<details>\n<summary>{summary}</summary>\n\n{body}\n</details>\n\n"


def _fit(title: str, items: list[str], budget: int) -> tuple[str, int]:
    """Return a titled section with as many ``items`` as fit in ``budget``."""
    header = f"\n### {title}\n\n"
    text, used = header, len(header)
    for index, item in enumerate(items):
        note = f"\n{len(items) - index} more not shown. See the JSON report.\n"
        if used + len(item) + len(note) > budget:
            return text + note, used + len(note)
        text += item
        used += len(item)
    return text, used


def _fence(text: str, language: str = "") -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}\n"


def _number(value: Any) -> str:
    if value is None:
        return "-"
    return f"{value:g}" if isinstance(value, float) else str(value)


def _inline(text: str, limit: int | None = None) -> str:
    """Return ``text`` on one line, cut at ``limit`` and with HTML escaped."""
    text = " ".join(str(text).split())
    if limit and len(text) > limit:
        text = text[: limit - 3] + "..."
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _cell(text: str) -> str:
    """Return ``text`` safe inside a table cell or an inline code span."""
    return _inline(text, MAX_CELL_CHARS).replace("|", "\\|").replace("`", "'")
