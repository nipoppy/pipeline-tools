"""Helpers shared by the simulation and end-to-end tiers."""

from __future__ import annotations

import logging
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from nipoppy.config.main import Config
from nipoppy.pipeline_validation import PIPELINE_TYPE_TO_CLASS
from nipoppy.utils.utils import apply_substitutions_to_json, load_json

from nipoppy_pipeline_tools.bundle import CONFIG_FILENAME, Bundle
from nipoppy_pipeline_tools.tiers.base import CheckContext, SkipCheck

# Returns the variable values of pipeline (name, version).
VariablesFor = Callable[[str, str], dict[str, str]]


def pipeline_variables(ctx: CheckContext, name: str, version: str) -> dict[str, str]:
    """Return the values of the pipeline's [[VARIABLES]] from setup.yml."""
    setup = ctx.config.setup.for_pipeline(name, version)
    return dict(setup.variables) if setup is not None else {}


def container_uri(bundle: Bundle, ctx: CheckContext) -> str | None:
    """Return CONTAINER_INFO.URI with pipeline name, version and variables."""
    config_class = PIPELINE_TYPE_TO_CLASS.get(bundle.pipeline_type)
    try:
        data = load_json(bundle.path / CONFIG_FILENAME, allow_json5=True)
        variables = pipeline_variables(
            ctx, bundle.pipeline_name, bundle.pipeline_version
        )
        data = apply_substitutions_to_json(
            data, {f"[[{k}]]": v for k, v in variables.items()}
        )
        config = config_class(**data)
    except Exception as error:
        raise SkipCheck(f"Can't read {CONFIG_FILENAME}: {error}") from error
    return config.CONTAINER_INFO.URI


def simulated_runner(
    runner_class: type, bundle: Bundle, study_root: Path, **options: Any
) -> Any:
    """Return a Nipoppy runner of ``bundle`` in ``study_root``, with --simulate.

    ``options`` are other runner arguments, e.g. ``pipeline_step``.
    """
    return runner_class(
        dpath_root=study_root,
        pipeline_name=bundle.pipeline_name,
        pipeline_version=bundle.pipeline_version,
        simulate=True,
        **options,
    )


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
