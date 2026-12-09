"""The ``static/safety/*`` checks: images, shell commands and container mounts.

Each finding's ``subject`` is the exact value it is about, so that a reviewed
exemption can match it.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from nipoppy.config.container import ContainerConfig

from nipoppy_pipeline_tools.bundle import CONFIG_FILENAME, Bundle
from nipoppy_pipeline_tools.findings import Finding
from nipoppy_pipeline_tools.images import is_allowed, normalize_image
from nipoppy_pipeline_tools.tiers.base import CheckContext, register_check
from nipoppy_pipeline_tools.tiers.static.pipeline_files import (
    load_pipeline_config,
    read_json_files,
    strings,
)

# Command separators, pipes, redirections, command substitution and variable
# expansion. Globs and braces are left out: values like "sub-{subject}/*" are
# normal templates.
SHELL_CHARACTERS = re.compile(r"[;&|`<>\n\r]|\$[({A-Za-z_]")
# A [[NAME]] placeholder at the start of a path.
ROOT_PLACEHOLDER = re.compile(r"\[\[([A-Za-z0-9_]+)\]\]")
HOME_REFERENCE = re.compile(r"\$\{?HOME\b")
# Container engine flags that mount host paths (Apptainer, Singularity, Docker).
BIND_FLAGS = frozenset({"-B", "--bind", "-v", "--volume"})
MOUNT_FLAG = "--mount"


@register_check("static/safety/image-registry")
def check_image_registry(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report container images whose repository isn't on the allowlist.

    Checks ``CONTAINER_INFO.URI`` and each descriptor's ``container-image``.
    A bundle without a container passes.
    """
    config = load_pipeline_config(bundle)
    images = []
    if config.CONTAINER_INFO.URI:
        images.append((CONFIG_FILENAME, config.CONTAINER_INFO.URI))
    for name, descriptor in read_json_files(bundle, config, "DESCRIPTOR_FILE"):
        image = descriptor.get("container-image")
        if isinstance(image, dict) and isinstance(image.get("image"), str):
            images.append((name, image["image"]))
    allowlist = ctx.config.policy.registry_allowlist
    return [
        Finding(
            "static/safety/image-registry",
            f"Image {uri} is from {normalize_image(uri)}, which isn't on the "
            "registry allowlist.",
            file=file,
            subject=normalize_image(uri),
        )
        for file, uri in images
        if not is_allowed(uri, allowlist)
    ]


@register_check("static/safety/shell-characters")
def check_shell_characters(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report shell metacharacters in command lines, flags and invocation values."""
    config = load_pipeline_config(bundle)
    values = []
    for name, descriptor in read_json_files(bundle, config, "DESCRIPTOR_FILE"):
        values.append((name, descriptor.get("command-line")))
        for input_ in descriptor.get("inputs", []):
            if isinstance(input_, dict):
                values.append((name, input_.get("command-line-flag")))
    for name, invocation in read_json_files(bundle, config, "INVOCATION_FILE"):
        values.extend((name, value) for value in strings(invocation))
    return [
        Finding(
            "static/safety/shell-characters",
            f"{value!r} contains the shell metacharacter "
            f"{SHELL_CHARACTERS.search(value)[0]!r}.",
            file=name,
            subject=value,
        )
        for name, value in values
        if isinstance(value, str) and SHELL_CHARACTERS.search(value)
    ]


@register_check("static/safety/mount-paths")
def check_mount_paths(bundle: Bundle, ctx: CheckContext) -> list[Finding]:
    """Report binds and environment variables that reach outside the study.

    A bind path's host side must start with a ``[[NIPOPPY_*]]`` placeholder or
    a variable declared in ``VARIABLES``, and must not contain ``..``. This
    covers ``BIND_PATHS`` and bind flags in ``ARGS``. An
    environment variable value must not be an absolute path, start with ``~``,
    refer to ``$HOME`` or contain ``..``.
    """
    config = load_pipeline_config(bundle)
    container_configs = [config.CONTAINER_CONFIG] + [
        step.CONTAINER_CONFIG for step in config.STEPS
    ]
    findings = []
    for container_config in container_configs:
        for value, problem in _mount_problems(container_config, set(config.VARIABLES)):
            findings.append(
                Finding(
                    "static/safety/mount-paths",
                    f"{value!r} {problem}.",
                    file=CONFIG_FILENAME,
                    subject=value,
                )
            )
    return findings


def _mount_problems(
    container_config: ContainerConfig, variables: set[str]
) -> list[tuple[str, str]]:
    """Return ``(value, problem)`` for each unsafe bind or env var value."""
    binds = [(value, value.split(":", 1)[0]) for value in container_config.BIND_PATHS]
    binds += _arg_binds(container_config.ARGS)
    problems = [
        (value, problem)
        for value, host in binds
        if (problem := _bind_problem(host, variables)) is not None
    ]
    for value in container_config.ENV_VARS.values():
        if value.startswith(("/", "~")) or HOME_REFERENCE.search(value):
            problems.append((value, "must not be an absolute or home path"))
        elif ".." in PurePosixPath(value).parts:
            problems.append((value, "must not contain '..'"))
    return problems


def _bind_problem(host: str, variables: set[str]) -> str | None:
    """Return what is wrong with the host side ``host`` of a bind, or None."""
    root = ROOT_PLACEHOLDER.match(host)
    if not root or not (root[1].startswith("NIPOPPY_") or root[1] in variables):
        return "must start with a [[NIPOPPY_*]] path or a declared variable"
    if ".." in PurePosixPath(host).parts:
        return "must not contain '..'"
    return None


def _arg_binds(args: list[str]) -> list[tuple[str, str]]:
    """Return ``(value, host side)`` for each bind given by a flag in ``args``.

    Bind flags take ``--flag value`` or ``--flag=value``. ``-B``, ``--bind``,
    ``-v`` and ``--volume`` values are comma-separated ``HOST[:CONTAINER]``
    specs; a ``--mount`` value is one ``key=value,...`` spec whose ``source``
    or ``src`` is the host side.
    """
    binds = []
    tokens = iter(args)
    for token in tokens:
        flag, equals, value = token.partition("=")
        if flag not in BIND_FLAGS and flag != MOUNT_FLAG:
            continue
        if not equals:
            value = next(tokens, "")
        if flag == MOUNT_FLAG:
            fields = dict(item.partition("=")[::2] for item in value.split(",") if item)
            host = fields.get("source", fields.get("src", ""))
            binds.append((value, host))
        else:
            specs = [spec for spec in value.split(",") if spec] or [value]
            binds.extend((spec, spec.split(":", 1)[0]) for spec in specs)
    return binds
