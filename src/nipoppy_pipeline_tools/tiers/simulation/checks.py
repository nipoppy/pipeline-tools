"""The ``simulation/*`` checks.

The bundle is installed in a temporary Nipoppy study under the work directory
and every step is rendered with Nipoppy's simulate mode for participant 01,
session 01; no container runs. The simulation runs once per bundle and is
shared by the checks of this tier.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections import OrderedDict
from pathlib import Path

from nipoppy.pipeline_validation import PIPELINE_TYPE_TO_CLASS
from nipoppy.utils.utils import apply_substitutions_to_json, load_json

from nipoppy_pipeline_tools.bundle import CONFIG_FILENAME, Bundle, relative_path
from nipoppy_pipeline_tools.findings import Finding
from nipoppy_pipeline_tools.tiers.base import (
    CheckContext,
    SkipCheck,
    SkipTier,
    register_check,
)
from nipoppy_pipeline_tools.tiers.simulation import registry
from nipoppy_pipeline_tools.tiers.simulation.diff import (
    diff_commands,
    normalize_command,
)
from nipoppy_pipeline_tools.tiers.simulation.study import (
    MissingDependencyError,
    SimulationResult,
    StepResult,
    simulate_bundle,
)

NIPOPPY_PLACEHOLDER = re.compile(r"\[\[NIPOPPY_\w*\]\]")
VARIABLE = re.compile(r"\[\[(?!NIPOPPY_)(\w+)\]\]")
SIMULATION_DIRNAME = "simulation"
# Simulations kept in memory, so the checks of a tier share one per bundle.
CACHE_SIZE = 8
# Most diff lines shown in the command-diff finding message.
MAX_DIFF_LINES = 10
COMMAND_PARTS = {"container_command": "container", "tool_command": "pipeline"}

_cache: OrderedDict[tuple, SimulationResult | MissingDependencyError] = OrderedDict()
# Kept alive until exit, when they are removed.
_temp_dirs: list[tempfile.TemporaryDirectory] = []


@register_check("simulation/runs")
def check_runs(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report a bundle that can't be installed, or each step that fails."""
    loaded = _load(bundle, ctx)
    if isinstance(loaded, MissingDependencyError):
        raise SkipCheck(f"Can't install the pipeline: {loaded}")
    if loaded.error is not None:
        return [
            Finding(
                "simulation/runs",
                f"{loaded.error} See the static/nipoppy/* findings of the static tier "
                "for details.",
                file=CONFIG_FILENAME,
            )
        ]
    result = simulation(bundle, ctx)
    return [
        Finding(
            "simulation/runs",
            f"Step {step.name} failed to simulate: {step.error}",
            file=CONFIG_FILENAME,
            subject=step.name,
        )
        for step in result.steps.values()
        if step.error is not None
    ]


@register_check("simulation/variables")
def check_variables(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report variables that setup.yml doesn't set or that are left unrendered."""
    result = simulation(bundle, ctx)
    findings = {
        name: (
            f"Variable {name} is declared in {CONFIG_FILENAME} but setup.yml "
            f"doesn't set it for {bundle.pipeline_name} {bundle.pipeline_version}.",
            CONFIG_FILENAME,
        )
        for name in result.missing_variables
    }
    for step in _simulated(result):
        for where, text in _rendered_texts(step):
            for name in VARIABLE.findall(text):
                findings.setdefault(
                    name,
                    (
                        f"[[{name}]] is left in the {where} of step {step.name}.",
                        _source_file(step, where),
                    ),
                )
    return [
        Finding("simulation/variables", message, file=file, subject=name)
        for name, (message, file) in sorted(findings.items())
    ]


@register_check("simulation/nipoppy-placeholders")
def check_nipoppy_placeholders(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report [[NIPOPPY_*]] placeholders that Nipoppy didn't substitute."""
    result = simulation(bundle, ctx)
    findings = []
    for step in _simulated(result):
        seen = set()
        for where, text in _rendered_texts(step):
            for placeholder in NIPOPPY_PLACEHOLDER.findall(text):
                if placeholder in seen:
                    continue
                seen.add(placeholder)
                findings.append(
                    Finding(
                        "simulation/nipoppy-placeholders",
                        f"{placeholder} is left in the {where} of step "
                        f"{step.name} after substitution.",
                        file=_source_file(step, where),
                        subject=placeholder,
                    )
                )
    return findings


@register_check("simulation/image-digest")
def check_image_digest(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Resolve the image tag in CONTAINER_INFO.URI to a digest.

    The URI is rendered by Nipoppy's pipeline config model, with the pipeline
    variables from setup.yml applied. It doesn't need the installed study.
    """
    uri = container_uri(bundle, ctx)
    if not uri:
        return []
    if "[[" in uri:
        raise SkipCheck(f"CONTAINER_INFO.URI has unresolved variables: {uri}")
    image = registry.parse_image(uri)
    if image is None:
        raise SkipCheck(f"Not a docker:// image, can't resolve a digest: {uri}")
    try:
        digest = registry.resolve_digest(image)
    except registry.RegistryUnavailableError as error:
        raise SkipCheck(f"Registry unreachable: {error}") from error
    except registry.ImageNotFoundError as error:
        return [
            Finding(
                "simulation/image-digest",
                f"CONTAINER_INFO.URI {uri}: {error}",
                file=CONFIG_FILENAME,
                subject=uri,
            )
        ]
    ctx.extras["image_digest"] = f"{image.name}@{digest}"
    return []


@register_check("simulation/command-diff")
def check_command_diff(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Diff each step's command line against the reference bundle's."""
    result = simulation(bundle, ctx)
    if ctx.reference is None:
        return []
    reference = _load(ctx.reference, ctx)
    if isinstance(reference, MissingDependencyError):
        raise SkipCheck(f"Can't simulate the reference: {reference}")
    if reference.error is not None:
        raise SkipCheck(f"Can't simulate the reference: {reference.error}")
    reference_path = _display_path(ctx.reference.path, ctx.repo_root)
    diffs = command_diffs(result, reference)
    ctx.extras["reference_path"] = reference_path
    ctx.extras["command_diff"] = diffs
    changed = {step: diff for step, diff in diffs.items() if diff != "no changes"}
    if not changed:
        message = f"Command lines are the same as in {reference_path}."
    else:
        lines = [
            f"{step}: {line}" for step, d in changed.items() for line in d.split("\n")
        ]
        shown = lines[:MAX_DIFF_LINES]
        if len(lines) > MAX_DIFF_LINES:
            shown.append(f"... and {len(lines) - MAX_DIFF_LINES} more")
        message = (
            f"Command lines differ from {reference_path} in {len(changed)} of "
            f"{len(diffs)} step(s):\n" + "\n".join(shown)
        )
    return [Finding("simulation/command-diff", message, subject=reference_path)]


def command_diffs(result: SimulationResult, reference: SimulationResult) -> dict:
    """Return a per-step token diff of ``result`` against ``reference``.

    Steps only in one of them are reported as added or removed. Steps that
    failed to simulate in either are reported as not compared.
    """
    diffs = {}
    for name in [*result.steps, *(s for s in reference.steps if s not in result.steps)]:
        new, old = result.steps.get(name), reference.steps.get(name)
        if old is None:
            diffs[name] = "step added"
        elif new is None:
            diffs[name] = "step removed"
        elif new.tool_command is None or old.tool_command is None:
            diffs[name] = "not compared: the step failed to simulate"
        else:
            lines = []
            for part, label in COMMAND_PARTS.items():
                lines += diff_commands(
                    _normalized(result, getattr(new, part)),
                    _normalized(reference, getattr(old, part)),
                    label,
                )
            diffs[name] = "\n".join(lines) or "no changes"
    return diffs


def simulation(bundle: Bundle, ctx: CheckContext) -> SimulationResult:
    """Return the simulation of the tier's ``bundle`` and record its commands.

    Raises SkipCheck if the bundle couldn't be installed (``simulation/runs``
    reports it) or an extraction dependency can't be found, and SkipTier if no
    step has a command to simulate.
    """
    loaded = _load(bundle, ctx)
    if isinstance(loaded, MissingDependencyError):
        raise SkipCheck(f"Can't install the pipeline: {loaded}")
    if loaded.error is not None:
        raise SkipCheck("The pipeline couldn't be installed; see simulation/runs.")
    if loaded.steps and all(s.no_command for s in loaded.steps.values()):
        raise SkipTier(
            "No step has a descriptor or invocation file; nothing to simulate.",
            not_applicable=True,
        )
    steps = loaded.steps.values()
    ctx.extras["rendered_commands"] = {
        s.name: s.rendered for s in steps if s.rendered is not None
    }
    ctx.extras["container_command"] = {
        s.name: s.container_command
        for s in steps
        if s.rendered is not None and s.container_command
    }
    return loaded


def _load(
    bundle: Bundle, ctx: CheckContext
) -> SimulationResult | MissingDependencyError:
    """Simulate ``bundle`` once per bundle content, setup and work directory."""
    variables = _variables(ctx, bundle.pipeline_name, bundle.pipeline_version)
    key = (
        str(bundle.path.resolve()),
        _content_hash(bundle.path),
        json.dumps(variables, sort_keys=True),
        str(ctx.work_dir),
        str(ctx.mirror_root),
    )
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    study_root = Path(
        tempfile.mkdtemp(prefix=f"{bundle.path.name}-", dir=_simulation_dir(ctx))
    )
    try:
        loaded = simulate_bundle(
            bundle,
            study_root,
            lambda name, version: _variables(ctx, name, version),
            ctx.bundles,
            ctx.mirror_root,
        )
    except MissingDependencyError as error:
        loaded = error
    _cache[key] = loaded
    while len(_cache) > CACHE_SIZE:
        _cache.popitem(last=False)
    return loaded


def container_uri(bundle: Bundle, ctx: CheckContext) -> str | None:
    """Return CONTAINER_INFO.URI with pipeline name, version and variables."""
    config_class = PIPELINE_TYPE_TO_CLASS.get(bundle.pipeline_type)
    try:
        data = load_json(bundle.path / CONFIG_FILENAME, allow_json5=True)
        variables = _variables(ctx, bundle.pipeline_name, bundle.pipeline_version)
        data = apply_substitutions_to_json(
            data, {f"[[{k}]]": v for k, v in variables.items()}
        )
        config = config_class(**data)
    except Exception as error:
        raise SkipCheck(f"Can't read {CONFIG_FILENAME}: {error}") from error
    return config.CONTAINER_INFO.URI


def _simulated(result: SimulationResult) -> list[StepResult]:
    return [step for step in result.steps.values() if step.error is None]


def _source_file(step: StepResult, where: str) -> str | None:
    """Return the bundle file that the rendered text ``where`` comes from."""
    # The command line is the descriptor's template filled in from the
    # invocation; the container command comes from config.json.
    return {
        "invocation": step.invocation_file,
        "descriptor": step.descriptor_file,
        "command line": step.descriptor_file,
        "container command": CONFIG_FILENAME,
    }[where]


def _rendered_texts(step: StepResult) -> list[tuple[str, str]]:
    texts = [
        ("invocation", step.invocation),
        ("descriptor", step.descriptor),
        ("command line", step.tool_command),
        ("container command", step.container_command),
    ]
    return [(where, text) for where, text in texts if text]


def _normalized(result: SimulationResult, command: str | None) -> str:
    if not command:
        return ""
    return normalize_command(
        command, str(result.study_root.resolve()), result.pipeline_version
    )


def _variables(ctx: CheckContext, name: str, version: str) -> dict[str, str]:
    setup = ctx.config.setup.for_pipeline(name, version)
    return dict(setup.variables) if setup is not None else {}


def _simulation_dir(ctx: CheckContext) -> Path:
    if ctx.work_dir is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="pipeline-tools-simulation-")
        _temp_dirs.append(temp_dir)
        return Path(temp_dir.name)
    path = Path(ctx.work_dir) / SIMULATION_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _content_hash(path: Path) -> str:
    digest = hashlib.sha256()
    for file in sorted(p for p in path.rglob("*") if p.is_file()):
        digest.update(file.relative_to(path).as_posix().encode())
        digest.update(hashlib.sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def _display_path(path: Path, repo_root: Path) -> str:
    try:
        return relative_path(path, repo_root)
    except ValueError:
        return str(path)
