"""The ``static/convention/*`` checks: style rules for bundles."""

from __future__ import annotations

import re

from nipoppy.config.container import ContainerInfo
from nipoppy.config.pipeline_step import AnalysisLevelType
from nipoppy.env import PipelineTypeEnum

from nipoppy_pipeline_tools.bundle import CONFIG_FILENAME, Bundle
from nipoppy_pipeline_tools.findings import Finding
from nipoppy_pipeline_tools.tiers.base import CheckContext, register_check
from nipoppy_pipeline_tools.tiers.static.pipeline_files import (
    DPATH_PIPELINES,
    STEP_FILE_FIELDS,
    install_dir,
    load_pipeline_config,
    read_json_files,
    step_files,
    store_path,
)

LEGACY_PLACEHOLDERS = ("[[NIPOPPY_CONTAINER_COMMAND]]", "[[NIPOPPY_FPATH_CONTAINER]]")
# Script pipelines run an interpreter on the bundle's script, e.g.
# "python [SCRIPT_PATH]" or "fspython [SCRIPT_PATH]".
SCRIPT_COMMAND = re.compile(r"\S*python[0-9.]*\s+\[SCRIPT_PATH\]")
# A path in the pipeline store, up to the next space or quote.
STORE_PATH = re.compile(re.escape(DPATH_PIPELINES) + r"[^\s\"']*")
# The --bind flag on its own or with =value, not e.g. --binding.
BIND_FLAG = re.compile(r"--bind(?![\w-])")
# Files a bundle may have without config.json referring to them.
DOCUMENTATION_FILES = frozenset({"zenodo.json", "README.md", "CHANGELOG.md"})


def _descriptors(bundle: Bundle):
    return read_json_files(bundle, load_pipeline_config(bundle), "DESCRIPTOR_FILE")


@register_check("static/convention/legacy-placeholders")
def check_legacy_placeholders(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report descriptor command lines with legacy container placeholders."""
    findings = []
    for name, descriptor in _descriptors(bundle):
        command = str(descriptor.get("command-line", ""))
        for placeholder in LEGACY_PLACEHOLDERS:
            if placeholder in command:
                findings.append(
                    Finding(
                        "static/convention/legacy-placeholders",
                        f"Command line uses {placeholder}; Nipoppy adds the "
                        "container command itself.",
                        file=name,
                        subject=placeholder,
                    )
                )
    return findings


@register_check("static/convention/command-start")
def check_command_start(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report command lines that don't start with the executable.

    Pipelines in ``script_pipelines`` must start with a Python interpreter and
    ``[SCRIPT_PATH]``.
    """
    is_script = bundle.pipeline_name in ctx.config.policy.script_pipelines
    findings = []
    for name, descriptor in _descriptors(bundle):
        command = str(descriptor.get("command-line", "")).lstrip()
        if is_script and not SCRIPT_COMMAND.match(command):
            message = "Command line of a script pipeline must start with "
            message += "'python [SCRIPT_PATH]'."
        elif not is_script and command.startswith("["):
            message = "Command line must start with the executable, not a value-key."
        else:
            continue
        findings.append(Finding("static/convention/command-start", message, file=name))
    return findings


@register_check("static/convention/no-default-values")
def check_no_default_values(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report descriptor inputs with a ``default-value``."""
    return [
        Finding(
            "static/convention/no-default-values",
            f"Input {input_.get('id')!r} has a default-value; set values in the "
            "invocation instead.",
            file=name,
            subject=str(input_.get("id")),
        )
        for name, descriptor in _descriptors(bundle)
        for input_ in descriptor.get("inputs", [])
        if isinstance(input_, dict) and "default-value" in input_
    ]


@register_check("static/convention/no-custom-nipoppy")
def check_no_custom_nipoppy(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report descriptors with a ``custom.nipoppy`` section."""
    return [
        Finding(
            "static/convention/no-custom-nipoppy",
            "Descriptor has custom.nipoppy; put Nipoppy settings in config.json.",
            file=name,
        )
        for name, descriptor in _descriptors(bundle)
        if isinstance(descriptor.get("custom"), dict)
        and "nipoppy" in descriptor["custom"]
    ]


@register_check("static/convention/no-bind-flag")
def check_no_bind_flag(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report ``--bind`` in ``config.json``."""
    load_pipeline_config(bundle)  # SkipCheck if it can't be loaded
    if not BIND_FLAG.search((bundle.path / CONFIG_FILENAME).read_text()):
        return []
    return [
        Finding(
            "static/convention/no-bind-flag",
            "config.json uses --bind; use CONTAINER_CONFIG.BIND_PATHS instead.",
            file=CONFIG_FILENAME,
        )
    ]


@register_check("static/convention/update-status")
def check_update_status(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report bidsification pipelines without exactly one UPDATE_STATUS step.

    Pipelines without a participant_session step can't set UPDATE_STATUS and pass.
    """
    config = load_pipeline_config(bundle)
    if config.PIPELINE_TYPE != PipelineTypeEnum.BIDSIFICATION or not any(
        step.ANALYSIS_LEVEL == AnalysisLevelType.participant_session
        for step in config.STEPS
    ):
        return []
    count = sum(bool(step.UPDATE_STATUS) for step in config.STEPS)
    if count == 1:
        return []
    return [
        Finding(
            "static/convention/update-status",
            f"Exactly one step must have UPDATE_STATUS true; found {count}.",
            file=CONFIG_FILENAME,
        )
    ]


@register_check("static/convention/script-exists")
def check_script_exists(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report extraction invocations whose ``script_path`` isn't in a bundle.

    The script may be in this bundle or another bundle of ``ctx.bundles``. An
    invocation without ``script_path`` passes if the pipeline has a container.
    """
    config = load_pipeline_config(bundle)
    if config.PIPELINE_TYPE != PipelineTypeEnum.EXTRACTION:
        return []
    bundle_dirs = {install_dir(b): b.path for b in ctx.bundles}
    bundle_dirs[install_dir(config)] = bundle.path
    findings = []
    for name, invocation in read_json_files(bundle, config, "INVOCATION_FILE"):
        script = invocation.get("script_path") if isinstance(invocation, dict) else None
        if not isinstance(script, str):
            if config.CONTAINER_INFO == ContainerInfo():
                findings.append(
                    Finding(
                        "static/convention/script-exists",
                        "Invocation has no script_path and the pipeline has no "
                        "container.",
                        file=name,
                    )
                )
            continue
        if not _script_found(script, config, bundle_dirs):
            findings.append(
                Finding(
                    "static/convention/script-exists",
                    f"Script {script} isn't in this pipeline or another pipeline of "
                    f"the repo; it must be under {DPATH_PIPELINES}.",
                    file=name,
                    subject=script,
                )
            )
    return findings


def _script_found(script: str, config, bundle_dirs: dict) -> bool:
    path = store_path(script, config)
    if path is None or len(path.parts) < 3 or ".." in path.parts:
        return False
    bundle_dir = bundle_dirs.get("/".join(path.parts[:2]))
    return bundle_dir is not None and bundle_dir.joinpath(*path.parts[2:]).is_file()


def _own_paths(bundle: Bundle, config) -> list[tuple[str, str]]:
    """Return the ``[[NIPOPPY_DPATH_PIPELINES]]`` paths to this bundle's files.

    Each is found in ``config.json`` or a step file, and returned with that
    file's name and the path relative to the bundle.
    """
    texts = [(CONFIG_FILENAME, config.model_dump_json())]
    for field in STEP_FILE_FIELDS:
        for name in step_files(config, field):
            try:
                texts.append((name, (bundle.path / name).read_text()))
            except (OSError, UnicodeDecodeError):
                continue
    own_dir = install_dir(config)
    paths = []
    for name, text in texts:
        for value in STORE_PATH.findall(text):
            path = store_path(value, config)
            if path is not None and "/".join(path.parts[:2]) == own_dir:
                paths.append((name, "/".join(path.parts[2:])))
    return paths


@register_check("static/convention/own-paths-exist")
def check_own_paths_exist(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report ``[[NIPOPPY_DPATH_PIPELINES]]`` paths to missing files of the bundle.

    Such a path, e.g. a BIDS filter in an invocation, points into the
    pipeline's own directory once it is installed.
    """
    config = load_pipeline_config(bundle)
    findings = []
    for name, path in dict.fromkeys(_own_paths(bundle, config)):
        if path and not (bundle.path / path).exists():
            findings.append(
                Finding(
                    "static/convention/own-paths-exist",
                    f"{path} is used here but isn't in the pipeline directory.",
                    file=name,
                    subject=path,
                )
            )
    return findings


@register_check("static/convention/unreferenced-files")
def check_unreferenced_files(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report bundle files that nothing in the bundle refers to.

    A file is referenced by a step field of ``config.json`` or by a
    ``[[NIPOPPY_DPATH_PIPELINES]]`` path to this bundle in ``config.json`` or a
    step file. Documentation files are always allowed.
    """
    config = load_pipeline_config(bundle)
    referenced = {CONFIG_FILENAME} | DOCUMENTATION_FILES
    for field in STEP_FILE_FIELDS:
        referenced.update(step_files(config, field))
    referenced.update(path for _, path in _own_paths(bundle, config))
    return [
        Finding(
            "static/convention/unreferenced-files",
            f"{path.name} isn't used by config.json or the step files.",
            file=path.name,
            subject=path.name,
        )
        for path in sorted(bundle.path.iterdir())
        if path.is_file() and path.name not in referenced
    ]
