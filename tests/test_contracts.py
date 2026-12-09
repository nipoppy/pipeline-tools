"""Tests for the contracts: policy, runner, formats and CLI."""

import importlib
import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from helpers import git
from pydantic import ValidationError

from nipoppy_pipeline_tools.bundle import (
    Bundle,
    bundle_files,
    discover_bundles,
    relative_path,
    resolve_reference,
)
from nipoppy_pipeline_tools.catalog import (
    CHECK_CATALOG,
    OVERRIDABLE_CHECK_IDS,
    SAFETY_CHECK_IDS,
)
from nipoppy_pipeline_tools.cli import main
from nipoppy_pipeline_tools.config import (
    ChecksConfig,
    Exemption,
    Policy,
    Setup,
    load_config,
)
from nipoppy_pipeline_tools.findings import (
    CRASH_CHECK_ID,
    Finding,
    PipelineReport,
    Report,
    Severity,
    Tier,
    TierStatus,
)
from nipoppy_pipeline_tools.images import is_allowed, normalize_image
from nipoppy_pipeline_tools.schemas import ZenodoIdEntry, ZenodoIds
from nipoppy_pipeline_tools.schemas.versioning import require_major_version
from nipoppy_pipeline_tools.tiers import base, runner
from nipoppy_pipeline_tools.tiers.base import CheckContext, SkipTier, register_check
from nipoppy_pipeline_tools.tiers.runner import TIER_MODULES, apply_policy, run_tier

EXAMPLES = Path(__file__).parents[1] / "examples" / ".nipoppy-pipeline-tools"


BUNDLE_PATH = "pipelines/processing/tool-1.0.0"


def make_bundle(root: Path, name="tool", version="1.0.0", config=None) -> Bundle:
    path = root / "pipelines" / "processing" / f"{name}-{version}"
    path.mkdir(parents=True)
    if config is None:
        config = json.dumps(
            {"NAME": name, "VERSION": version, "PIPELINE_TYPE": "processing"}
        )
    (path / "config.json").write_text(config)
    return Bundle.from_dir(path)


@pytest.fixture
def bundle(tmp_path) -> Bundle:
    return make_bundle(tmp_path)


@pytest.fixture
def registry(monkeypatch) -> dict:
    """Give each test an empty check registry that tier imports can't fill."""
    empty: dict = {}
    monkeypatch.setattr(base, "REGISTRY", empty)
    monkeypatch.setattr(runner, "load_tier", lambda tier: None)
    return empty


def register_safety_checks(unsafe: str | None = None) -> None:
    """Register every safety check; ``unsafe`` reports a finding."""
    for check_id in sorted(SAFETY_CHECK_IDS):

        def check(bundle, ctx, check_id=check_id):
            if check_id == unsafe:
                return [Finding(check_id, "unsafe", subject="x")]
            return []

        register_check(check_id)(check)


def context(root, **policy) -> CheckContext:
    return CheckContext(repo_root=root, config=ChecksConfig(policy=Policy(**policy)))


OPENNEURO = {"type": "openneuro", "dataset_id": "ds1", "dataset_version": "1"}


class TestExemptions:
    @pytest.mark.parametrize(
        "fields",
        [
            {"check_id": "static/nipoppy/config"},
            {"subject": ""},
            {"reason": ""},
            {"bundle": "/abs/path"},
            {"bundle": "../outside"},
        ],
    )
    def test_invalid_exemptions(self, fields):
        base = {
            "check_id": "static/safety/image-registry",
            "pipeline": "b",
            "subject": "s",
            "reason": "r",
        }
        with pytest.raises(ValidationError):
            Exemption(**{**base, **fields})

    def test_exemption_pipeline_is_normalized(self):
        exemption = Exemption(
            check_id="static/safety/image-registry",
            pipeline=f"./{BUNDLE_PATH}/",
            subject="s",
            reason="r",
        )
        assert exemption.pipeline == BUNDLE_PATH


class TestPolicy:
    @pytest.mark.parametrize(
        "check_id,severity,fail_on_warning,blocking",
        [
            ("static/nipoppy/config", Severity.ERROR, False, True),
            ("static/convention/no-bind-flag", Severity.WARNING, False, False),
            ("static/convention/no-bind-flag", Severity.WARNING, True, True),
            ("simulation/command-diff", Severity.INFO, True, False),
        ],
    )
    def test_policy_severity(
        self, bundle, tmp_path, check_id, severity, fail_on_warning, blocking
    ):
        finding = Finding(check_id, "m", severity=severity)
        apply_policy(
            [finding], bundle, context(tmp_path, fail_on_warning=fail_on_warning)
        )
        assert finding.blocking is blocking

    def test_policy_exemption_matches_subject_exactly(self, bundle, tmp_path):
        ctx = context(
            tmp_path,
            exemptions=[
                Exemption(
                    check_id="static/safety/image-registry",
                    pipeline=BUNDLE_PATH,
                    subject="ghcr.io/example/tool",
                    reason="r",
                )
            ],
        )
        exact = Finding(
            "static/safety/image-registry",
            "m",
            subject="ghcr.io/example/tool",
            severity=Severity.ERROR,
        )
        other = Finding(
            "static/safety/image-registry",
            "m",
            subject="ghcr.io/example/tool-evil",
            severity=Severity.ERROR,
        )
        apply_policy([exact, other], bundle, ctx)
        assert (exact.exempted, exact.blocking) == (True, False)
        assert (other.exempted, other.blocking) == (False, True)

    def test_policy_override_applies_to_conventions_only(self, bundle, tmp_path):
        ctx = context(
            tmp_path, severity_overrides={"static/convention/no-bind-flag": "error"}
        )
        finding = Finding(
            "static/convention/no-bind-flag", "m", severity=Severity.WARNING
        )
        apply_policy([finding], bundle, ctx)
        assert finding.blocking

    def test_crash_always_blocks(self, bundle, tmp_path):
        finding = Finding(CRASH_CHECK_ID, "boom", severity=Severity.INFO)
        apply_policy([finding], bundle, context(tmp_path))
        assert finding.blocking

    def test_policy_sets_match_catalog(self):
        assert OVERRIDABLE_CHECK_IDS and SAFETY_CHECK_IDS
        assert all(i.startswith("static/convention/") for i in OVERRIDABLE_CHECK_IDS)
        assert all(i.startswith("static/safety/") for i in SAFETY_CHECK_IDS)

    def test_check_ids_start_with_their_tier(self):
        for check_id, (tier, _, _) in CHECK_CATALOG.items():
            assert check_id.startswith(f"{tier.value}/"), check_id

    def test_readme_lists_every_check(self):
        """The README's table of check ids matches the catalog."""
        readme = Path(__file__).parents[1] / "README.md"
        rows = {}
        for line in readme.read_text().splitlines():
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if len(cells) >= 3 and cells[1].startswith("`") and "/" in cells[1]:
                rows[cells[1].strip("`")] = (cells[0], cells[2])
        assert rows == {
            check_id: (tier.value, severity.value)
            for check_id, (tier, severity, _) in CHECK_CATALOG.items()
        }


def make_report(bundle, tmp_path) -> Report:
    result = run_tier(Tier.STATIC, bundle, context(tmp_path))
    result.findings.append(
        Finding(
            "static/nipoppy/config",
            "bad",
            file="config.json",
            severity=Severity.ERROR,
            blocking=True,
        )
    )
    result.status = TierStatus.FAILED
    report = Report(tool_version="0", nipoppy_version="0", tiers_requested=["static"])
    report.pipelines.append(
        PipelineReport(
            path=BUNDLE_PATH,
            pipeline_type="processing",
            pipeline_name="tool",
            pipeline_version="1.0.0",
            files=bundle_files(bundle.path),
            tiers={"static": result},
        )
    )
    return report


class TestReport:
    def test_report_round_trip(self, bundle, tmp_path, registry):
        report = make_report(bundle, tmp_path)
        report.write_json(tmp_path / "report.json")
        data = json.loads((tmp_path / "report.json").read_text())
        assert data["pipelines"][0]["tiers"]["static"]["status"] == "failed"
        loaded = Report.read_json(tmp_path / "report.json")
        assert loaded.blocking
        assert (
            loaded.pipelines[0].tiers["static"].findings[0].severity == Severity.ERROR
        )

    def test_report_ignores_unknown_fields_but_not_major_versions(
        self, bundle, tmp_path, registry
    ):
        data = make_report(bundle, tmp_path).to_dict()
        data["schema_version"] = "2.1"
        data["new_field"] = 1
        data["pipelines"][0]["tiers"]["static"]["findings"][0]["line"] = 3
        assert Report.from_dict(data).blocking
        data["schema_version"] = "3.0"
        with pytest.raises(ValueError):
            Report.from_dict(data)


def invoke(*args):
    return CliRunner().invoke(main, ["check", *map(str, args)])


class TestRunner:
    def test_tier_without_checks_is_skipped(self, bundle, tmp_path, registry):
        result = run_tier(Tier.STATIC, bundle, context(tmp_path))
        assert result.status == TierStatus.SKIPPED

    def test_runner_sets_severity_and_catches_misbehaving_checks(
        self, bundle, tmp_path, registry
    ):
        @register_check("static/nipoppy/config")
        def _wrong_severity(bundle, ctx):
            return [Finding("static/nipoppy/config", "bad", severity=Severity.INFO)]

        @register_check("static/nipoppy/descriptor")
        def _crashes(bundle, ctx):
            raise RuntimeError("boom")

        @register_check("static/nipoppy/invocation")
        def _foreign_id(bundle, ctx):
            return [Finding("static/convention/no-bind-flag", "m")]

        result = run_tier(Tier.STATIC, bundle, context(tmp_path))
        assert result.status == TierStatus.FAILED
        severities = {f.check_id: f.severity for f in result.findings}
        assert severities["static/nipoppy/config"] == Severity.ERROR
        assert [f.check_id for f in result.findings].count(CRASH_CHECK_ID) == 2

    def test_register_rejects_unknown_and_duplicate_ids(self, registry):
        with pytest.raises(ValueError):
            register_check("static/nipoppy/unknown")
        register_check("static/nipoppy/config")(lambda b, c: [])
        with pytest.raises(ValueError):
            register_check("static/nipoppy/config")(lambda b, c: [])

    def test_skip_tier(self, bundle, tmp_path, registry):
        @register_check("simulation/variables")
        def _skip(bundle, ctx):
            raise SkipTier("variables not configured")

        result = run_tier(Tier.SIMULATION, bundle, context(tmp_path))
        assert (result.status, result.skipped_reason) == (
            TierStatus.SKIPPED,
            "variables not configured",
        )

    def test_end_to_end_refuses_when_safety_blocks(self, bundle, tmp_path, registry):
        ran = []
        register_safety_checks(unsafe="static/safety/shell-characters")

        @register_check("end-to-end/run")
        def _run(bundle, ctx):
            ran.append(True)
            return []

        ctx = context(tmp_path)
        result = run_tier(Tier.END_TO_END, bundle, ctx)
        assert result.status == TierStatus.SKIPPED and not ran
        assert ctx.prior_results[Tier.STATIC].status == TierStatus.FAILED

    @pytest.mark.parametrize("tier", list(TIER_MODULES))
    def test_complete_tiers_register_every_catalog_id(self, tier):
        module = importlib.import_module(
            f"nipoppy_pipeline_tools.tiers.{TIER_MODULES[tier]}"
        )
        if not module.COMPLETE:
            pytest.skip(f"{tier.value} is not complete yet")
        expected = {i for i, (t, _, _) in CHECK_CATALOG.items() if t == tier}
        assert expected <= set(base.REGISTRY)

    def test_end_to_end_needs_every_safety_check(self, bundle, tmp_path, registry):
        ran = []
        register_check("static/nipoppy/config")(lambda b, c: [])
        register_check("end-to-end/run")(lambda b, c: ran.append(True) or [])
        result = run_tier(Tier.END_TO_END, bundle, context(tmp_path))
        assert result.status == TierStatus.SKIPPED and not ran
        assert "did not run" in result.skipped_reason

    def test_end_to_end_runs_when_safety_passes(self, bundle, tmp_path, registry):
        register_safety_checks()
        register_check("end-to-end/run")(lambda b, c: [])
        assert run_tier(Tier.END_TO_END, bundle, context(tmp_path)).status == (
            TierStatus.PASSED
        )

    @pytest.mark.parametrize(
        "returned",
        [None, "text", [object()]],
    )
    def test_bad_return_value_is_a_crash(self, bundle, tmp_path, registry, returned):
        register_check("static/nipoppy/config")(lambda b, c: returned)
        result = run_tier(Tier.STATIC, bundle, context(tmp_path))
        assert [f.check_id for f in result.findings] == [CRASH_CHECK_ID]
        assert result.status == TierStatus.FAILED

    def test_system_exit_is_a_crash(self, bundle, tmp_path, registry):
        def exits(bundle, ctx):
            raise SystemExit(0)

        register_check("static/nipoppy/config")(exits)
        result = run_tier(Tier.STATIC, bundle, context(tmp_path))
        assert result.status == TierStatus.FAILED

    def test_skip_check_keeps_other_checks(self, bundle, tmp_path, registry):
        def skips(bundle, ctx):
            raise base.SkipCheck("no network")

        register_check("simulation/image-digest")(skips)
        register_check("simulation/runs")(lambda b, c: [])
        result = run_tier(Tier.SIMULATION, bundle, context(tmp_path))
        assert result.status == TierStatus.PASSED
        assert result.checks_run == ["simulation/runs"]
        assert result.skipped_checks == {"simulation/image-digest": "no network"}

    def test_compatibility_never_blocks(self, bundle, tmp_path, registry):
        def crashes(bundle, ctx):
            raise RuntimeError("boom")

        register_check("compatibility/nipoppy-warnings")(crashes)
        result = run_tier(Tier.COMPATIBILITY, bundle, context(tmp_path))
        assert result.status == TierStatus.FAILED
        report = PipelineReport(
            path="p",
            pipeline_type="",
            pipeline_name="",
            pipeline_version="",
            files=None,
            tiers={"compatibility": result},
        )
        assert not report.blocking


class TestConfig:
    def test_example_config_loads_and_resolves_versions(self):
        config = load_config(EXAMPLES)
        assert config.policy.exemptions and config.policy_path and config.setup_path
        latest = config.setup.for_pipeline("fmriprep", "24.1.1")
        assert latest.e2e.invocation_overrides == {"default": {"sloppy": True}}
        old = config.setup.for_pipeline("fmriprep", "20.2.7")
        assert old.e2e is None and "TEMPLATEFLOW_HOME" not in old.variables
        assert config.setup.for_pipeline("qsiprep", "1.0.0") is None

    def test_missing_config_files_give_defaults(self, tmp_path):
        config = load_config(tmp_path / "missing")
        assert config.policy == Policy() and config.policy_path is None

    def test_unmatched_entries(self):
        config = load_config(EXAMPLES)
        unmatched = config.setup.unmatched_entries({("fmriprep", "24.1.1")})
        assert unmatched == ["fmriprep 20.2.7", "mriqc"]

    @pytest.mark.parametrize(
        "check_id",
        ["static/nipoppy/config", "static/safety/shell-characters", "unknown/check"],
    )
    def test_only_conventions_can_be_overridden(self, check_id):
        with pytest.raises(ValidationError):
            Policy(severity_overrides={check_id: "info"})

    def test_allowlist_needs_trailing_slash(self):
        with pytest.raises(ValidationError):
            Policy(registry_allowlist=["docker.io/nipreps"])

    @pytest.mark.parametrize(
        "e2e",
        [
            {"participant_id": "01"},
            {"data": {**OPENNEURO, "type": "dicom"}, "participant_id": "01"},
            {"data": OPENNEURO, "participant_id": "01", "timeout_minutes": 0},
            {"data": OPENNEURO, "participant_id": "01", "variables": {}},
        ],
    )
    def test_invalid_e2e(self, e2e):
        with pytest.raises(ValidationError):
            Setup.model_validate({"pipelines": {"x": {"e2e": e2e}}})

    @pytest.mark.parametrize("glob", ["/abs/*", "../*/*"])
    def test_pipeline_globs_stay_in_repo(self, glob):
        with pytest.raises(ValidationError):
            Setup(pipeline_globs=[glob])


class TestImages:
    @pytest.mark.parametrize(
        "uri,expected",
        [
            ("docker://nipreps/fmriprep:24.1.1", "docker.io/nipreps/fmriprep"),
            ("nipreps/fmriprep@sha256:abc", "docker.io/nipreps/fmriprep"),
            ("ubuntu:22.04", "docker.io/library/ubuntu"),
            ("ghcr.io/example/tool:1", "ghcr.io/example/tool"),
            ("localhost:5000/tool:1", "localhost:5000/tool"),
            ("library://user/col/img:1", "library://user/col/img"),
        ],
    )
    def test_normalize_image(self, uri, expected):
        assert normalize_image(uri) == expected

    def test_allowlist_prefix_is_a_whole_path_segment(self):
        assert is_allowed("docker://nipreps/fmriprep:1", ["docker.io/nipreps/"])
        assert not is_allowed("docker://nipreps-evil/x:1", ["docker.io/nipreps/"])

    @pytest.mark.parametrize(
        "uri",
        ["index.docker.io/nipreps/x:1", "Docker.io/Nipreps/x", "DOCKER://nipreps/x"],
    )
    def test_docker_hub_aliases_and_case(self, uri):
        assert is_allowed(uri, ["docker.io/nipreps/"])


class TestZenodoIds:
    def test_zenodo_ids_round_trip(self, tmp_path):
        ids = ZenodoIds(
            concepts={
                "2": ZenodoIdEntry(path="pipelines/b", record_id="3"),
                "1": ZenodoIdEntry(path="pipelines/a", record_id="1"),
            }
        )
        ids.write(tmp_path / "zenodo_ids.json")
        loaded = ZenodoIds.read(tmp_path / "zenodo_ids.json")
        assert list(loaded.concepts) == ["1", "2"]
        assert loaded.by_path("pipelines/b")[0] == "2"
        assert ZenodoIds.read(tmp_path / "missing.json").concepts == {}

    @pytest.mark.parametrize("existing,indent", [(None, "  "), ("    ", "    ")])
    def test_zenodo_ids_keeps_indentation(self, tmp_path, existing, indent):
        path = tmp_path / "zenodo_ids.json"
        if existing is not None:
            path.write_text(json.dumps(ZenodoIds().model_dump(), indent=existing))
        ZenodoIds(
            concepts={"1": ZenodoIdEntry(path="pipelines/a", record_id="1")}
        ).write(path)
        assert path.read_text().splitlines()[1].startswith(f'{indent}"')

    def test_zenodo_ids_rejects_other_major_version(self, tmp_path):
        path = tmp_path / "zenodo_ids.json"
        path.write_text('{"schema_version": "2.0", "concepts": {}}')
        with pytest.raises(ValueError):
            ZenodoIds.read(path)


class TestMirrorLayout:
    def test_mirror_layout_keeps_bundle_separate(self):
        from nipoppy_pipeline_tools.schemas import (
            RECORD_FILENAME,
            files_dir,
            record_dir,
            strip_volatile_fields,
        )

        assert files_dir("1", "2").parent == record_dir("1", "2")
        assert files_dir("1", "2").name != RECORD_FILENAME
        record = {"id": "2", "stats": {"downloads": 5}, "links": {}, "files": {}}
        assert strip_volatile_fields(record) == {"id": "2", "files": {}}

    def test_mirror_index_rejects_other_major_version(self, tmp_path):
        from nipoppy_pipeline_tools.schemas import MirrorIndex

        path = tmp_path / "index.json"
        path.write_text('{"schema_version": "2.0", "generated_at": "", "concepts": []}')
        with pytest.raises(ValueError):
            MirrorIndex.read(path)
        path.write_text('{"schema_version": "1.3", "generated_at": "", "concepts": []}')
        assert MirrorIndex.read(path).concepts == []


class TestCli:
    def test_cli_runs_and_reports_provenance(self, bundle, tmp_path, registry):
        report = tmp_path / "report.json"
        result = invoke(
            "--repo-root", tmp_path, "--tiers", "simulation,static", "--report", report
        )
        assert result.exit_code == 0, result.output
        loaded = Report.read_json(report)
        assert loaded.tiers_requested == ["static", "simulation"]
        assert loaded.policy_sha256 is None and len(loaded.warnings) == 2
        assert loaded.pipelines[0].path == BUNDLE_PATH
        assert loaded.pipelines[0].tiers["static"].status == TierStatus.SKIPPED

    @pytest.mark.parametrize(
        "args",
        [
            ["--tiers", "T9"],
            ["--tiers", ""],
            ["--config-dir", "missing"],
            ["pipelines/processing/missing-1.0.0"],
        ],
    )
    def test_cli_setup_errors_exit_2(self, bundle, tmp_path, monkeypatch, args):
        monkeypatch.chdir(tmp_path)
        assert invoke("--repo-root", tmp_path, *args).exit_code == 2

    @pytest.mark.parametrize(
        "command", [["request-inclusion", "1"], ["e2e-inputs", BUNDLE_PATH]]
    )
    def test_missing_config_dir_exits_2(self, bundle, tmp_path, command):
        token = tmp_path / "token"
        token.write_text("secret")
        result = CliRunner().invoke(
            main,
            [
                *command,
                "--repo-root",
                str(tmp_path),
                "--config-dir",
                str(tmp_path / "missing"),
                *(
                    ["--zenodo-token-file", str(token)]
                    if command[0] != "e2e-inputs"
                    else []
                ),
            ],
        )
        assert result.exit_code == 2
        assert "missing" in result.output

    def test_cli_invalid_config_exits_2(self, bundle, tmp_path):
        (tmp_path / ".nipoppy-pipeline-tools").mkdir()
        (tmp_path / ".nipoppy-pipeline-tools" / "policy.yml").write_text(
            "unknown_key: 1"
        )
        assert invoke("--repo-root", tmp_path).exit_code == 2

    def test_cli_no_bundles_exits_2(self, tmp_path):
        assert invoke("--repo-root", tmp_path).exit_code == 2

    def test_cli_bundle_outside_repo_exits_2(self, bundle, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        assert invoke("--repo-root", repo, bundle.path).exit_code == 2

    def test_cli_malformed_yaml_exits_2(self, bundle, tmp_path):
        (tmp_path / ".nipoppy-pipeline-tools").mkdir()
        (tmp_path / ".nipoppy-pipeline-tools" / "setup.yml").write_text("a: [unclosed")
        assert invoke("--repo-root", tmp_path).exit_code == 2

    @pytest.mark.parametrize("option", ["--report", "--markdown"])
    def test_cli_output_options_checked_before_running(self, bundle, tmp_path, option):
        assert (
            invoke("--repo-root", tmp_path, option, tmp_path / "no" / "r").exit_code
            == 2
        )

    def test_cli_github_annotations(self, bundle, tmp_path, registry):
        register_check("static/nipoppy/config")(
            lambda b, c: [Finding("static/nipoppy/config", "bad", file="config.json")]
        )
        register_check("static/convention/no-bind-flag")(
            lambda b, c: [
                Finding(
                    "static/convention/no-bind-flag",
                    "a, b",
                    severity=Severity.WARNING,
                )
            ]
        )
        path = "pipelines/processing/tool-1.0.0/config.json"
        plain = invoke("--repo-root", tmp_path, "--tiers", "static")
        assert plain.exit_code == 1 and "::error" not in plain.output
        result = invoke(
            "--repo-root", tmp_path, "--tiers", "static", "--github-annotations"
        )
        assert result.exit_code == 1
        lines = result.output.splitlines()
        assert any(
            line.startswith(f"::error file={path},title=static/nipoppy/config::")
            for line in lines
        )
        # Without a file, the annotation points at config.json.
        assert any(
            line.startswith(f"::warning file={path},title=static/convention/")
            and line.endswith("a, b")
            for line in lines
        )

    def test_cli_report_has_git_fields_and_work_dir(self, bundle, tmp_path, registry):
        git(tmp_path, "init", "-q")
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-q", "-m", "init")
        (tmp_path / ".git" / "info" / "exclude").write_text("report.json\nwork/\n")
        report = tmp_path / "report.json"
        work = tmp_path / "work"
        result = invoke("--repo-root", tmp_path, "--work-dir", work, "--report", report)
        assert result.exit_code == 0, result.output
        loaded = Report.read_json(report)
        assert loaded.git_commit == git(tmp_path, "rev-parse", "HEAD").strip()
        assert loaded.git_dirty is False
        # One pipeline uses the work directory itself.
        assert work.is_dir() and list(work.iterdir()) == []

    def test_cli_work_dir_per_pipeline(self, bundle, tmp_path, registry):
        other = make_bundle(tmp_path, version="2.0.0")
        work = tmp_path / "work"
        result = invoke("--repo-root", tmp_path, "--work-dir", work)
        assert result.exit_code == 0, result.output
        assert sorted(p.name for p in work.iterdir()) == [
            relative_path(b.path, tmp_path).replace("/", "_") for b in (bundle, other)
        ]

    def test_cli_reports_tiers_run_as_preconditions(self, bundle, tmp_path, registry):
        register_safety_checks()
        register_check("end-to-end/run")(lambda b, c: [])
        report = tmp_path / "report.json"
        result = invoke(
            "--repo-root", tmp_path, "--tiers", "end-to-end", "--report", report
        )
        assert result.exit_code == 0, result.output
        loaded = Report.read_json(report)
        assert loaded.tiers_requested == ["end-to-end"]
        tiers = loaded.pipelines[0].tiers
        assert list(tiers) == ["static", "end-to-end"]
        assert sorted(tiers["static"].checks_run) == sorted(SAFETY_CHECK_IDS)


class TestBundles:
    def test_discover_and_hash(self, bundle, tmp_path):
        assert discover_bundles(tmp_path, ["pipelines/*/*"]) == [bundle]
        files = bundle_files(bundle.path)
        assert list(files) == ["config.json"] and len(files["config.json"]) == 32
        (bundle.path / "README.md").write_text("notes")
        assert set(bundle_files(bundle.path)) == {"config.json", "README.md"}
        (bundle.path / "sub").mkdir()
        with pytest.raises(ValueError):
            bundle_files(bundle.path)

    def test_bad_config_json_gives_empty_fields(self, tmp_path):
        bundle = make_bundle(tmp_path, config="{bad")
        assert (bundle.pipeline_name, bundle.pipeline_type) == ("", None)
        with pytest.raises(FileNotFoundError):
            Bundle.from_dir(tmp_path / "missing")

    def test_resolve_reference(self, tmp_path):
        bundles = [
            make_bundle(tmp_path, version=v)
            for v in ("1.0.0", "1.2.0", "2.0.0", "3.0.0")
        ]
        previous = resolve_reference(bundles[2], tmp_path, bundles)
        assert previous.pipeline_version == "1.2.0"
        assert resolve_reference(bundles[0], tmp_path, bundles) is None
        configured = resolve_reference(
            bundles[2], tmp_path, bundles, config_reference=BUNDLE_PATH
        )
        assert configured.pipeline_version == "1.0.0"
        with pytest.raises(NotImplementedError):
            resolve_reference(bundles[2], tmp_path, bundles, cli_reference="zenodo:1")

    def test_relative_path_rejects_outside_root(self, tmp_path):
        from nipoppy_pipeline_tools.bundle import relative_path

        with pytest.raises(ValueError):
            relative_path(tmp_path.parent, tmp_path)

    def test_non_string_config_values(self, tmp_path):
        bundle = make_bundle(tmp_path, config='{"NAME": null, "VERSION": 1.10}')
        assert (bundle.pipeline_name, bundle.pipeline_version) == ("", "")

    def test_reference_validation(self, tmp_path):
        from nipoppy_pipeline_tools.config import PipelineSetup

        for bad in ("/abs", "../out"):
            with pytest.raises(ValidationError):
                PipelineSetup(reference=bad)
        bundles = [make_bundle(tmp_path, version=v) for v in ("1.0.0", "2.0.0")]
        (tmp_path / "empty").mkdir()
        with pytest.raises(FileNotFoundError):
            resolve_reference(bundles[1], tmp_path, bundles, config_reference="empty")
        itself = "pipelines/processing/tool-2.0.0"
        resolved = resolve_reference(
            bundles[1], tmp_path, bundles, config_reference=itself
        )
        assert resolved.pipeline_version == "1.0.0"

    def test_discovery_skips_untracked_bundles(self, tmp_path):
        import subprocess

        tracked = make_bundle(tmp_path, version="1.0.0")
        make_bundle(tmp_path, version="2.0.0")
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(
            ["git", "-C", str(tmp_path), "add", str(tracked.path / "config.json")],
            check=True,
        )
        found = discover_bundles(tmp_path, ["pipelines/*/*"])
        assert [b.pipeline_version for b in found] == ["1.0.0"]


class TestRequireMajorVersion:
    @pytest.mark.parametrize("version", ["1.0", "1.7", "1", 1])
    def test_same_major_version(self, version):
        data = {"schema_version": version}
        assert require_major_version(data, "1.0", "The file") is data

    @pytest.mark.parametrize(
        ("data", "message"),
        [
            ({"schema_version": "2.0"}, "schema_version '2.0'; .* reads 1.x"),
            ({"schema_version": "10.0"}, "reads 1.x"),
            ({}, "The file has no schema_version"),
            (["schema_version"], "The file has no schema_version"),
            (None, "The file has no schema_version"),
        ],
    )
    def test_refused(self, data, message):
        with pytest.raises(ValueError, match=message):
            require_major_version(data, "1.0", "The file")
