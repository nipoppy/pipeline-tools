"""Install a bundle in a temporary Nipoppy study and simulate each of its steps.

Nipoppy's CLI creates the study and installs the bundle and its processing
dependencies. Nipoppy's BIDSification, processing and extraction runners then
render each step with ``simulate=True``. No container runs and nothing is pulled.
"""

from __future__ import annotations

import logging
import subprocess
import warnings
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

from nipoppy.config.main import Config
from nipoppy.container import ContainerHandler
from nipoppy.env import PipelineTypeEnum
from nipoppy.layout import DatasetLayout
from nipoppy.tabular.manifest import Manifest
from nipoppy.utils.utils import load_json
from nipoppy.workflows.bids_conversion import BIDSificationRunner
from nipoppy.workflows.extractor import ExtractionRunner
from nipoppy.workflows.processing_runner import ProcessingRunner
from nipoppy.workflows.services.boutiques import run_bosh_simulate

from nipoppy_pipeline_tools.bundle import CONFIG_FILENAME, Bundle
from nipoppy_pipeline_tools.nipoppy_cli import (
    executable,
    init_study,
    install_pipeline,
)

PARTICIPANT_ID = "01"
SESSION_ID = "01"

RUNNER_CLASSES = {
    PipelineTypeEnum.BIDSIFICATION: BIDSificationRunner,
    PipelineTypeEnum.PROCESSING: ProcessingRunner,
    PipelineTypeEnum.EXTRACTION: ExtractionRunner,
}

# Printed by ``bosh exec simulate`` before the command line.
GENERATED_COMMAND_HEADER = "Generated Command:"

# Pipeline name and version -> variable values from setup.yml.
VariablesFor = Callable[[str, str], dict[str, str]]


class MissingDependencyError(Exception):
    """A processing dependency of an extraction pipeline can't be found."""


@dataclass
class StepResult:
    """Simulation of one pipeline step.

    ``tool_command`` is the command line printed by ``bosh exec simulate``.
    ``container_command`` is the container command Nipoppy built (e.g.
    ``apptainer run --bind ...``), None if the step runs without a container.
    ``error`` is set if the step failed to simulate. ``no_command`` is True for
    a step without descriptor and invocation, which Nipoppy can't run (e.g. a
    pipeline that is only tracked).
    """

    name: str
    invocation_file: str | None = None
    descriptor_file: str | None = None
    tool_command: str | None = None
    container_command: str | None = None
    image: str | None = None
    descriptor: str | None = None
    invocation: str | None = None
    error: str | None = None
    bosh_output: str | None = None
    no_command: bool = False

    @property
    def rendered(self) -> str | None:
        """Return the full command line: container command, image and tool."""
        if self.tool_command is None:
            return None
        parts = [self.container_command, self.image, self.tool_command]
        return " ".join(p for p in parts if p)


@dataclass
class SimulationResult:
    """Simulation of every step of one bundle.

    ``missing_variables`` are variables the bundle declares but setup.yml
    doesn't provide. ``container_uri`` is CONTAINER_INFO.URI as Nipoppy renders
    it. ``error`` is set if the bundle couldn't be installed or
    read, in which case ``steps`` is empty.
    """

    bundle_path: Path
    study_root: Path
    pipeline_version: str
    container_uri: str | None = None
    steps: dict[str, StepResult] = field(default_factory=dict)
    missing_variables: list[str] = field(default_factory=list)
    error: str | None = None


def find_dependency(
    name: str, version: str, bundles: list[Bundle], mirror_root: Path | None
) -> Path | None:
    """Return the directory of processing bundle ``name`` ``version``, or None.

    Bundles of the same repo come first, then the mirror's record files.
    """
    candidates = list(bundles)
    if mirror_root is not None:
        for config in sorted(
            Path(mirror_root).glob(f"records/*/*/files/{CONFIG_FILENAME}")
        ):
            candidates.append(Bundle.from_dir(config.parent))
    for candidate in candidates:
        if (
            candidate.pipeline_type == PipelineTypeEnum.PROCESSING
            and candidate.pipeline_name == name
            and candidate.pipeline_version == version
        ):
            return candidate.path
    return None


def simulate_bundle(
    bundle: Bundle,
    study_root: Path,
    variables_for: VariablesFor,
    bundles: list[Bundle],
    mirror_root: Path | None = None,
) -> SimulationResult:
    """Install ``bundle`` in a new study at ``study_root`` and simulate its steps.

    Every step runs at its analysis level for participant 01, session 01.
    Pipeline variables come only from ``variables_for``; variables it doesn't
    provide are left unset, so their ``[[NAME]]`` stays in the rendered
    command.

    Raises
    ------
    MissingDependencyError
        If an extraction pipeline depends on a processing bundle that is
        neither in ``bundles`` nor in the mirror at ``mirror_root``.
    """
    result = SimulationResult(bundle.path, study_root, bundle.pipeline_version)
    runner_class = RUNNER_CLASSES.get(bundle.pipeline_type)
    if runner_class is None:
        result.error = f"{CONFIG_FILENAME} has no valid PIPELINE_TYPE."
        return result
    try:
        sources = [bundle.path] + _dependency_paths(bundle, bundles, mirror_root)
    except MissingDependencyError:
        raise
    except Exception as error:
        result.error = f"Could not read {CONFIG_FILENAME}: {describe(error)}"
        return result
    with quiet_nipoppy(), _no_host_side_effects():
        try:
            layout = _create_study(study_root)
            for source in sources:
                install_pipeline(study_root, source)
            result.missing_variables = set_variables(
                layout.fpath_config, sources, variables_for
            )
        except Exception as error:
            result.error = f"Could not install the pipeline: {describe(error)}"
            return result
        try:
            steps, result.container_uri = _read_pipeline(
                runner_class, bundle, study_root
            )
        except Exception as error:
            result.error = f"Could not load the pipeline config: {describe(error)}"
            return result
        for step in steps:
            result.steps[step] = _simulate_step(runner_class, bundle, study_root, step)
    return result


def _dependency_paths(
    bundle: Bundle, bundles: list[Bundle], mirror_root: Path | None
) -> list[Path]:
    if bundle.pipeline_type != PipelineTypeEnum.EXTRACTION:
        return []
    config = load_json(bundle.path / CONFIG_FILENAME, allow_json5=True)
    paths = []
    for dependency in config.get("PROC_DEPENDENCIES") or []:
        name, version = dependency.get("NAME"), dependency.get("VERSION")
        path = find_dependency(name, version, bundles, mirror_root)
        if path is None:
            where = "this repo" if mirror_root is None else "this repo or the mirror"
            hint = "" if mirror_root is not None else "; set mirror_path in setup.yml"
            raise MissingDependencyError(
                f"Processing dependency {name} {version} is not in {where}{hint}."
            )
        paths.append(path)
    return paths


def _create_study(study_root: Path):
    # Not the user's ~/.nipoppy config, so the rendered commands don't depend on it.
    init_study(study_root)
    layout = DatasetLayout(dpath_root=study_root)
    Manifest().add_or_update_records(
        {
            Manifest.col_participant_id: PARTICIPANT_ID,
            Manifest.col_visit_id: SESSION_ID,
            Manifest.col_session_id: SESSION_ID,
            Manifest.col_datatype: None,
        }
    ).save_with_backup(layout.fpath_manifest)
    return layout


def set_variables(
    fpath_config: Path, sources: list[Path], variables_for: VariablesFor
) -> list[str]:
    """Set the variables of every installed pipeline from setup.yml.

    Variables setup.yml doesn't provide are removed rather than left null, so
    that Nipoppy renders the command with ``[[NAME]]`` in it instead of
    refusing to run. Returns the missing variables of the first pipeline.
    """
    config = Config.load(fpath_config, apply_substitutions=False)
    missing: list[str] = []
    for index, source in enumerate(sources):
        installed = Bundle.from_dir(source)
        args = (
            installed.pipeline_type,
            installed.pipeline_name,
            installed.pipeline_version,
        )
        declared = config.PIPELINE_VARIABLES.get_variables(*args)
        provided = variables_for(installed.pipeline_name, installed.pipeline_version)
        config.PIPELINE_VARIABLES.set_variables(
            *args, {k: provided[k] for k in declared if k in provided}
        )
        if index == 0:
            missing = sorted(k for k in declared if k not in provided)
    config.save(fpath_config)
    return missing


def _read_pipeline(
    runner_class: type, bundle: Bundle, study_root: Path
) -> tuple[list[str], str | None]:
    """Return the step names and the container URI of the installed pipeline."""
    config = runner_class(
        dpath_root=study_root,
        pipeline_name=bundle.pipeline_name,
        pipeline_version=bundle.pipeline_version,
        simulate=True,
    ).pipeline_config
    return [step.NAME for step in config.STEPS], config.CONTAINER_INFO.URI


def _simulate_step(
    runner_class: type, bundle: Bundle, study_root: Path, step: str
) -> StepResult:
    result = StepResult(step)
    try:
        probe = runner_class(
            dpath_root=study_root,
            pipeline_name=bundle.pipeline_name,
            pipeline_version=bundle.pipeline_version,
            pipeline_step=step,
            simulate=True,
        )
        step_config = probe.pipeline_step_config
        if step_config.DESCRIPTOR_FILE is None and step_config.INVOCATION_FILE is None:
            result.no_command = True
            return result
        if step_config.INVOCATION_FILE is not None:
            result.invocation_file = str(step_config.INVOCATION_FILE)
        if step_config.DESCRIPTOR_FILE is not None:
            result.descriptor_file = str(step_config.DESCRIPTOR_FILE)
        [(participant_id, session_id)] = probe.apply_analysis_level(
            [(PARTICIPANT_ID, SESSION_ID)], step_config.ANALYSIS_LEVEL
        )
        runner = runner_class(
            dpath_root=study_root,
            pipeline_name=bundle.pipeline_name,
            pipeline_version=bundle.pipeline_version,
            pipeline_step=step,
            participant_id=participant_id,
            session_id=session_id,
            simulate=True,
        )
        _capture(runner, result)
        _touch_container(runner, study_root)
        runner.run_setup()
        result.descriptor, result.invocation = runner.run_single(
            participant_id, session_id
        )
    except Exception as error:
        result.error = describe(error)
        if result.bosh_output:
            result.error += f" ({result.bosh_output})"
    return result


def _capture(runner, result: StepResult) -> None:
    """Make ``runner`` record its container command and the simulated command."""
    process_container_config = runner.process_container_config

    def capture_container(*args, **kwargs):
        command, handler = process_container_config(*args, **kwargs)
        result.container_command = command
        return command, handler

    def bosh_runner(
        invocation_str, descriptor_str, bosh_exec_launch_args, run_command, dry_run
    ):
        if "--no-container" in bosh_exec_launch_args:
            result.container_command = None
        elif "--imagepath" in bosh_exec_launch_args:
            index = bosh_exec_launch_args.index("--imagepath")
            result.image = bosh_exec_launch_args[index + 1]
        return run_bosh_simulate(
            invocation_str=invocation_str,
            descriptor_str=descriptor_str,
            bosh_exec_launch_args=bosh_exec_launch_args,
            run_command=_capturing_run_command(result),
            dry_run=dry_run,
        )

    runner.process_container_config = capture_container
    runner.bosh_runner = bosh_runner


def _capturing_run_command(result: StepResult):
    def run_command(command, **kwargs):
        args = [str(arg) for arg in command]
        args[0] = executable(args[0])
        process = subprocess.run(args, capture_output=True, text=True)
        if process.returncode != 0:
            detail = (process.stderr or process.stdout).strip().splitlines()
            result.bosh_output = detail[-1] if detail else None
            raise subprocess.CalledProcessError(process.returncode, args)
        result.tool_command = _generated_command(process.stdout)
        return process

    return run_command


def _generated_command(stdout: str) -> str:
    _, header, after = stdout.partition(GENERATED_COMMAND_HEADER)
    return (after if header else stdout).strip()


def _touch_container(runner, study_root: Path) -> None:
    """Create an empty container image file so the runner finds the image.

    Only inside the study, so nothing else is written.
    """
    fpath = runner.pipeline_config.CONTAINER_INFO.FILE
    if fpath is None:
        return
    fpath = Path(fpath).resolve()
    if fpath.is_relative_to(study_root.resolve()) and not fpath.exists():
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.touch()


@contextmanager
def _no_host_side_effects() -> Iterator[None]:
    """Stop Nipoppy from needing a container engine or creating bind paths.

    ``fix_bind_args`` creates missing bind directories, which could be outside
    the study (e.g. variable values that only exist on the end-to-end VM).
    """
    with ExitStack() as stack:
        for name in ("check_command_exists", "fix_bind_args"):
            stack.enter_context(
                mock.patch.object(ContainerHandler, name, lambda self: None)
            )
        yield


@contextmanager
def quiet_nipoppy() -> Iterator[None]:
    """Silence Nipoppy's console logging and warnings; drop added log handlers.

    A filter is used rather than handler levels, since every Nipoppy workflow
    resets the level of its console handler.
    """
    logger = logging.getLogger("nipoppy")
    handlers = list(logger.handlers)
    for handler in handlers:
        handler.addFilter(_drop_record)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        for handler in list(logger.handlers):
            if handler not in handlers:
                handler.close()
                logger.removeHandler(handler)
        for handler in handlers:
            handler.removeFilter(_drop_record)


def _drop_record(record: logging.LogRecord) -> bool:
    return False


def describe(error: BaseException) -> str:
    """Return the error as ``Type: message``."""
    message = str(error).strip() or type(error).__name__
    return f"{type(error).__name__}: {message}"
