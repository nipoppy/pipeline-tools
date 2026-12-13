"""Fetch inputs, build a Nipoppy study and run a bundle's steps for real.

The study is a fresh Nipoppy study whose ``bids`` directory is a symlink to the
read-only dataset root. Nipoppy only reads it: its outputs, tables and working
files are written inside the study. The cached container image is used by
setting ``CONTAINER_INFO.FILE`` in the study's installed copy of the bundle.
Nipoppy runs as a subprocess (its CLI), so a crash or timeout is contained.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nipoppy.env import PipelineTypeEnum
from nipoppy.layout import DatasetLayout
from nipoppy.tabular.processing_status import ProcessingStatusTable
from nipoppy.utils.utils import load_json
from nipoppy.workflows.processing_runner import ProcessingRunner

from nipoppy_pipeline_tools.bundle import CONFIG_FILENAME, Bundle
from nipoppy_pipeline_tools.config import (
    E2E_MOUNT_ROOT,
    EndToEndSetup,
    SlurmResources,
    parse_hpc_time,
)
from nipoppy_pipeline_tools.nipoppy_cli import (
    LAYOUT_ARGS,
    executable,
    init_study,
    install_pipeline,
    nipoppy_env,
)
from nipoppy_pipeline_tools.tiers.common import (
    describe,
    quiet_nipoppy,
    set_variables,
    simulated_runner,
)
from nipoppy_pipeline_tools.tiers.end_to_end import hpc

CACHE_FETCH_ENV = "PIPELINE_TOOLS_CACHE_FETCH"
MOUNT_ROOT_ENV = "PIPELINE_TOOLS_MOUNT_ROOT"
# Last line of a step log when Nipoppy wrote no log file during the step.
MISSING_NIPOPPY_LOGS = "[pipeline-tools] no Nipoppy log files under"
STUDY_DIRNAME = "study"
LOGS_DIRNAME = "logs"
# Seconds between SIGTERM and SIGKILL when a step times out.
TERMINATE_GRACE_SECONDS = 30
POLL_SECONDS = 0.2
TIMEOUT_EXIT_CODE = 124
# Nipoppy warns while loading a config that a placeholder like
# [[NIPOPPY_BIDS_SESSION_ID]] can't be replaced yet, and quotes the whole
# config. The run replaces it later; a placeholder left in a command is still
# in the logs, where end-to-end/log-placeholders finds it.
# The end of a failed step's log that the report keeps: enough for Nipoppy's
# summary of the command it ran and the end of a traceback before it.
LOG_EXCERPT_LINES = 60
LOG_EXCERPT_LINE_CHARS = 500
IGNORED_NIPOPPY_WARNING = "ignore:Unable to replace:UserWarning:nipoppy.utils.utils"
STATUS_SUCCESS = ProcessingStatusTable.status_success


class FetchError(Exception):
    """The cache-fetch command failed or printed no usable path."""


@dataclass
class ProcessRun:
    """Outcome of one subprocess. ``exit_code`` is 124 if it timed out."""

    exit_code: int
    runtime_seconds: float
    peak_memory_mb: float
    timed_out: bool
    log: Path


@dataclass
class StepInfo:
    """What the checks need to know about one step of the installed bundle.

    ``tracker_paths`` are the tracker's paths for the configured participant
    and session, None if the step has no tracker.
    """

    name: str
    invocation_file: str | None = None
    tracker_paths: list[str] | None = None
    hpc_time_seconds: float | None = None


@dataclass
class Study:
    """The study created for the run."""

    root: Path
    bundle_dir: Path
    output_dir: Path
    fpath_processing_status: Path
    steps: dict[str, StepInfo]
    # Why CONTAINER_INFO.FILE was replaced by the cached image's path, or None
    # if the image is linked where the pipeline expects it.
    container_override: str | None = None


@dataclass
class Execution:
    """Everything the end-to-end run produced, shared by the tier's checks.

    ``error`` is set if the run couldn't start (fetch, study or step
    selection). ``blocked`` is set if a simulation failed, so nothing ran for
    real. ``tracker`` maps steps with a tracker to their status, or to a message
    if the status couldn't be read. ``untracked`` is None if it couldn't be
    computed (no step has a tracker).
    """

    work_dir: Path
    log_dir: Path
    extras: dict[str, Any]
    error: str | None = None
    blocked: bool = False
    steps: dict[str, StepInfo] = field(default_factory=dict)
    simulations: dict[str, ProcessRun] = field(default_factory=dict)
    runs: dict[str, ProcessRun] = field(default_factory=dict)
    tracker: dict[str, str] = field(default_factory=dict)
    untracked: list[str] | None = None

    def relative_log(self, run: ProcessRun) -> str:
        """Return the log path relative to the work directory."""
        return run.log.relative_to(self.work_dir).as_posix()

    def add_log_excerpt(self, run: ProcessRun) -> None:
        """Add the end of the log of the failed ``run`` to ``log_excerpts``."""
        path, text = log_excerpt(run)
        relative = path.relative_to(self.work_dir).as_posix()
        self.extras.setdefault("log_excerpts", {})[relative] = text


def log_excerpt(run: ProcessRun) -> tuple[Path, str]:
    """Return the log of ``run`` to quote, and its last lines.

    The log is Nipoppy's own log of the step, if it wrote one, else the
    captured output. Lines longer than LOG_EXCERPT_LINE_CHARS are cut.
    """
    nipoppy_dir = run.log.with_name(f"nipoppy-{run.log.stem}")
    logs = sorted(
        nipoppy_dir.rglob("*.log") if nipoppy_dir.is_dir() else [],
        key=lambda p: p.stat().st_mtime_ns,
    )
    path = logs[-1] if logs else run.log
    lines = path.read_text(errors="replace").splitlines()[-LOG_EXCERPT_LINES:]
    limit = LOG_EXCERPT_LINE_CHARS
    return path, "\n".join(
        line if len(line) <= limit else line[: limit - 3] + "..." for line in lines
    )


def cache_fetch(*args: str) -> Path:
    """Run the cache-fetch command with ``args`` and return the path it prints.

    Raises FetchError if the command fails or the path doesn't exist.
    """
    command = shlex.split(os.environ[CACHE_FETCH_ENV]) + list(args)
    what = " ".join(args[:2])
    try:
        process = subprocess.run(command, capture_output=True, text=True)
    except OSError as error:
        raise FetchError(f"{what}: {describe(error)}") from error
    lines = process.stdout.strip().splitlines()
    if process.returncode != 0 or not lines:
        detail = (process.stderr.strip().splitlines() or ["no output"])[-1]
        raise FetchError(f"{what} failed ({process.returncode}): {detail}")
    path = Path(lines[-1].strip())
    if not path.exists():
        raise FetchError(f"{what} printed {path}, which doesn't exist.")
    return path


def mounted_variables(variables: dict[str, str]) -> dict[str, str]:
    """Return ``variables`` with paths moved to $PIPELINE_TOOLS_MOUNT_ROOT.

    A value that is /opt/pipeline-tools or starts with /opt/pipeline-tools/ gets
    that prefix replaced. Other values, and all values if the variable isn't
    set, are returned unchanged.
    """
    root = os.environ.get(MOUNT_ROOT_ENV, "").rstrip("/")
    prefix = str(E2E_MOUNT_ROOT)
    if not root:
        return dict(variables)
    return {
        name: root + value[len(prefix) :]
        if value == prefix or value.startswith(prefix + "/")
        else value
        for name, value in variables.items()
    }


def strip_trailing_whitespace(path: Path) -> None:
    """Remove the whitespace at the end of each line of ``path``, in place."""
    # Nipoppy pads every line to COLUMNS (10000, see nipoppy_cli.CONSOLE_ENV).
    stripped = path.with_name(path.name + ".partial")
    with path.open("rb") as source, stripped.open("wb") as target:
        for line in source:
            end = b"\n" if line.endswith(b"\n") else b""
            target.write(line.rstrip(b" \t\r\n") + end)
    stripped.replace(path)


def nipoppy_log_dir(study_root: Path) -> Path:
    """Return the directory where Nipoppy writes its own logs for ``study_root``."""
    return DatasetLayout(dpath_root=study_root).dpath_logs


def _log_files(directory: Path | None) -> dict[Path, tuple[int, int]]:
    """Return the size and modification time of each file under ``directory``."""
    if directory is None or not directory.is_dir():
        return {}
    return {
        path: (stat.st_size, stat.st_mtime_ns)
        for path in directory.rglob("*")
        if path.is_file() and not path.is_symlink() and (stat := path.stat())
    }


def _copy_changed_logs(
    directory: Path, before: dict[Path, tuple[int, int]], target: Path
) -> int:
    """Copy the files under ``directory`` that are new or changed since ``before``.

    They go into ``target``, with their paths relative to the deepest directory
    they all share, e.g. ``target/x.log`` for one file in ``nipoppy/process/a/``.
    Returns the number of files copied.
    """
    changed = [
        p for p, state in _log_files(directory).items() if before.get(p) != state
    ]
    if not changed:
        return 0
    shared = Path(os.path.commonpath([p.parent for p in changed]))
    for path in changed:
        copy = target / path.relative_to(shared)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copy)
    return len(changed)


def run_logged(
    args: list[str],
    log: Path,
    timeout_seconds: float,
    nipoppy_logs: Path | None = None,
) -> ProcessRun:
    """Run ``args`` with output in ``log``; kill its process group at the timeout.

    Trailing whitespace is removed from each line of ``log`` afterwards. Files
    that the command wrote or changed under ``nipoppy_logs`` are copied to the
    directory ``nipoppy-<log name without .log>`` next to ``log``; if there are
    none, ``log`` ends with a line saying so.

    Peak memory is the child's own ``ru_maxrss`` from ``wait4``.
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    before = _log_files(nipoppy_logs)
    env = nipoppy_env()
    env["PYTHONWARNINGS"] = ",".join(
        filter(None, [env.get("PYTHONWARNINGS"), IGNORED_NIPOPPY_WARNING])
    )
    start = time.monotonic()
    timed_out = False
    with log.open("wb") as handle:
        process = subprocess.Popen(
            args,
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        while True:
            pid, status, usage = os.wait4(process.pid, os.WNOHANG)
            if pid:
                break
            if time.monotonic() - start > timeout_seconds:
                timed_out = True
                status, usage = _terminate(process)
                break
            time.sleep(POLL_SECONDS)
    process.returncode = 0  # already reaped by wait4
    strip_trailing_whitespace(log)
    if nipoppy_logs is not None and not _copy_changed_logs(
        nipoppy_logs, before, log.with_name(f"nipoppy-{log.stem}")
    ):
        # Nipoppy may have moved its logs, or failed before opening them.
        with log.open("a") as handle:
            handle.write(f"{MISSING_NIPOPPY_LOGS} {nipoppy_logs}\n")
    exit_code = TIMEOUT_EXIT_CODE if timed_out else os.waitstatus_to_exitcode(status)
    return ProcessRun(
        exit_code=exit_code,
        runtime_seconds=round(time.monotonic() - start, 3),
        peak_memory_mb=round(usage.ru_maxrss / 1024, 1),  # kilobytes on Linux
        timed_out=timed_out,
        log=log,
    )


def _terminate(process: subprocess.Popen) -> tuple[int, Any]:
    """Stop the process group: SIGTERM, then SIGKILL after a grace period."""
    for sig, grace in ((signal.SIGTERM, TERMINATE_GRACE_SECONDS), (signal.SIGKILL, 0)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        start = time.monotonic()
        while True:
            pid, status, usage = os.wait4(process.pid, os.WNOHANG)
            if pid:
                return status, usage
            if time.monotonic() - start >= grace:
                break
            time.sleep(POLL_SECONDS)
    _, status, usage = os.wait4(process.pid, 0)
    return status, usage


def nipoppy_args(
    command: str, study_root: Path, bundle: Bundle, step: str, *extra: str
) -> list[str]:
    """Return a Nipoppy CLI command line for ``bundle``'s ``step``."""
    return [
        executable("nipoppy"),
        command,
        "--study",
        str(study_root),
        "--pipeline",
        bundle.pipeline_name,
        "--pipeline-version",
        bundle.pipeline_version,
        "--pipeline-step",
        step,
        *LAYOUT_ARGS,
        *extra,
    ]


def participant_args(setup: EndToEndSetup) -> list[str]:
    """Return the participant and session options of the configured run."""
    args = ["--participant-id", setup.participant_id]
    if setup.session_id is not None:
        args += ["--session-id", setup.session_id]
    return args


def create_study(
    bundle: Bundle,
    setup: EndToEndSetup,
    variables: dict[str, str],
    dataset_root: Path,
    sif: Path,
    study_root: Path,
) -> Study:
    """Create a study at ``study_root`` with ``bundle`` installed.

    An existing ``study_root`` is replaced. ``bids`` is a symlink to
    ``dataset_root``. ``sif`` is linked where the bundle's
    ``CONTAINER_INFO.FILE`` points, if that is under the study's ``containers``
    directory; otherwise the installed ``config.json`` gets ``sif`` as its
    container file, and ``Study.container_override`` says why. Raises
    NipoppyCLIError if Nipoppy can't create the study or install the bundle.
    """
    if study_root.is_symlink() or study_root.is_file():
        study_root.unlink()
    elif study_root.exists():
        shutil.rmtree(study_root)
    init_study(study_root, "--bids-source", str(dataset_root))
    install_pipeline(study_root, bundle.path)
    layout = DatasetLayout(dpath_root=study_root)
    with quiet_nipoppy():
        set_variables(layout.fpath_config, [bundle.path], lambda *_: variables)
        bundle_dir = layout.get_dpath_pipeline_bundle(
            PipelineTypeEnum.PROCESSING, bundle.pipeline_name, bundle.pipeline_version
        )
        override = _link_container(
            bundle_dir / CONFIG_FILENAME, bundle, layout.dpath_containers, sif
        )
        if override is not None:
            _set_container_file(bundle_dir / CONFIG_FILENAME, sif)
        return Study(
            root=study_root,
            bundle_dir=bundle_dir,
            output_dir=layout.get_dpath_pipeline_output(
                bundle.pipeline_name, bundle.pipeline_version
            ),
            fpath_processing_status=layout.fpath_processing_status,
            steps=read_steps(study_root, bundle, bundle_dir, setup),
            container_override=override,
        )


def _link_container(
    fpath_config: Path, bundle: Bundle, containers: Path, sif: Path
) -> str | None:
    """Link ``sif`` where ``CONTAINER_INFO.FILE`` in ``fpath_config`` points.

    Returns None once linked, or the reason it can't be: the file isn't set,
    uses other placeholders than the containers folder, name and version, or
    isn't under ``containers``, which must be a directory of the study.
    """
    file = (load_json(fpath_config, allow_json5=True).get("CONTAINER_INFO") or {}).get(
        "FILE"
    )
    if not isinstance(file, str) or not file:
        return "CONTAINER_INFO.FILE isn't set"
    # Filled in as Nipoppy documents them for pipeline configs, without its
    # Python API.
    resolved = (
        file.replace("[[NIPOPPY_DPATH_CONTAINERS]]", str(containers))
        .replace("[[PIPELINE_NAME]]", bundle.pipeline_name)
        .replace("[[PIPELINE_VERSION]]", bundle.pipeline_version)
    )
    if "[[" in resolved:
        return f"CONTAINER_INFO.FILE ({file}) uses other placeholders"
    link = Path(resolved)
    if (
        containers.is_symlink()
        or not containers.is_dir()
        or not link.is_absolute()
        or ".." in link.parts
        or not link.is_relative_to(containers)
        or link == containers
    ):
        return f"CONTAINER_INFO.FILE ({file}) isn't in the study's containers folder"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to(sif)
    return None


def _set_container_file(fpath_config: Path, sif: Path) -> None:
    config = load_json(fpath_config, allow_json5=True)
    config.setdefault("CONTAINER_INFO", {})["FILE"] = str(sif)
    fpath_config.write_text(json.dumps(config, indent=2) + "\n")


def read_steps(
    study_root: Path, bundle: Bundle, bundle_dir: Path, setup: EndToEndSetup
) -> dict[str, StepInfo]:
    """Return info on every step of the installed bundle that has a command."""
    infos = {}
    hpc_configs = hpc.step_resources(bundle_dir)
    for step in _runner(study_root, bundle).pipeline_config.STEPS:
        if step.DESCRIPTOR_FILE is None and step.INVOCATION_FILE is None:
            continue
        runner = _runner(study_root, bundle, step.NAME)
        info = StepInfo(step.NAME, invocation_file=step.INVOCATION_FILE)
        if step.TRACKER_CONFIG_FILE is not None:
            tracker = runner.process_template_json(
                runner.tracker_config.model_dump(mode="json"),
                participant_id=setup.participant_id,
                session_id=setup.session_id or "*",
            )
            info.tracker_paths = [str(p) for p in tracker["PATHS"]]
        hpc_time = hpc_configs.get(step.NAME, SlurmResources()).time
        info.hpc_time_seconds = parse_hpc_time(hpc_time) if hpc_time else None
        infos[step.NAME] = info
    return infos


def _runner(study_root: Path, bundle: Bundle, step: str | None = None):
    return simulated_runner(ProcessingRunner, bundle, study_root, pipeline_step=step)


def merge_invocation(fpath: Path, overrides: dict[str, Any]) -> Callable[[], None]:
    """Merge ``overrides`` into the invocation file; return a function undoing it."""
    original = fpath.read_bytes()
    data = load_json(fpath, allow_json5=True)
    data.update(overrides)
    fpath.write_text(json.dumps(data, indent=2) + "\n")
    return lambda: fpath.write_bytes(original)


def read_status(study: Study, bundle: Bundle, step: str, setup: EndToEndSetup) -> str:
    """Return the tracker status of ``step`` for the configured participant."""
    if not study.fpath_processing_status.exists():
        return "no processing status file was written"
    table = ProcessingStatusTable.load(study.fpath_processing_status)
    mask = (
        (table[table.col_pipeline_name] == bundle.pipeline_name)
        & (table[table.col_pipeline_version] == bundle.pipeline_version)
        & (table[table.col_pipeline_step] == step)
        & (
            table[table.col_participant_id].astype(str).str.removeprefix("sub-")
            == setup.participant_id.removeprefix("sub-")
        )
    )
    if setup.session_id is not None:
        sessions = table[table.col_session_id].astype(str).str.removeprefix("ses-")
        mask &= sessions == setup.session_id.removeprefix("ses-")
    statuses = sorted(set(table.loc[mask, table.col_status]))
    return ", ".join(statuses) if statuses else "no status recorded"


def output_files(output_dir: Path) -> list[str]:
    """Return the files and symlinks under ``output_dir``, relative to it, sorted."""
    return sorted(
        p.relative_to(output_dir).as_posix()
        for p in output_dir.rglob("*")
        if p.is_file() or p.is_symlink()
    )


def untracked_files(output_dir: Path, tracked_paths: list[str]) -> list[str]:
    """Return files under ``output_dir`` not covered by ``tracked_paths``.

    A path is a glob relative to ``output_dir``; a directory covers its files.
    """
    covered: set[Path] = set()
    for pattern in tracked_paths:
        for match in output_dir.glob(pattern):
            covered.add(match)
            if match.is_dir():
                covered.update(match.rglob("*"))
    return sorted(
        p.relative_to(output_dir).as_posix()
        for p in output_dir.rglob("*")
        if (p.is_file() or p.is_symlink()) and p not in covered
    )
