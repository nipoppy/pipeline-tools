"""The HPC configs of a bundle's steps, read without Nipoppy's Python API."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from nipoppy.utils.utils import load_json
from pydantic import ValidationError

from nipoppy_pipeline_tools.bundle import CONFIG_FILENAME
from nipoppy_pipeline_tools.config import SlurmResources

# Nipoppy's name for the step of a pipeline config whose step has no NAME.
DEFAULT_STEP_NAME = "default"
# HPC config key for each SlurmResources field.
_HPC_KEYS = {"mem": "MEMORY", "cpus": "CORES", "time": "TIME"}


def step_resources(bundle_dir: Path) -> dict[str, SlurmResources]:
    """Return the resources in the HPC config of each step of ``bundle_dir``.

    Only steps with a descriptor or invocation file are included. A field is None
    if its value is missing, a placeholder or not in Slurm's syntax, and so is
    every field of a step whose HPC config is missing or can't be read. Returns
    no steps if the pipeline config can't be read.
    """
    try:
        config = load_json(bundle_dir / CONFIG_FILENAME, allow_json5=True)
    except (OSError, ValueError):
        return {}
    if not isinstance(config, dict):
        return {}
    resources = {}
    for step in config.get("STEPS") or []:
        if not isinstance(step, dict):
            continue
        if step.get("DESCRIPTOR_FILE") is None and step.get("INVOCATION_FILE") is None:
            continue
        name = str(step.get("NAME") or DEFAULT_STEP_NAME)
        resources[name] = _read_hpc_config(bundle_dir, step.get("HPC_CONFIG_FILE"))
    return resources


def _read_hpc_config(bundle_dir: Path, file: Any) -> SlurmResources:
    # Only files inside the bundle: the path comes from the repo under test.
    if not isinstance(file, str) or "[[" in file:
        return SlurmResources()
    relative = PurePosixPath(file)
    if relative.is_absolute() or ".." in relative.parts:
        return SlurmResources()
    try:
        hpc = load_json(bundle_dir / relative, allow_json5=True)
    except (OSError, ValueError):
        return SlurmResources()
    if not isinstance(hpc, dict):
        return SlurmResources()
    values = {}
    for field, key in _HPC_KEYS.items():
        value = hpc.get(key)
        if value is None or isinstance(value, bool):
            continue
        value = str(value).strip()
        try:
            SlurmResources(**{field: value})
        except ValidationError:
            continue
        values[field] = value
    return SlurmResources(**values)
