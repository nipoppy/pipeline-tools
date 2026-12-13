"""Tests for the Markdown report and the --markdown and --changed-since options."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from helpers import git

from nipoppy_pipeline_tools import markdown
from nipoppy_pipeline_tools.cli import main
from nipoppy_pipeline_tools.findings import (
    Finding,
    PipelineReport,
    Report,
    Severity,
    Tier,
    TierResult,
    TierStatus,
)
from nipoppy_pipeline_tools.markdown import MAX_CHARS, merge_reports, render_markdown
from nipoppy_pipeline_tools.tiers import base, runner

BUNDLE = "pipelines/processing/tool-1.0.0"


def finding(check_id="static/nipoppy/config", message="bad", blocking=True, **fields):
    return Finding(
        check_id,
        message,
        severity=Severity.ERROR if blocking else Severity.WARNING,
        blocking=blocking,
        **fields,
    )


def make_report(bundles=None) -> Report:
    return Report(
        tool_version="1.2.3",
        nipoppy_version="4.5.6",
        tiers_requested=["static", "simulation"],
        git_commit="0123456789abcdef",
        git_dirty=False,
        pipelines=bundles or [],
    )


def make_bundle_report(path=BUNDLE, **tiers) -> PipelineReport:
    return PipelineReport(
        path=path,
        pipeline_type="processing",
        pipeline_name="tool",
        pipeline_version="1.0.0",
        files={},
        tiers=tiers,
    )


def tier_result(tier, status, findings=(), **fields) -> TierResult:
    return TierResult(tier=tier, status=status, findings=list(findings), **fields)


class TestRenderMarkdown:
    def test_provenance(self):
        report = make_report()
        report.git_dirty = True
        text = report.to_markdown()
        for expected in ("1.2.3", "4.5.6", "`0123456789`", "uncommitted changes"):
            assert expected in text
        assert "No pipelines were checked" in text

    def test_statuses_and_skip_reasons(self):
        bundle = make_bundle_report(
            static=tier_result(
                Tier.STATIC, TierStatus.FAILED, [finding(file="config.json")]
            ),
            simulation=tier_result(
                Tier.SIMULATION, TierStatus.SKIPPED, skipped_reason="no variables"
            ),
        )
        text = make_report([bundle]).to_markdown()
        assert f"| `{BUNDLE}` | **failed** (1) | skipped: no variables |" in text
        assert "checks failed" in text.splitlines()[0]

    def test_passed(self):
        bundle = make_bundle_report(static=tier_result(Tier.STATIC, TierStatus.PASSED))
        text = make_report([bundle]).to_markdown()
        assert "| passed |" in text
        assert "all checks passed" in text
        assert "### " not in text

    def test_blocking_findings_then_warnings(self):
        findings = [
            finding(message="broken", file="config.json"),
            finding("static/convention/x", "style", blocking=False),
            finding("static/convention/y", "old", blocking=False, exempted=True),
        ]
        bundle = make_bundle_report(
            static=tier_result(Tier.STATIC, TierStatus.FAILED, findings)
        )
        text = make_report([bundle]).to_markdown()
        blocking = text.index("### Failures")
        warnings = text.index("### Warnings")
        assert blocking < text.index("broken") < warnings < text.index("style")
        assert f"{BUNDLE}/config.json" in text
        assert "static/convention/y" not in text

    def test_info_findings_arent_warnings(self):
        info = Finding("simulation/command-diff", "changed", severity=Severity.INFO)
        bundle = make_bundle_report(
            simulation=tier_result(Tier.SIMULATION, TierStatus.PASSED, [info])
        )
        text = make_report([bundle]).to_markdown()
        assert "### Warnings" not in text
        assert "simulation/command-diff" not in text

    def test_first_line_is_escaped_and_rest_fenced(self):
        message = "a <b>\n<script>\nc"
        bundle = make_bundle_report(
            static=tier_result(
                Tier.STATIC, TierStatus.FAILED, [finding(message=message)]
            )
        )
        text = make_report([bundle]).to_markdown()
        assert "`: a &lt;b&gt;\n" in text
        assert "  ```\n  <script>\n  c\n  ```\n" in text

    def test_report_summary_per_pipeline(self):
        bundle = make_bundle_report(
            simulation=tier_result(
                Tier.SIMULATION,
                TierStatus.PASSED,
                extras={
                    "reference_path": "pipelines/processing/tool-0.9.0",
                    "command_diff": {"run": "+--flag\n~--x ```"},
                },
            ),
            **{
                "end-to-end": tier_result(
                    Tier.END_TO_END,
                    TierStatus.PASSED,
                    extras={
                        "dataset": "openneuro:ds000114@1.0.2",
                        "image": "docker://nipreps/mriqc:24.0.2",
                        "image_digest": f"docker.io/nipreps/mriqc@sha256:{'a' * 64}",
                        "steps": {"run": {"exit_code": 0, "runtime_seconds": 12.5}},
                    },
                )
            },
        )
        text = make_report([bundle]).to_markdown()
        assert "<details>" not in text
        assert "### Report summary" in text
        assert text.count(f"#### `{BUNDLE}`") == 1
        assert "Command diff against `pipelines/processing/tool-0.9.0`:" in text
        assert "+--flag" in text
        assert "````diff" in text  # fence longer than the backticks inside
        assert "| `run` | 0 | 12.5 | - |" in text
        assert (
            "- dataset: [`openneuro:ds000114@1.0.2`]"
            "(https://openneuro.org/datasets/ds000114/versions/1.0.2)"
        ) in text
        assert (
            "(https://hub.docker.com/layers/nipreps/mriqc/24.0.2/images/sha256-"
            + "a" * 64
            + ")"
        ) in text

    @pytest.mark.parametrize(
        ("image", "digest", "url"),
        [
            # No tag: the repository page.
            (None, "docker.io/nipreps/mriqc", "https://hub.docker.com/r/nipreps/mriqc"),
            (None, "docker.io/library/ubuntu", "https://hub.docker.com/_/ubuntu"),
            # A tag of another repository isn't used.
            (
                "docker://nipreps/fmriprep:1",
                "docker.io/nipreps/mriqc",
                "https://hub.docker.com/r/nipreps/mriqc",
            ),
            # Other registries aren't linked.
            ("docker://ghcr.io/org/tool:1", "ghcr.io/org/tool", None),
        ],
    )
    def test_image_digest_link(self, image, digest, url):
        extras = {
            "image_digest": f"{digest}@sha256:{'b' * 64}",
            "steps": {"run": {"exit_code": 0}},
        }
        if image:
            extras["image"] = image
        result = tier_result(Tier.END_TO_END, TierStatus.PASSED, extras=extras)
        bundle = make_bundle_report(**{"end-to-end": result})
        text = make_report([bundle]).to_markdown()
        if url:
            assert f"]({url})" in text
        else:
            assert "](https://hub.docker.com" not in text
            assert f"- image_digest: `{digest}@sha256:" in text

    def test_truncation_keeps_head_and_stays_under_limit(self):
        findings = [finding(message="m" * 400, file=f"f{i}") for i in range(500)]
        bundles = [
            make_bundle_report(
                f"pipelines/processing/tool-{i}",
                static=tier_result(Tier.STATIC, TierStatus.FAILED, findings[:5]),
                simulation=tier_result(
                    Tier.SIMULATION,
                    TierStatus.PASSED,
                    extras={"command_diff": {"s": "+x" * 5000}},
                ),
            )
            for i in range(300)
        ]
        bundles[0].tiers["static"].findings = findings
        text = make_report(bundles).to_markdown()
        assert len(text) <= MAX_CHARS < 65_536
        assert "more pipelines are not shown" in text
        assert "more not shown" in text
        assert "### Failures" in text

    def test_many_pipelines_show_only_those_with_findings(self):
        bundles = [
            make_bundle_report(
                f"pipelines/processing/tool-{i}",
                static=tier_result(Tier.STATIC, TierStatus.PASSED),
            )
            for i in range(12)
        ]
        bundles[3].tiers["static"] = tier_result(
            Tier.STATIC, TierStatus.FAILED, [finding()]
        )
        bundles[7].tiers["static"] = tier_result(
            Tier.STATIC, TierStatus.PASSED, [finding(blocking=False)]
        )
        text = make_report(bundles).to_markdown()
        assert "`pipelines/processing/tool-3`" in text
        assert "`pipelines/processing/tool-7`" in text
        assert "`pipelines/processing/tool-0`" not in text
        assert "10 other pipelines passed with no warnings." in text

    def test_many_passed_pipelines_have_no_table(self):
        bundles = [
            make_bundle_report(
                f"pipelines/processing/tool-{i}",
                static=tier_result(Tier.STATIC, TierStatus.PASSED),
            )
            for i in range(12)
        ]
        text = make_report(bundles).to_markdown()
        assert "| Bundle |" not in text
        assert "12 other pipelines passed with no warnings." in text

    def test_few_pipelines_are_all_shown(self):
        bundles = [
            make_bundle_report(
                f"pipelines/processing/tool-{i}",
                static=tier_result(Tier.STATIC, TierStatus.PASSED),
            )
            for i in range(3)
        ]
        text = make_report(bundles).to_markdown()
        assert all(f"`pipelines/processing/tool-{i}`" in text for i in range(3))
        assert "other pipelines passed" not in text

    def test_log_excerpts_are_shown(self):
        bundle = make_bundle_report(
            BUNDLE,
            **{
                "end-to-end": tier_result(
                    Tier.END_TO_END,
                    TierStatus.FAILED,
                    [finding("end-to-end/run")],
                    extras={"log_excerpts": {"logs/default.log": "KeyError: 'TR'"}},
                )
            },
        )
        text = make_report([bundle]).to_markdown()
        assert "<summary>End of <code>logs/default.log</code></summary>" in text
        assert "```\nKeyError: 'TR'\n```" in text

    def test_output_files_are_a_tree(self):
        files = [
            "sub-01/anat/b.nii.gz",
            "dataset_description.json",
            "sub-01/anat/a.json",
        ]
        bundle = make_bundle_report(
            BUNDLE,
            **{
                "end-to-end": tier_result(
                    Tier.END_TO_END,
                    TierStatus.PASSED,
                    extras={
                        "output_dir": "derivatives/tool/1.0.0/output",
                        "output_files": files,
                    },
                )
            },
        )
        text = make_report([bundle]).to_markdown()
        assert (
            "<summary>Output files (3) in "
            "<code>derivatives/tool/1.0.0/output</code></summary>"
        ) in text
        tree = "dataset_description.json\nsub-01/\n  anat/\n    a.json\n    b.nii.gz\n"
        assert tree in text

    def test_output_tree_is_cut(self, monkeypatch):
        monkeypatch.setattr(markdown, "MAX_TREE_LINES", 2)
        extras = {"output_files": ["a", "b", "c", "d"]}
        assert markdown._output_files_part(extras).count("\n") < 12
        assert "2 more line(s)" in markdown._output_files_part(extras)

    def test_small_limit_cuts_hard(self):
        bundle = make_bundle_report(
            static=tier_result(Tier.STATIC, TierStatus.FAILED, [finding()])
        )
        assert len(render_markdown(make_report([bundle]), max_chars=300)) <= 301


@pytest.fixture(autouse=True)
def no_checks(request, monkeypatch):
    """Run the CLI tests with an empty check registry; only the bundles matter."""
    if request.cls is not TestRenderMarkdown:
        monkeypatch.setattr(base, "REGISTRY", {})
        monkeypatch.setattr(runner, "load_tier", lambda tier: None)


@pytest.fixture
def repo(tmp_path) -> Path:
    """A git repo with two committed bundles."""
    root = tmp_path / "repo"
    for name in ("a", "b"):
        path = root / "pipelines" / "processing" / f"{name}-1.0.0"
        path.mkdir(parents=True)
        config = {"NAME": name, "VERSION": "1.0.0", "PIPELINE_TYPE": "processing"}
        (path / "config.json").write_text(json.dumps(config))
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


def check(repo: Path, *args):
    return CliRunner().invoke(
        main, ["check", "--repo-root", str(repo), *map(str, args)]
    )


def reported_paths(path: Path) -> list[str]:
    return [b.path for b in Report.read_json(path).pipelines]


class TestCheckMarkdown:
    def test_writes_markdown(self, repo, tmp_path):
        out = tmp_path / "out.md"
        result = check(repo, "--markdown", out)
        assert result.exit_code == 0, result.output
        text = out.read_text()
        assert "pipelines/processing/a-1.0.0" in text
        assert "pipelines/processing/b-1.0.0" in text


class TestChangedSince:
    def test_only_changed_bundles(self, repo, tmp_path):
        (repo / "pipelines/processing/b-1.0.0/new.json").write_text("{}")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "change b")
        report = tmp_path / "r.json"
        result = check(repo, "--changed-since", "HEAD~1", "--report", report)
        assert result.exit_code == 0, result.output
        assert reported_paths(report) == ["pipelines/processing/b-1.0.0"]

    def test_uncommitted_changes_count(self, repo, tmp_path):
        (repo / "pipelines/processing/a-1.0.0/new.json").write_text("{}")
        git(repo, "add", ".")
        report = tmp_path / "r.json"
        assert check(repo, "--changed-since", "HEAD", "--report", report).exit_code == 0
        assert reported_paths(report) == ["pipelines/processing/a-1.0.0"]

    def test_config_change_checks_every_pipeline(self, repo, tmp_path):
        (repo / ".nipoppy-pipeline-tools").mkdir(exist_ok=True)
        (repo / ".nipoppy-pipeline-tools" / "setup.yml").write_text(
            "e2e_defaults: {}\n"
        )
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "change setup")
        report = tmp_path / "r.json"
        result = check(repo, "--changed-since", "HEAD~1", "--report", report)
        assert result.exit_code == 0, result.output
        assert "checking every selected pipeline" in result.output
        assert reported_paths(report) == [
            "pipelines/processing/a-1.0.0",
            "pipelines/processing/b-1.0.0",
        ]

    def _commit_setup(self, repo, text, message):
        (repo / ".nipoppy-pipeline-tools").mkdir(exist_ok=True)
        (repo / ".nipoppy-pipeline-tools" / "setup.yml").write_text(text)
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", message)

    def test_setup_entry_change_checks_that_pipeline(self, repo, tmp_path):
        self._commit_setup(repo, "pipelines:\n  a: {}\n  b: {}\n", "add setup")
        self._commit_setup(
            repo,
            "# comment\npipelines:\n  a: {}\n  b:\n    variables: {X: y}\n",
            "change b",
        )
        report = tmp_path / "r.json"
        result = check(repo, "--changed-since", "HEAD~1", "--report", report)
        assert result.exit_code == 0, result.output
        assert reported_paths(report) == ["pipelines/processing/b-1.0.0"]

    @pytest.mark.parametrize(
        ("path", "text"),
        [
            ("update_history.json", '{"a": ["1.0.0"]}\n'),
            ("setup.yml", "communities: [3f2504e0-4f89-41d3-9a0c-0305e82c3301]\n"),
            ("setup.yml", "# only a comment\n"),
        ],
    )
    def test_config_change_for_no_pipeline(self, repo, tmp_path, path, text):
        (repo / ".nipoppy-pipeline-tools").mkdir(exist_ok=True)
        (repo / ".nipoppy-pipeline-tools" / path).write_text(text)
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "change config")
        report = tmp_path / "r.json"
        result = check(repo, "--changed-since", "HEAD~1", "--report", report)
        assert result.exit_code == 0, result.output
        assert reported_paths(report) == []

    def test_policy_change_checks_every_pipeline(self, repo, tmp_path):
        (repo / ".nipoppy-pipeline-tools").mkdir(exist_ok=True)
        (repo / ".nipoppy-pipeline-tools" / "policy.yml").write_text(
            "script_pipelines: [a]\n"
        )
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "change policy")
        report = tmp_path / "r.json"
        result = check(repo, "--changed-since", "HEAD~1", "--report", report)
        assert result.exit_code == 0, result.output
        assert "policy.yml changed" in result.output
        assert len(reported_paths(report)) == 2

    def test_no_changed_bundles_is_not_an_error(self, repo, tmp_path):
        (repo / "README.md").write_text("x")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "docs")
        report, markdown = tmp_path / "r.json", tmp_path / "r.md"
        result = check(
            repo,
            "--changed-since",
            "HEAD~1",
            "--report",
            report,
            "--markdown",
            markdown,
        )
        assert result.exit_code == 0, result.output
        assert "No pipelines changed" in result.output
        assert reported_paths(report) == []
        assert "No pipelines were checked" in markdown.read_text()

    @pytest.mark.parametrize("ref", ["no-such-ref", "--output=x"])
    def test_bad_ref_exits_2(self, repo, ref):
        assert check(repo, "--changed-since", ref).exit_code == 2

    def test_outside_git_repo_exits_2(self, tmp_path):
        path = tmp_path / "pipelines" / "processing" / "a-1.0.0"
        path.mkdir(parents=True)
        (path / "config.json").write_text("{}")
        assert check(tmp_path, "--changed-since", "HEAD").exit_code == 2


def e2e_report(path, status=TierStatus.PASSED, warnings=()) -> Report:
    report = make_report(
        [
            make_bundle_report(
                path, **{"end-to-end": tier_result(Tier.END_TO_END, status)}
            )
        ]
    )
    report.tiers_requested = ["end-to-end"]
    report.warnings = list(warnings)
    return report


class TestMergeAndRender:
    def test_merge_combines_pipelines_and_warnings(self):
        merged = merge_reports(
            [e2e_report("p/a", warnings=["w"]), e2e_report("p/b", warnings=["w", "v"])]
        )
        assert [b.path for b in merged.pipelines] == ["p/a", "p/b"]
        assert merged.warnings == ["w", "v"]
        assert merged.tiers_requested == ["end-to-end"]

    def test_merge_needs_a_report(self):
        with pytest.raises(ValueError):
            merge_reports([])

    def test_title_link_and_missing(self):
        text = render_markdown(
            e2e_report("p/a"),
            title="End-to-end",
            missing=["p/b"],
            link="https://example.org/run",
        )
        assert text.startswith("## End-to-end: checks failed\n")
        assert "[Workflow run](https://example.org/run)" in text
        assert "| `p/a` | passed |" in text
        assert "| `p/b` | **failed**: no report |" in text
        assert "before writing one" in text

    def test_passed_without_missing(self):
        text = render_markdown(e2e_report("p/a"), title="End-to-end")
        assert text.startswith("## End-to-end: all checks passed\n")
        assert "no report" not in text

    def test_multiline_message_is_collapsed(self):
        bundle = make_bundle_report(
            static=tier_result(
                Tier.STATIC,
                TierStatus.PASSED,
                [finding(message="2 files:\na.txt\nb.txt", blocking=False)],
            )
        )
        text = make_report([bundle]).to_markdown()
        assert (
            "`: 2 files:\n  <details>\n  <summary>Show 2 more line(s)</summary>" in text
        )
        assert "  a.txt\n  b.txt\n" in text
        assert not any(line.endswith(" ") for line in text.splitlines())

    def test_hide_tiers(self):
        report = make_report()
        assert "tiers:" in render_markdown(report)
        assert "tiers:" not in render_markdown(report, show_tiers=False)


def render(*args):
    return CliRunner().invoke(main, ["render-report", *map(str, args)])


class TestRenderReportCommand:
    def test_merges_reports(self, tmp_path):
        paths = []
        for name, status in (("a", TierStatus.PASSED), ("b", TierStatus.FAILED)):
            path = tmp_path / f"{name}.json"
            e2e_report(f"p/{name}", status).write_json(path)
            paths.append(path)
        out = tmp_path / "out.md"
        result = render(*paths, "--title", "End-to-end", "--output", out)
        assert result.exit_code == 0, result.output
        text = out.read_text()
        assert text.startswith("## End-to-end: checks failed")
        assert "| `p/a` | passed |" in text and "| `p/b` | **failed** (0) |" in text

    def test_only_missing(self):
        result = render("--missing", "p/a")
        assert result.exit_code == 0, result.output
        assert "| `p/a` | **failed**: no report |" in result.output

    def test_nothing_given_exits_2(self):
        assert render().exit_code == 2

    def test_unreadable_report_exits_2(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text("{}")
        assert render(path).exit_code == 2
