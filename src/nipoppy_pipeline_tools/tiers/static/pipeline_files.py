"""Reading a pipeline's config and step files, shared by the static checks."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any

from nipoppy.config.pipeline import BasePipelineConfig
from nipoppy.pipeline_validation import PIPELINE_TYPE_TO_CLASS
from nipoppy.utils.utils import get_pipeline_tag, load_json

from nipoppy_pipeline_tools.bundle import CONFIG_FILENAME, Bundle
from nipoppy_pipeline_tools.tiers.base import SkipCheck

# Placeholder for the study's pipeline store, which holds installed bundles at
# <type>/<name>-<version>.
DPATH_PIPELINES = "[[NIPOPPY_DPATH_PIPELINES]]"
STEP_FILE_FIELDS = (
    "DESCRIPTOR_FILE",
    "INVOCATION_FILE",
    "HPC_CONFIG_FILE",
    "TRACKER_CONFIG_FILE",
    "PYBIDS_IGNORE_FILE",
)
_PIPELINE_PLACEHOLDER = re.compile(r"\[\[PIPELINE_(NAME|VERSION)\]\]")


def load_pipeline_config(bundle: Bundle) -> BasePipelineConfig:
    """Return the bundle's ``config.json`` as Nipoppy's pipeline config model.

    Raises SkipCheck if the file can't be loaded; ``static/nipoppy/config`` reports why.
    """
    try:
        data = load_json(bundle.path / CONFIG_FILENAME, allow_json5=True)
        base = BasePipelineConfig(**data)
        return PIPELINE_TYPE_TO_CLASS[base.PIPELINE_TYPE](**data)
    except Exception:
        raise SkipCheck(
            f"{CONFIG_FILENAME} can't be loaded; see static/nipoppy/config."
        ) from None


def step_files(config: BasePipelineConfig, field: str) -> list[str]:
    """Return the distinct file names in step ``field``, in step order."""
    names = []
    for step in config.STEPS:
        value = getattr(step, field, None)
        if value is not None and str(value) not in names:
            names.append(str(value))
    return names


def read_json_files(
    bundle: Bundle, config: BasePipelineConfig, field: str
) -> Iterator[tuple[str, Any]]:
    """Yield ``(file name, content)`` for each readable JSON file in step ``field``.

    Missing or invalid files are left out; the ``static/nipoppy/*`` checks report them.
    """
    for name in step_files(config, field):
        try:
            yield name, json.loads((bundle.path / name).read_text())
        except (OSError, ValueError):
            continue


def install_dir(bundle: Bundle | BasePipelineConfig) -> str | None:
    """Return where Nipoppy installs ``bundle``, relative to the pipeline store.

    Returns None if the pipeline type is unknown.
    """
    if isinstance(bundle, Bundle):
        kind, name, version = (
            bundle.pipeline_type,
            bundle.pipeline_name,
            bundle.pipeline_version,
        )
    else:
        kind, name, version = bundle.PIPELINE_TYPE, bundle.NAME, bundle.VERSION
    if kind is None:
        return None
    return f"{kind.value}/{get_pipeline_tag(name, version)}"


def store_path(value: str, config: BasePipelineConfig) -> PurePosixPath | None:
    """Return ``value`` relative to the pipeline store, or None if it isn't in it.

    ``[[PIPELINE_NAME]]`` and ``[[PIPELINE_VERSION]]`` are replaced first.
    """
    value = _PIPELINE_PLACEHOLDER.sub(
        lambda m: config.NAME if m[1] == "NAME" else config.VERSION, value
    )
    if not value.startswith(DPATH_PIPELINES + "/"):
        return None
    return PurePosixPath(value[len(DPATH_PIPELINES) + 1 :])


def strings(value: Any) -> Iterator[str]:
    """Yield every string value nested in ``value``."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
