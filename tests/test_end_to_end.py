"""Tests for the end-to-end tier, with a fake cache-fetch and a fake Nipoppy CLI."""

import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from helpers import DATA, by_id
from nipoppy.layout import DatasetLayout
from pydantic import ValidationError

from nipoppy_pipeline_tools import registry
from nipoppy_pipeline_tools.bundle import Bundle
from nipoppy_pipeline_tools.catalog import CHECK_CATALOG, SAFETY_CHECK_IDS
from nipoppy_pipeline_tools.cli import main
from nipoppy_pipeline_tools.config import ChecksConfig, Setup, SlurmResources
from nipoppy_pipeline_tools.findings import Tier, TierResult, TierStatus
from nipoppy_pipeline_tools.tiers import end_to_end as e2e
from nipoppy_pipeline_tools.tiers.base import CheckContext
from nipoppy_pipeline_tools.tiers.end_to_end import checks as e2e_checks
from nipoppy_pipeline_tools.tiers.end_to_end import inputs as e2e_inputs
from nipoppy_pipeline_tools.tiers.end_to_end import run as e2e_run
from nipoppy_pipeline_tools.tiers.runner import run_tier

DIGEST = "docker.io/example/tool@sha256:" + "a" * 64
E2E_IDS = {i for i, (t, _, _) in CHECK_CATALOG.items() if t == Tier.END_TO_END}

FAKE_FETCH = """\
#!/usr/bin/env bash
set -euo pipefail
echo "$*" >>"$FAKE_ROOT/fetch.log"
case $1 in
    image) touch "$FAKE_ROOT/image.sif"; echo "$FAKE_ROOT/image.sif" ;;
    openneuro) echo "$FAKE_ROOT/dataset" ;;
    *) exit 2 ;;
esac
"""

# Fake of the Nipoppy CLI. FAKE_* environment variables choose its behavior.
FAKE_NIPOPPY = """\
#!{python}
import json, os, sys, time
from pathlib import Path
import nipoppy.utils.utils  # noqa: F401  (same environment as the real CLI)
from nipoppy.env import PipelineTypeEnum
from nipoppy.layout import DatasetLayout
from nipoppy.tabular.processing_status import ProcessingStatusTable

args = sys.argv[1:]
command = args[0]
options = {{a: args[i + 2] for i, a in enumerate(args[1:], 0)
            if a.startswith("--") and a != "--simulate" and i + 2 < len(args)}}
study = Path(options["--study"])
layout = DatasetLayout(study)
bundle_dir = layout.get_dpath_pipeline_bundle(
    PipelineTypeEnum.PROCESSING, options["--pipeline"], options["--pipeline-version"]
)
call = {{
    "args": args,
    "invocation": json.loads((bundle_dir / "invocation.json").read_text()),
    "container": json.loads((bundle_dir / "config.json").read_text())[
        "CONTAINER_INFO"
    ]["FILE"],
    "bids_is_symlink": layout.dpath_bids.is_symlink(),
}}
with open(os.environ["FAKE_ROOT"] + "/calls.jsonl", "a") as f:
    f.write(json.dumps(call) + "\\n")
simulate = "--simulate" in args
print("tracker log" if command == "track-processing" else "nipoppy log")
if os.environ.get("FAKE_LOG_TEXT") and not simulate:
    print(os.environ["FAKE_LOG_TEXT"])
if command == "process":
    if simulate:
        sys.exit(int(os.environ.get("FAKE_EXIT_SIMULATE", "0")))
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
    output = layout.get_dpath_pipeline_output(
        options["--pipeline"], options["--pipeline-version"]
    ) / "sub-01" / "ses-01"
    output.mkdir(parents=True)
    (output / "result.txt").write_text("ok")
    (output / "extra.txt").write_text("not tracked")
    sys.exit(int(os.environ.get("FAKE_EXIT_RUN", "0")))
else:
    status = os.environ.get("FAKE_TRACKER_STATUS", "SUCCESS")
    table = ProcessingStatusTable().add_or_update_records(
        {{
            "participant_id": "01",
            "session_id": "01",
            "pipeline_name": options["--pipeline"],
            "pipeline_version": options["--pipeline-version"],
            "pipeline_step": options["--pipeline-step"],
            "status": status,
        }}
    )
    table.save_with_backup(layout.fpath_processing_status)
    sys.exit(int(os.environ.get("FAKE_EXIT_TRACKER", "0")))
"""


def executable_file(path: Path, content: str) -> Path:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def fake_root(tmp_path, monkeypatch) -> Path:
    """A fake cache-fetch command, a fake Nipoppy CLI and a tiny BIDS dataset."""
    root = tmp_path / "fake"
    for participant in ("01", "02"):
        anat = root / "dataset" / f"sub-{participant}" / "ses-01" / "anat"
        anat.mkdir(parents=True)
        (anat / f"sub-{participant}_ses-01_T1w.nii.gz").write_bytes(b"")
    fetch = executable_file(root / "cache-fetch.sh", FAKE_FETCH)
    nipoppy = executable_file(
        root / "nipoppy", FAKE_NIPOPPY.format(python=sys.executable)
    )
    monkeypatch.setenv("FAKE_ROOT", str(root))
    monkeypatch.setenv(e2e_run.CACHE_FETCH_ENV, str(fetch))
    monkeypatch.setattr(e2e_run, "executable", lambda name: str(nipoppy))
    return root


def make_bundle(repo: Path, hpc_time="1:00:00", pipeline_type=None) -> Bundle:
    """Copy the test bundle into ``repo``, adding a tracker and an HPC config."""
    path = repo / "pipelines" / "processing" / "tool-1.0.0"
    shutil.copytree(DATA / "tool-1.0.0", path)
    config = json.loads((path / "config.json").read_text())
    config["STEPS"][0]["TRACKER_CONFIG_FILE"] = "tracker.json"
    config["STEPS"][0]["HPC_CONFIG_FILE"] = "hpc.json"
    if pipeline_type:
        config["PIPELINE_TYPE"] = pipeline_type
    (path / "config.json").write_text(json.dumps(config))
    tracker = {
        "SCHEMA_VERSION": "1",
        "PATHS": [
            "[[NIPOPPY_BIDS_PARTICIPANT_ID]]/[[NIPOPPY_BIDS_SESSION_ID]]/result.txt"
        ],
        "PARTICIPANT_SESSION_DIR": (
            "[[NIPOPPY_BIDS_PARTICIPANT_ID]]/[[NIPOPPY_BIDS_SESSION_ID]]"
        ),
    }
    (path / "tracker.json").write_text(json.dumps(tracker))
    (path / "hpc.json").write_text(json.dumps({"TIME": hpc_time}))
    return Bundle.from_dir(path)


def make_ctx(tmp_path, bundle, e2e=True, **e2e_options) -> CheckContext:
    entry = {"variables": {"LICENSE_FILE": "/opt/pipeline-tools/licenses/l.txt"}}
    if e2e:
        entry["e2e"] = {
            "data": {
                "type": "openneuro",
                "dataset_id": "ds000001",
                "dataset_version": "1.0.0",
            },
            "participant_id": "01",
            "session_id": "01",
            **e2e_options,
        }
    safety = TierResult(
        Tier.STATIC, TierStatus.PASSED, checks_run=sorted(SAFETY_CHECK_IDS)
    )
    simulation = TierResult(
        Tier.SIMULATION, TierStatus.PASSED, extras={"image_digest": DIGEST}
    )
    return CheckContext(
        repo_root=tmp_path / "repo",
        config=ChecksConfig(setup=Setup.model_validate({"pipelines": {"tool": entry}})),
        bundles=[bundle],
        work_dir=tmp_path / "work",
        prior_results={Tier.STATIC: safety, Tier.SIMULATION: simulation},
    )


@pytest.fixture
def repo(tmp_path) -> Path:
    return tmp_path / "repo"


def calls(fake_root: Path) -> list[dict]:
    lines = (fake_root / "calls.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def run(tmp_path, repo, **options):
    bundle = make_bundle(repo)
    ctx = make_ctx(tmp_path, bundle, **options)
    return run_tier(Tier.END_TO_END, bundle, ctx)


def test_tier_is_complete():
    from nipoppy_pipeline_tools.tiers.base import REGISTRY

    assert e2e.COMPLETE
    assert {i for i, s in REGISTRY.items() if s.tier == Tier.END_TO_END} == E2E_IDS


class TestSkips:
    def test_not_on_runner(self, tmp_path, repo, fake_root, monkeypatch):
        monkeypatch.delenv(e2e_run.CACHE_FETCH_ENV)
        result = run(tmp_path, repo)
        assert result.status == TierStatus.SKIPPED
        assert "not on the end-to-end runner" in result.skipped_reason.lower()

    def test_no_e2e_setup(self, tmp_path, repo, fake_root):
        result = run(tmp_path, repo, e2e=False)
        assert result.status == TierStatus.SKIPPED
        assert "No end-to-end setup" in result.skipped_reason
        assert not (fake_root / "fetch.log").exists()

    @pytest.mark.parametrize("kind", ["bidsification", "extraction"])
    def test_unsupported_pipeline_types(self, tmp_path, repo, fake_root, kind):
        bundle = make_bundle(repo, pipeline_type=kind)
        result = run_tier(Tier.END_TO_END, bundle, make_ctx(tmp_path, bundle))
        assert result.status == TierStatus.SKIPPED
        assert kind in result.skipped_reason

    def test_unresolvable_digest_skips(self, tmp_path, repo, fake_root, monkeypatch):
        def offline(image):
            raise registry.RegistryUnavailableError("offline")

        monkeypatch.setattr(registry, "resolve_digest", offline)
        bundle = make_bundle(repo)
        ctx = make_ctx(tmp_path, bundle)
        del ctx.prior_results[Tier.SIMULATION]
        result = run_tier(Tier.END_TO_END, bundle, ctx)
        assert result.status == TierStatus.SKIPPED
        assert "offline" in result.skipped_reason

    def test_digest_resolved_when_simulation_didnt_run(
        self, tmp_path, repo, fake_root, monkeypatch
    ):
        monkeypatch.setattr(
            registry, "resolve_digest", lambda image: "sha256:" + "b" * 64
        )
        bundle = make_bundle(repo)
        ctx = make_ctx(tmp_path, bundle)
        del ctx.prior_results[Tier.SIMULATION]
        result = run_tier(Tier.END_TO_END, bundle, ctx)
        assert result.extras["image_digest"] == (
            "docker.io/example/tool@sha256:" + "b" * 64
        )


class TestPassingRun:
    def test_everything_passes(self, tmp_path, repo, fake_root):
        result = run(tmp_path, repo)
        assert result.status == TierStatus.PASSED, result.findings
        assert sorted(result.checks_run) == sorted(E2E_IDS)
        assert not result.skipped_checks

    def test_fetch_arguments(self, tmp_path, repo, fake_root):
        run(tmp_path, repo)
        fetched = (fake_root / "fetch.log").read_text().splitlines()
        assert fetched == [f"image docker://{DIGEST}", "openneuro ds000001 1.0.0 01 01"]

    def test_fetch_without_session(self, tmp_path, repo, fake_root):
        run(tmp_path, repo, session_id=None)
        fetched = (fake_root / "fetch.log").read_text().splitlines()
        assert fetched[1] == "openneuro ds000001 1.0.0 01"

    def test_study_wiring(self, tmp_path, repo, fake_root):
        run(tmp_path, repo)
        for call in calls(fake_root):
            assert call["bids_is_symlink"]
            # The bundle's own value, as written.
            assert call["container"] == (
                "[[NIPOPPY_DPATH_CONTAINERS]]/[[PIPELINE_NAME]]_[[PIPELINE_VERSION]].sif"
            )
        study = tmp_path / "work" / "study"
        assert (study / "bids").resolve() == (fake_root / "dataset").resolve()
        containers = study / "containers"
        assert containers.is_dir() and not containers.is_symlink()
        image = containers / "tool_1.0.0.sif"
        assert image.is_symlink() and image.readlink() == fake_root / "image.sif"

    @pytest.mark.parametrize(
        ("file", "reason"),
        [
            ("/elsewhere/tool.sif", "isn't in the study's containers folder"),
            ("[[NIPOPPY_DPATH_ROOT]]/tool.sif", "uses other placeholders"),
            ("[[NIPOPPY_DPATH_CONTAINERS]]/../tool.sif", "isn't in the study's"),
        ],
    )
    def test_container_file_outside_the_study_is_replaced(
        self, tmp_path, repo, fake_root, capsys, file, reason
    ):
        bundle = make_bundle(repo)
        config = json.loads((bundle.path / "config.json").read_text())
        config["CONTAINER_INFO"]["FILE"] = file
        (bundle.path / "config.json").write_text(json.dumps(config))
        result = run_tier(Tier.END_TO_END, bundle, make_ctx(tmp_path, bundle))
        assert result.status == TierStatus.PASSED, result.findings
        assert {c["container"] for c in calls(fake_root)} == {
            str(fake_root / "image.sif")
        }
        assert f"({file}) {reason}" in capsys.readouterr().err

    def test_simulate_all_then_real_run_then_tracker(self, tmp_path, repo, fake_root):
        run(tmp_path, repo)
        sequence = [
            (c["args"][0], "--simulate" in c["args"], "--participant-id" in c["args"])
            for c in calls(fake_root)
        ]
        assert sequence == [
            ("process", True, False),
            ("process", False, True),
            ("track-processing", False, True),
        ]
        real = calls(fake_root)[1]["args"]
        assert real[real.index("--participant-id") + 1] == "01"
        assert real[real.index("--session-id") + 1] == "01"
        assert real[real.index("--pipeline-step") + 1] == "default"

    def test_extras_shape(self, tmp_path, repo, fake_root):
        extras = run(tmp_path, repo).extras
        assert extras["dataset"] == "openneuro:ds000001@1.0.0"
        assert extras["participant_id"] == "01" and extras["session_id"] == "01"
        assert extras["image_digest"] == DIGEST
        step = extras["steps"]["default"]
        assert step["exit_code"] == 0
        assert step["runtime_seconds"] >= 0 and step["peak_memory_mb"] > 0
        assert step["log_path"] == "logs/default.log"
        assert step["invocation_overrides"] == {}
        assert (
            (tmp_path / "work" / step["log_path"]).read_text().startswith("nipoppy log")
        )
        assert extras["untracked_outputs"] == ["sub-01/ses-01/extra.txt"]
        assert extras["output_dir"] == "derivatives/tool/1.0.0/output"
        assert "sub-01/ses-01/extra.txt" in extras["output_files"]

    def test_untracked_outputs_is_info(self, tmp_path, repo, fake_root):
        result = run(tmp_path, repo)
        [finding] = by_id(result, "end-to-end/outputs")
        assert not finding.blocking and "extra.txt" in finding.message


class TestInvocationOverrides:
    def test_applied_to_real_run_only(self, tmp_path, repo, fake_root):
        run(tmp_path, repo, invocation_overrides={"default": {"nprocs": 1, "x": True}})
        simulate, real, tracker = calls(fake_root)
        assert (
            simulate["invocation"]["nprocs"] == 4 and "x" not in simulate["invocation"]
        )
        assert real["invocation"]["nprocs"] == 1 and real["invocation"]["x"] is True
        assert tracker["invocation"]["nprocs"] == 4

    def test_recorded_in_extras(self, tmp_path, repo, fake_root):
        result = run(tmp_path, repo, invocation_overrides={"default": {"nprocs": 1}})
        assert result.extras["steps"]["default"]["invocation_overrides"] == {
            "nprocs": 1
        }

    def test_unknown_step(self, tmp_path, repo, fake_root):
        result = run(tmp_path, repo, steps=["nope"])
        assert result.status == TierStatus.FAILED
        [finding] = by_id(result, "end-to-end/simulate-all")
        assert "nope" in finding.message
        assert not (fake_root / "calls.jsonl").exists()


class TestFailures:
    def test_simulate_all_fails(self, tmp_path, repo, fake_root, monkeypatch):
        monkeypatch.setenv("FAKE_EXIT_SIMULATE", "3")
        result = run(tmp_path, repo)
        assert result.status == TierStatus.FAILED
        [finding] = by_id(result, "end-to-end/simulate-all")
        assert "code 3" in finding.message and finding.blocking
        assert len(calls(fake_root)) == 1  # nothing ran for real
        assert "end-to-end/run" in result.skipped_checks

    def test_run_fails(self, tmp_path, repo, fake_root, monkeypatch):
        monkeypatch.setenv("FAKE_EXIT_RUN", "2")
        result = run(tmp_path, repo)
        [finding] = by_id(result, "end-to-end/run")
        assert "code 2" in finding.message and finding.blocking
        assert result.extras["steps"]["default"]["exit_code"] == 2

    def test_timeout_kills_the_step(self, tmp_path, repo, fake_root, monkeypatch):
        monkeypatch.setenv("FAKE_SLEEP", "30")
        monkeypatch.setattr(e2e_checks, "_timeout_minutes", lambda bundle, ctx: 0.03)
        monkeypatch.setattr(e2e_run, "TERMINATE_GRACE_SECONDS", 2)
        result = run(tmp_path, repo)
        [finding] = by_id(result, "end-to-end/run")
        assert "timed out" in finding.message
        step = result.extras["steps"]["default"]
        assert step["timed_out"] and step["exit_code"] == e2e_run.TIMEOUT_EXIT_CODE
        assert step["runtime_seconds"] < 20

    def test_fetch_failure(self, tmp_path, repo, fake_root):
        (fake_root / "cache-fetch.sh").write_text("#!/usr/bin/env bash\nexit 1\n")
        result = run(tmp_path, repo)
        [finding] = by_id(result, "end-to-end/simulate-all")
        assert "Couldn't fetch" in finding.message
        assert result.status == TierStatus.FAILED

    def test_unexpected_error_is_reported_once(
        self, tmp_path, repo, fake_root, monkeypatch
    ):
        def crash(*args, **kwargs):
            raise RuntimeError("no nipoppy")

        monkeypatch.setattr(e2e_run, "run_logged", crash)
        result = run(tmp_path, repo)
        assert result.status == TierStatus.FAILED
        [finding] = by_id(result, "end-to-end/simulate-all")
        assert "no nipoppy" in finding.message and finding.blocking
        assert "end-to-end/run" in result.skipped_checks
        assert "end-to-end/tracker" in result.skipped_checks


class TestTracker:
    @pytest.mark.parametrize("status", ["FAIL", "INCOMPLETE"])
    def test_status_not_success(self, tmp_path, repo, fake_root, monkeypatch, status):
        monkeypatch.setenv("FAKE_TRACKER_STATUS", status)
        result = run(tmp_path, repo)
        [finding] = by_id(result, "end-to-end/tracker")
        assert status in finding.message and finding.blocking

    def test_tracker_crash(self, tmp_path, repo, fake_root, monkeypatch):
        monkeypatch.setenv("FAKE_EXIT_TRACKER", "1")
        monkeypatch.setenv("FAKE_TRACKER_STATUS", "SUCCESS")
        result = run(tmp_path, repo)
        [finding] = by_id(result, "end-to-end/tracker")
        assert "exited with code 1" in finding.message


class TestLogPlaceholders:
    def test_detected(self, tmp_path, repo, fake_root, monkeypatch):
        monkeypatch.setenv(
            "FAKE_LOG_TEXT", "cmd [[NIPOPPY_DPATH_BIDS]] [[MYVAR]] [[1, 2]]"
        )
        result = run(tmp_path, repo)
        findings = by_id(result, "end-to-end/log-placeholders")
        assert {f.subject for f in findings} == {
            "logs/default.log",
            "logs/tracker-default.log",
        }
        finding = findings[0]
        assert "[[NIPOPPY_DPATH_BIDS]]" in finding.message
        assert "[[1, 2]]" not in finding.message
        assert finding.blocking

    def test_none_found(self, tmp_path, repo, fake_root):
        assert not by_id(run(tmp_path, repo), "end-to-end/log-placeholders")


class TestRuntime:
    def test_over_hpc_time_warns(self, tmp_path, repo, fake_root, monkeypatch):
        monkeypatch.setenv("FAKE_SLEEP", "1.5")
        bundle = make_bundle(repo, hpc_time="0:01")
        ctx = make_ctx(tmp_path, bundle)
        result = run_tier(Tier.END_TO_END, bundle, ctx)
        [finding] = by_id(result, "end-to-end/runtime")
        assert finding.severity.value == "warning" and not finding.blocking
        assert result.status == TierStatus.PASSED

    def test_within_hpc_time(self, tmp_path, repo, fake_root):
        assert not by_id(run(tmp_path, repo), "end-to-end/runtime")

    @pytest.mark.parametrize(
        ("value", "seconds"),
        [
            ("90", 5400),
            ("5:30", 330),
            ("1:00:00", 3600),
            ("2-12", 216000),
            ("1-02:03:04", 93784),
            (30, 1800),
            ("soon", None),
            (None, None),
            (True, None),
        ],
    )
    def test_parse_hpc_time(self, value, seconds):
        assert e2e_run.parse_hpc_time(value) == seconds


def test_run_logged_strips_line_padding(tmp_path):
    log = tmp_path / "step.log"
    script = "print('a' + ' ' * 50); print('b\\t'); print('c', end='')"
    result = e2e_run.run_logged([sys.executable, "-c", script], log, 60)
    assert result.exit_code == 0
    assert log.read_bytes() == b"a\nb\nc"
    assert not log.with_name("step.log.partial").exists()


def test_run_logged_hides_only_nipoppys_substitution_warning(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONWARNINGS", "default")
    log = tmp_path / "step.log"
    script = (
        "import warnings\n"
        "from nipoppy.utils.utils import process_template_str\n"
        "process_template_str('[[NIPOPPY_BIDS_SESSION_ID]]', objs=[])\n"
        "warnings.warn('other warning')\n"
    )
    e2e_run.run_logged([sys.executable, "-c", script], log, 60)
    text = log.read_text()
    assert "Unable to replace" not in text
    assert "other warning" in text


def _failed_run(log):
    return e2e_run.ProcessRun(
        exit_code=1, runtime_seconds=1.0, peak_memory_mb=1.0, timed_out=False, log=log
    )


def test_log_excerpt_prefers_nipoppys_log(tmp_path):
    log = tmp_path / "logs" / "default.log"
    nipoppy_log = tmp_path / "logs" / "nipoppy-default" / "run.log"
    nipoppy_log.parent.mkdir(parents=True)
    log.write_text("captured\n")
    lines = [f"line {i}" for i in range(100)] + ["x" * 1000]
    nipoppy_log.write_text("\n".join(lines) + "\n")

    path, text = e2e_run.log_excerpt(_failed_run(log))

    assert path == nipoppy_log
    excerpt = text.splitlines()
    assert len(excerpt) == e2e_run.LOG_EXCERPT_LINES
    assert excerpt[0] == f"line {101 - e2e_run.LOG_EXCERPT_LINES}"
    assert excerpt[-1] == "x" * (e2e_run.LOG_EXCERPT_LINE_CHARS - 3) + "..."


def test_log_excerpt_without_nipoppys_log(tmp_path):
    log = tmp_path / "default.log"
    log.write_text("Error: bad config\n")

    assert e2e_run.log_excerpt(_failed_run(log)) == (log, "Error: bad config")


def test_run_logged_copies_changed_nipoppy_logs(tmp_path):
    logs = tmp_path / "study" / "logs"
    (logs / "old").mkdir(parents=True)
    (logs / "old" / "unchanged.log").write_text("before\n")
    (logs / "old" / "appended.log").write_text("before\n")
    script = (
        "import pathlib, sys; logs = pathlib.Path(sys.argv[1]);"
        "(logs / 'process').mkdir();"
        "(logs / 'process' / 'new.log').write_text('new');"
        "open(logs / 'old' / 'appended.log', 'a').write('after')"
    )
    log = tmp_path / "out" / "default.log"
    e2e_run.run_logged([sys.executable, "-c", script, str(logs)], log, 60, logs)
    copies = tmp_path / "out" / "nipoppy-default"
    assert sorted(p.relative_to(copies).as_posix() for p in copies.rglob("*.log")) == [
        "old/appended.log",
        "process/new.log",
    ]
    assert (copies / "old" / "appended.log").read_text() == "before\nafter"


def test_run_logged_notes_missing_nipoppy_logs(tmp_path):
    log = tmp_path / "default.log"
    e2e_run.run_logged([sys.executable, "-c", "pass"], log, 60, tmp_path / "logs")
    missing = f"{e2e_run.MISSING_NIPOPPY_LOGS} {tmp_path / 'logs'}\n"
    assert log.read_text() == missing
    assert not (tmp_path / "nipoppy-default").exists()


def test_nipoppy_writes_its_logs_where_they_are_copied_from(tmp_path, monkeypatch):
    """Fail if Nipoppy moves the logs of process away from nipoppy_log_dir.

    Runs the real Nipoppy, as the tier does, simulated and real, on a bundle
    without a container.
    """
    # Nipoppy checks that the container command exists even when it isn't used.
    (tmp_path / "bin").mkdir()
    executable_file(tmp_path / "bin" / "apptainer", "#!/bin/sh\nexit 1\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    repo = tmp_path / "repo"
    bundle_dir = make_bundle(repo).path
    config = json.loads((bundle_dir / "config.json").read_text())
    config["CONTAINER_INFO"] = {}
    (bundle_dir / "config.json").write_text(json.dumps(config))
    descriptor = json.loads((bundle_dir / "descriptor.json").read_text())
    descriptor["command-line"] = descriptor["command-line"].replace("tool", "true", 1)
    (bundle_dir / "descriptor.json").write_text(json.dumps(descriptor))
    bundle = Bundle.from_dir(bundle_dir)
    dataset = tmp_path / "dataset"
    anat = dataset / "sub-01" / "ses-01" / "anat"
    anat.mkdir(parents=True)
    (anat / "sub-01_ses-01_T1w.nii.gz").write_bytes(b"")
    (tmp_path / "image.sif").write_bytes(b"")
    setup = make_ctx(tmp_path, bundle).config.setup.for_pipeline("tool", "1.0.0").e2e
    study = e2e_run.create_study(
        bundle,
        setup,
        {"LICENSE_FILE": str(tmp_path / "license.txt")},
        dataset,
        tmp_path / "image.sif",
        tmp_path / "study",
    )
    participant = e2e_run.participant_args(setup)
    nipoppy_logs = e2e_run.nipoppy_log_dir(study.root)
    logs = tmp_path / "logs"

    def nipoppy(name, command, *extra):
        args = e2e_run.nipoppy_args(command, study.root, bundle, "default", *extra)
        log = logs / f"{name}.log"
        result = e2e_run.run_logged(args, log, 300, nipoppy_logs)
        assert result.exit_code == 0, log.read_text()
        copies = sorted((logs / f"nipoppy-{name}").rglob("*.log"))
        # Nipoppy writes one file per run, so its folders are flattened away.
        assert all(c.parent == logs / f"nipoppy-{name}" for c in copies)
        return copies

    assert nipoppy("simulate-default", "process", "--simulate")
    assert nipoppy("default", "process", *participant)


def test_read_only_dataset_is_not_modified(tmp_path, repo, fake_root):
    dataset = fake_root / "dataset"
    before = sorted(p.relative_to(dataset) for p in dataset.rglob("*"))
    dataset.chmod(0o555)
    try:
        result = run(tmp_path, repo)
    finally:
        dataset.chmod(0o755)
    assert sorted(p.relative_to(dataset) for p in dataset.rglob("*")) == before
    assert result.status == TierStatus.PASSED, result.findings


class TestMountRoot:
    def test_variables_moved(self, monkeypatch):
        monkeypatch.setenv(e2e_run.MOUNT_ROOT_ENV, "/cluster/cache/")
        moved = e2e_run.mounted_variables(
            {
                "A": "/opt/pipeline-tools/licenses/l.txt",
                "B": "/opt/pipeline-tools",
                "C": "/opt/pipeline-toolsX/l.txt",
                "D": "sloppy",
            }
        )
        assert moved == {
            "A": "/cluster/cache/licenses/l.txt",
            "B": "/cluster/cache",
            "C": "/opt/pipeline-toolsX/l.txt",
            "D": "sloppy",
        }

    def test_unchanged_without_variable(self, monkeypatch):
        monkeypatch.delenv(e2e_run.MOUNT_ROOT_ENV, raising=False)
        variables = {"A": "/opt/pipeline-tools/licenses/l.txt"}
        assert e2e_run.mounted_variables(variables) == variables

    def test_study_gets_moved_paths(self, tmp_path, repo, fake_root, monkeypatch):
        monkeypatch.setenv(e2e_run.MOUNT_ROOT_ENV, "/cluster/cache")
        run(tmp_path, repo)
        study = tmp_path / "work" / "study"
        config = DatasetLayout(dpath_root=study).fpath_config.read_text()
        assert "/cluster/cache/licenses/l.txt" in config
        assert "/opt/pipeline-tools" not in config


def write_inputs(tmp_path, monkeypatch, data) -> Path:
    path = tmp_path / "inputs.json"
    path.write_text(json.dumps(data))
    monkeypatch.setenv(e2e_inputs.INPUTS_ENV, str(path))
    return path


class TestPrefetchedInputs:
    def test_digest_from_inputs_file(self, tmp_path, repo, fake_root, monkeypatch):
        other = "docker.io/example/tool@sha256:" + "c" * 64
        write_inputs(
            tmp_path,
            monkeypatch,
            {
                "schema_version": 1,
                "pipelines": {
                    "pipelines/processing/tool-1.0.0": {"image_digest": other}
                },
            },
        )
        result = run(tmp_path, repo)
        assert result.extras["image_digest"] == other
        fetched = (fake_root / "fetch.log").read_text().splitlines()
        assert fetched[0] == f"image docker://{other}"

    def test_skip_reason_from_inputs_file(self, tmp_path, repo, fake_root, monkeypatch):
        write_inputs(
            tmp_path,
            monkeypatch,
            {
                "schema_version": 1,
                "pipelines": {},
                "skipped": {"pipelines/processing/tool-1.0.0": "registry down"},
            },
        )
        result = run(tmp_path, repo)
        assert result.status == TierStatus.SKIPPED
        assert "registry down" in result.skipped_reason

    def test_unreadable_inputs_file(self, tmp_path, repo, fake_root, monkeypatch):
        monkeypatch.setenv(e2e_inputs.INPUTS_ENV, str(tmp_path / "missing.json"))
        result = run(tmp_path, repo)
        assert result.status == TierStatus.SKIPPED
        assert "inputs file" in result.skipped_reason


def write_steps(bundle_dir: Path, steps: list[dict], hpc_files: dict) -> None:
    """Give the bundle ``steps`` and write each HPC config in ``hpc_files``."""
    config = json.loads((bundle_dir / "config.json").read_text())
    command = {k: v for k, v in config["STEPS"][0].items() if k.endswith("_FILE")}
    config["STEPS"] = [
        {**{k: v for k, v in command.items() if k != "HPC_CONFIG_FILE"}, **step}
        for step in steps
    ]
    (bundle_dir / "config.json").write_text(json.dumps(config))
    for name, content in hpc_files.items():
        (bundle_dir / name).write_text(json.dumps(content))


FALLBACK = SlurmResources(mem="64G", cpus=8, time="12:00:00")


class TestJobResources:
    def test_exactly_hpc_json(self, repo):
        bundle = make_bundle(repo)
        (bundle.path / "hpc.json").write_text(
            json.dumps({"TIME": "1:00:00", "CORES": "4", "MEMORY": "32G"})
        )
        slurm, source = e2e_inputs.job_resources(bundle.path, None, FALLBACK)
        assert (slurm.mem_mb, slurm.cpus, slurm.time_minutes) == (32768, 4, 60)
        assert set(source.values()) == {"hpc.json"}

    def test_steps_run_in_turn(self, repo):
        bundle = make_bundle(repo)
        write_steps(
            bundle.path,
            [
                {"NAME": "a", "HPC_CONFIG_FILE": "a.json"},
                {"NAME": "b", "HPC_CONFIG_FILE": "b.json"},
            ],
            {
                "a.json": {"TIME": "1:00:00", "CORES": "2", "MEMORY": "48G"},
                "b.json": {"TIME": "30", "CORES": 6, "MEMORY": "16000M"},
            },
        )
        slurm, _ = e2e_inputs.job_resources(bundle.path, None, FALLBACK)
        assert (slurm.mem_mb, slurm.cpus, slurm.time_minutes) == (49152, 6, 90)
        slurm, _ = e2e_inputs.job_resources(bundle.path, ["b"], FALLBACK)
        assert (slurm.mem_mb, slurm.cpus, slurm.time_minutes) == (16000, 6, 30)

    @pytest.mark.parametrize(
        "hpc",
        [
            {"TIME": "[[TIME]]", "CORES": "", "MEMORY": "lots"},
            {"ACCOUNT": "[[HPC_ACCOUNT_NAME]]"},
            "not an object",
        ],
    )
    def test_unusable_values_fall_back(self, repo, hpc):
        bundle = make_bundle(repo)
        (bundle.path / "hpc.json").write_text(json.dumps(hpc))
        slurm, source = e2e_inputs.job_resources(bundle.path, None, FALLBACK)
        assert (slurm.mem_mb, slurm.cpus, slurm.time_minutes) == (65536, 8, 720)
        assert set(source.values()) == {"setup.yml"}

    @pytest.mark.parametrize("hpc_file", [None, "missing.json", "../hpc.json"])
    def test_no_usable_hpc_config(self, repo, hpc_file):
        bundle = make_bundle(repo)
        write_steps(bundle.path, [{"HPC_CONFIG_FILE": hpc_file}], {})
        (bundle.path.parent / "hpc.json").write_text(json.dumps({"TIME": "5"}))
        slurm, source = e2e_inputs.job_resources(bundle.path, None, FALLBACK)
        assert slurm.time_minutes == 720
        assert source["time"] == "setup.yml"

    def test_mixed_sources(self, repo):
        bundle = make_bundle(repo)
        write_steps(
            bundle.path,
            [{"NAME": "a", "HPC_CONFIG_FILE": "a.json"}, {"NAME": "b"}],
            {"a.json": {"TIME": "60"}},
        )
        slurm, source = e2e_inputs.job_resources(bundle.path, None, FALLBACK)
        assert slurm.time_minutes == 60 + 720
        assert source["time"] == "hpc.json, setup.yml"

    def test_partial_defaults_keep_built_in_values(self):
        setup = Setup.model_validate({"e2e_defaults": {"slurm": {"cpus": 4}}})
        slurm = setup.e2e_defaults.slurm
        assert (slurm.mem, slurm.cpus, slurm.time) == ("64G", 4, "12:00:00")


class TestInputsFile:
    def test_entry(self, tmp_path, repo, monkeypatch):
        bundle = make_bundle(repo)
        ctx = make_ctx(tmp_path, bundle, slurm={"mem": "32G", "time": "2:00:00"})
        data = e2e_inputs.inputs_file(bundle, ctx)
        entry = data["pipelines"]["pipelines/processing/tool-1.0.0"]
        assert entry["image_digest"] == DIGEST
        assert entry["image"] == ["image", f"docker://{DIGEST}"]
        assert entry["dataset"] == ["openneuro", "ds000001", "1.0.0", "01", "01"]
        # TIME from hpc.json wins; memory from e2e.slurm, CPUs from e2e_defaults.
        assert entry["slurm"] == {"mem_mb": 32768, "cpus": 8, "time_minutes": 60}
        assert entry["slurm_source"] == {
            "mem": "setup.yml",
            "cpus": "setup.yml",
            "time": "hpc.json",
        }
        assert data["skipped"] == {}

    def test_skipped(self, tmp_path, repo):
        bundle = make_bundle(repo)
        data = e2e_inputs.inputs_file(bundle, make_ctx(tmp_path, bundle, e2e=False))
        assert data["pipelines"] == {}
        assert (
            "No end-to-end setup" in data["skipped"]["pipelines/processing/tool-1.0.0"]
        )

    def test_cli(self, tmp_path, repo, monkeypatch):
        make_bundle(repo)
        config_dir = repo / ".nipoppy-pipeline-tools"
        config_dir.mkdir()
        (config_dir / "setup.yml").write_text(
            json.dumps(
                {
                    "pipelines": {
                        "tool": {
                            "e2e": {
                                "data": {
                                    "type": "openneuro",
                                    "dataset_id": "ds000001",
                                    "dataset_version": "1.0.0",
                                },
                                "participant_id": "01",
                            }
                        }
                    }
                }
            )
        )
        monkeypatch.setattr(
            registry, "resolve_digest", lambda image: "sha256:" + "d" * 64
        )
        monkeypatch.chdir(repo)
        output = tmp_path / "inputs.json"
        result = CliRunner().invoke(
            main,
            ["e2e-inputs", "pipelines/processing/tool-1.0.0", "--output", str(output)],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(output.read_text())
        entry = data["pipelines"]["pipelines/processing/tool-1.0.0"]
        assert entry["image_digest"] == "docker.io/example/tool@sha256:" + "d" * 64
        assert entry["dataset"] == ["openneuro", "ds000001", "1.0.0", "01"]

    def test_cli_pipeline_outside_repo(self, tmp_path, repo):
        bundle = make_bundle(repo)
        other = tmp_path / "other"
        other.mkdir()
        result = CliRunner().invoke(
            main, ["e2e-inputs", str(bundle.path), "--repo-root", str(other)]
        )
        assert result.exit_code == 2


class TestSlurmResources:
    @pytest.mark.parametrize(
        ("mem", "mb"), [("100", 100), ("2048K", 2), ("1G", 1024), ("1T", 1048576)]
    )
    def test_mem_mb(self, mem, mb):
        assert SlurmResources(mem=mem).mem_mb == mb

    @pytest.mark.parametrize("field", [{"mem": "3GB"}, {"time": "soon"}, {"cpus": 0}])
    def test_invalid(self, field):
        with pytest.raises(ValidationError):
            SlurmResources(**field)

    def test_merged_over_defaults(self):
        defaults = SlurmResources(mem="16G", cpus=4, time="12:00:00")
        merged = SlurmResources(cpus=8).merged_over(defaults)
        assert (merged.mem, merged.cpus, merged.time) == ("16G", 8, "12:00:00")
        assert merged.time_minutes == 720


class TestProgress:
    def test_lines_on_stderr(self, tmp_path, repo, fake_root, capsys):
        run(tmp_path, repo)
        lines = capsys.readouterr().err.splitlines()
        assert all(line.startswith("[end-to-end] tool 1.0.0: ") for line in lines)
        text = "\n".join(lines)
        for expected in (
            f"image {DIGEST}",
            "fetching the image and openneuro ds000001 1.0.0 01 01",
            "step default: simulation exit code 0 after",
            "step default: running --participant-id 01 --session-id 01",
            "step default: exit code 0 after",
            "step default: tracker status SUCCESS",
        ):
            assert expected in text

    def test_fetch_failure_reported(self, tmp_path, repo, fake_root, capsys):
        (fake_root / "cache-fetch.sh").write_text("#!/bin/sh\necho no >&2\nexit 3\n")
        run(tmp_path, repo)
        assert "didn't run: Couldn't fetch inputs" in capsys.readouterr().err
