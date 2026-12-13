"""The ``end-to-end/*`` checks.

On the end-to-end runner, the bundle is installed in a fresh Nipoppy study over
a cached OpenNeuro dataset and a cached container image, then run twice:
first with ``--simulate`` for every participant and session, then for real on
the configured participant and session, step by step. The tracker runs
afterwards. This happens once per bundle, on the first check; the checks only
read its outcome.
"""

from __future__ import annotations

import os
import re
import sys
import traceback
from collections.abc import Callable
from pathlib import Path

from nipoppy_pipeline_tools.bundle import Bundle
from nipoppy_pipeline_tools.config import EndToEndSetup
from nipoppy_pipeline_tools.findings import Finding, StepRun
from nipoppy_pipeline_tools.tiers.base import (
    CheckContext,
    SkipCheck,
    SkipTier,
    register_check,
)
from nipoppy_pipeline_tools.tiers.common import container_uri
from nipoppy_pipeline_tools.tiers.end_to_end import inputs, run

# Names between double brackets, e.g. [[NIPOPPY_DPATH_BIDS]].
PLACEHOLDER = re.compile(r"\[\[[A-Za-z_]\w*\]\]")
# Most files and placeholders named in one finding message.
MAX_LISTED = 10
CACHE_ATTRIBUTE = "_end_to_end_executions"


@register_check("end-to-end/simulate-all")
def check_simulate_all(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report a run that couldn't start, or each step whose full simulation fails."""
    execution = _execution(bundle, ctx)
    if execution.error is not None:
        return [Finding("end-to-end/simulate-all", execution.error)]
    return [
        Finding(
            "end-to-end/simulate-all",
            f"Step {step}: simulating all participants and sessions exited with "
            f"code {result.exit_code}; see {execution.relative_log(result)}.",
            subject=step,
        )
        for step, result in execution.simulations.items()
        if result.exit_code != 0
    ]


@register_check("end-to-end/run")
def check_run(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report each step whose real run fails or times out."""
    execution = _ran(bundle, ctx)
    findings = []
    for step, result in execution.runs.items():
        if result.timed_out:
            reason = f"timed out after {_timeout_minutes(bundle, ctx)} minutes"
        elif result.exit_code != 0:
            reason = f"exited with code {result.exit_code}"
        else:
            continue
        findings.append(
            Finding(
                "end-to-end/run",
                f"Step {step} {reason}; see {execution.relative_log(result)}.",
                subject=step,
            )
        )
    return findings


@register_check("end-to-end/tracker")
def check_tracker(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report each step whose tracker status isn't SUCCESS."""
    execution = _ran(bundle, ctx)
    if not execution.tracker:
        raise SkipCheck("No step has a tracker config file.")
    return [
        Finding(
            "end-to-end/tracker",
            f"Step {step}: tracker status is {status}, not {run.STATUS_SUCCESS}.",
            subject=step,
        )
        for step, status in execution.tracker.items()
        if status != run.STATUS_SUCCESS
    ]


@register_check("end-to-end/log-placeholders")
def check_log_placeholders(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report [[...]] placeholders that are left in the logs."""
    execution = _ran(bundle, ctx)
    findings = []
    # Only the captured output: Nipoppy's own logs (nipoppy-*/) also hold its
    # debug messages, e.g. the descriptor.
    for log in sorted(execution.log_dir.glob("*.log")):
        found = sorted(set(PLACEHOLDER.findall(log.read_text(errors="replace"))))
        if found:
            shown = ", ".join(found[:MAX_LISTED])
            more = (
                f" and {len(found) - MAX_LISTED} more"
                if len(found) > MAX_LISTED
                else ""
            )
            name = log.relative_to(execution.work_dir).as_posix()
            findings.append(
                Finding(
                    "end-to-end/log-placeholders",
                    f"{name} has unresolved placeholders: {shown}{more}.",
                    subject=name,
                )
            )
    return findings


@register_check("end-to-end/runtime")
def check_runtime(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Compare each step's runtime with the TIME of its hpc.json."""
    execution = _ran(bundle, ctx)
    findings = []
    compared = False
    for step, result in execution.runs.items():
        limit = execution.steps[step].hpc_time_seconds
        if limit is None:
            continue
        compared = True
        if result.runtime_seconds > limit:
            findings.append(
                Finding(
                    "end-to-end/runtime",
                    f"Step {step} took {result.runtime_seconds / 60:.1f} minutes, "
                    f"more than the {limit / 60:.1f} minutes of TIME in its HPC "
                    "config.",
                    subject=step,
                )
            )
    if not compared:
        raise SkipCheck("No run step has an HPC config with a readable TIME.")
    return findings


@register_check("end-to-end/outputs")
def check_outputs(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """List output files that no tracker path covers."""
    execution = _ran(bundle, ctx)
    if execution.untracked is None:
        raise SkipCheck("No step has a tracker config file.")
    ctx.extras["untracked_outputs"] = execution.untracked
    if not execution.untracked:
        return []
    shown = execution.untracked[:MAX_LISTED]
    if len(execution.untracked) > MAX_LISTED:
        shown.append(f"... and {len(execution.untracked) - MAX_LISTED} more")
    return [
        Finding(
            "end-to-end/outputs",
            f"{len(execution.untracked)} output file(s) aren't covered by the "
            "tracker paths:\n" + "\n".join(shown),
        )
    ]


def _ran(bundle: Bundle, ctx: CheckContext) -> run.Execution:
    """Return the execution, or raise SkipCheck if nothing ran for real."""
    execution = _execution(bundle, ctx)
    if execution.error is not None:
        raise SkipCheck(f"The run didn't start: {execution.error}")
    if execution.blocked:
        raise SkipCheck("A simulation failed, so nothing ran for real.")
    return execution


def _execution(bundle: Bundle, ctx: CheckContext) -> run.Execution:
    """Run the bundle once per tier run and return the shared outcome.

    Raises SkipTier if the tier can't run on this bundle.
    """
    cache = ctx.__dict__.setdefault(CACHE_ATTRIBUTE, {})
    key = str(bundle.path.resolve())
    cached = cache.get(key)
    if cached is not None and cached.extras is ctx.extras:
        return cached
    setup = _setup(bundle, ctx)
    digest = inputs.image_digest(bundle, ctx)
    if ctx.work_dir is None:
        raise SkipTier("No work directory was given.")
    work_dir = Path(ctx.work_dir)
    log_dir = work_dir / run.LOGS_DIRNAME
    execution = run.Execution(work_dir=work_dir, log_dir=log_dir, extras=ctx.extras)
    progress = _progress_printer(bundle)
    progress(f"image {digest}")
    try:
        _execute(execution, bundle, ctx, setup, digest, progress)
    except Exception as error:
        # Reported once, by simulate-all; the other checks then skip.
        traceback.print_exc(file=sys.stderr)
        execution.error = f"Internal error: {run.describe(error)}"
    cache[key] = execution
    if execution.error is not None:
        progress(f"didn't run: {execution.error}")
    elif execution.blocked:
        progress("a simulation failed, so nothing ran for real")
    return execution


def _progress_printer(bundle: Bundle) -> Callable[[str], None]:
    """Return a function that prints a progress line about ``bundle`` to stderr."""
    prefix = f"[end-to-end] {bundle.pipeline_name} {bundle.pipeline_version}:"

    def progress(message: str) -> None:
        print(f"{prefix} {message}", file=sys.stderr, flush=True)

    return progress


def _outcome(result: run.ProcessRun) -> str:
    """Return the exit code, runtime and peak memory of ``result`` as text."""
    ended = "timed out" if result.timed_out else f"exit code {result.exit_code}"
    return (
        f"{ended} after {result.runtime_seconds / 60:.1f} min, "
        f"peak memory {result.peak_memory_mb / 1024:.1f} GB"
    )


def _setup(bundle: Bundle, ctx: CheckContext) -> EndToEndSetup:
    """Return the bundle's end-to-end setup, or raise SkipTier."""
    if run.CACHE_FETCH_ENV not in os.environ:
        raise SkipTier("Not on the end-to-end runner.")
    return inputs.setup_for(bundle, ctx)


def _timeout_minutes(bundle: Bundle, ctx: CheckContext) -> int:
    setup = _setup(bundle, ctx)
    return setup.timeout_minutes or ctx.config.setup.e2e_defaults.timeout_minutes


def _execute(
    execution: run.Execution,
    bundle: Bundle,
    ctx: CheckContext,
    setup: EndToEndSetup,
    digest: str,
    progress: Callable[[str], None],
) -> None:
    """Fetch, build the study, simulate, run and track; fill ``execution``.

    Calls ``progress`` with a message at each stage.
    """
    data = setup.data
    execution.extras.update(
        dataset=f"{data.type}:{data.dataset_id}@{data.dataset_version}",
        participant_id=setup.participant_id,
        image_digest=digest,
    )
    if setup.session_id is not None:
        execution.extras["session_id"] = setup.session_id
    try:
        uri = container_uri(bundle, ctx)
    except SkipCheck:
        uri = None
    if uri:
        execution.extras["image"] = uri
    timeout = _timeout_minutes(bundle, ctx) * 60
    image_args, dataset_args = inputs.fetch_args(setup, digest)
    progress(f"fetching the image and {' '.join(dataset_args)}")
    try:
        sif = run.cache_fetch(*image_args)
        dataset_root = run.cache_fetch(*dataset_args)
    except run.FetchError as error:
        execution.error = f"Couldn't fetch inputs: {error}"
        return
    pipeline_setup = ctx.config.setup.for_pipeline(
        bundle.pipeline_name, bundle.pipeline_version
    )
    progress("creating the study")
    try:
        study = run.create_study(
            bundle,
            setup,
            run.mounted_variables(pipeline_setup.variables),
            dataset_root,
            sif,
            execution.work_dir / run.STUDY_DIRNAME,
        )
    except Exception as error:
        execution.error = f"Couldn't create the study: {run.describe(error)}"
        return
    execution.steps = study.steps
    if study.container_override is not None:
        progress(f"{study.container_override}; using the cached image's path instead")
    names = setup.steps if setup.steps is not None else list(study.steps)
    unknown = [n for n in [*names, *setup.invocation_overrides] if n not in study.steps]
    if unknown:
        execution.error = (
            f"Steps {sorted(set(unknown))} aren't steps of the bundle with a command "
            f"(steps: {list(study.steps)})."
        )
        return

    for step in names:
        progress(f"step {step}: simulating every participant and session")
        result = run.run_logged(
            run.nipoppy_args("process", study.root, bundle, step, "--simulate"),
            execution.log_dir / f"simulate-{step}.log",
            timeout,
            run.nipoppy_log_dir(study.root),
        )
        execution.simulations[step] = result
        if result.exit_code != 0:
            execution.add_log_excerpt(result)
        progress(f"step {step}: simulation {_outcome(result)}")
    if any(r.exit_code != 0 for r in execution.simulations.values()):
        execution.blocked = True
        return

    steps_extra: dict[str, StepRun] = {}
    execution.extras["steps"] = steps_extra
    for step in names:
        overrides = setup.invocation_overrides.get(step, {})
        undo = None
        if overrides:
            invocation_file = study.steps[step].invocation_file
            if invocation_file is None:
                execution.error = f"Step {step} has overrides but no invocation file."
                return
            undo = run.merge_invocation(study.bundle_dir / invocation_file, overrides)
        progress(f"step {step}: running {' '.join(run.participant_args(setup))}")
        try:
            result = run.run_logged(
                run.nipoppy_args(
                    "process", study.root, bundle, step, *run.participant_args(setup)
                ),
                execution.log_dir / f"{step}.log",
                timeout,
                run.nipoppy_log_dir(study.root),
            )
        finally:
            if undo is not None:
                undo()
        execution.runs[step] = result
        if result.exit_code != 0:
            execution.add_log_excerpt(result)
        progress(f"step {step}: {_outcome(result)}")
        steps_extra[step] = StepRun(
            exit_code=result.exit_code,
            runtime_seconds=result.runtime_seconds,
            peak_memory_mb=result.peak_memory_mb,
            log_path=execution.relative_log(result),
            timed_out=result.timed_out,
            invocation_overrides=overrides,
        )
    if study.output_dir.is_dir():
        execution.extras["output_dir"] = study.output_dir.relative_to(
            study.root
        ).as_posix()
        execution.extras["output_files"] = run.output_files(study.output_dir)

    for step in names:
        if study.steps[step].tracker_paths is None:
            continue
        progress(f"step {step}: tracking")
        result = run.run_logged(
            run.nipoppy_args(
                "track-processing",
                study.root,
                bundle,
                step,
                *run.participant_args(setup),
            ),
            execution.log_dir / f"tracker-{step}.log",
            timeout,
            # No nipoppy_logs: the tracker writes no log file of its own.
        )
        if result.exit_code != 0:
            execution.tracker[step] = (
                f"unavailable (the tracker exited with code {result.exit_code}; "
                f"see {execution.relative_log(result)})"
            )
        else:
            execution.tracker[step] = run.read_status(study, bundle, step, setup)
        progress(f"step {step}: tracker status {execution.tracker[step]}")
    tracked = [p for s in names for p in study.steps[s].tracker_paths or []]
    if execution.tracker:
        execution.untracked = run.untracked_files(study.output_dir, tracked)
