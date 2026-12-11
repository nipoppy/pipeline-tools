"""Draft the config files of one new pipeline version."""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from pathlib import Path

from nipoppy_pipeline_tools.bundle import discover_bundles
from nipoppy_pipeline_tools.config import CONFIG_DIRNAME, UpdateSettings, load_config
from nipoppy_pipeline_tools.errors import SetupError
from nipoppy_pipeline_tools.nipoppy_cli import create_pipeline, executable
from nipoppy_pipeline_tools.pipeline_updates.curate import curate_config
from nipoppy_pipeline_tools.pipeline_updates.curate.context import (
    DEFAULT_N_MAX_RETRIES,
)
from nipoppy_pipeline_tools.pipeline_updates.curate.logs import log_group
from nipoppy_pipeline_tools.pipeline_updates.detect import output_dir, reference_bundle
from nipoppy_pipeline_tools.pipeline_updates.source_diff import source_diff
from nipoppy_pipeline_tools.pipeline_updates.styx import (
    STYX_SCHEMA_VERSION,
    convert_descriptor,
)
from nipoppy_pipeline_tools.schemas.update_history import (
    UPDATE_HISTORY_FILENAME,
    UpdateHistory,
)

logger = logging.getLogger(__name__)


def prepare_descriptor(descriptor: Path, output_path: Path) -> None:
    """Write ``descriptor`` to ``output_path`` in Boutiques schema 0.5.

    Raises SetupError if the result isn't a valid Boutiques descriptor.
    """
    data = json.loads(descriptor.read_text())
    if data.get("schema-version") == STYX_SCHEMA_VERSION:
        data = convert_descriptor(data)
    output_path.write_text(json.dumps(data, indent=4) + "\n")
    process = subprocess.run(
        [executable("bosh"), "validate", str(output_path)],
        capture_output=True,
        text=True,
    )
    if process.returncode != 0:
        raise SetupError(
            f"{descriptor} is not a valid Boutiques descriptor:\n"
            f"{(process.stdout + process.stderr).strip()}"
        )


def _update_settings(config, name: str) -> UpdateSettings:
    entry = config.setup.pipelines.get(name)
    if entry is None or entry.updates is None:
        raise SetupError(f"{name} has no updates settings in setup.yml.")
    return entry.updates


def draft_config(
    repo_root: Path,
    name: str,
    version: str,
    descriptor: Path,
    pipeline_repo: Path,
    config_dir: Path | None = None,
    pr_description_path: Path | None = None,
    max_retries: int = DEFAULT_N_MAX_RETRIES,
    substitutions_reference_path: Path | None = None,
) -> Path:
    """Write the curated config files of pipeline ``name`` at ``version``.

    ``descriptor`` is the pipeline's Boutiques descriptor and ``pipeline_repo`` a
    git checkout of its source code with the tags of both versions. The files
    are written next to the reference version, the latest one in the update
    history, and ``version`` is added to the history once curation has started,
    even if it fails. Returns the new pipeline directory.
    """
    config_dir = config_dir or repo_root / CONFIG_DIRNAME
    config = load_config(config_dir)
    settings = _update_settings(config, name)
    history_path = config_dir / UPDATE_HISTORY_FILENAME
    history = UpdateHistory.read(history_path)
    bundles = discover_bundles(repo_root, config.setup.pipeline_globs)
    reference = reference_bundle(name, history, bundles)
    new_dir = output_dir(reference, version)
    reference_version = history.latest(name)

    with tempfile.TemporaryDirectory() as tmp:
        work_dir = Path(tmp)
        with log_group("Starting config files"):
            converted = work_dir / descriptor.name
            prepare_descriptor(descriptor, converted)
            starting_dir = work_dir / "starting"
            create_pipeline(starting_dir, reference.pipeline_type_value, converted)
            logger.info(f"Created the starting config files in {starting_dir}.")
            diff_path = work_dir / "source.diff"
            diff_path.write_text(
                source_diff(
                    pipeline_repo,
                    reference_version,
                    version,
                    settings.source_code_directory,
                )
            )
        try:
            curate_config(
                starting_dir,
                new_dir,
                reference.path,
                diff_path,
                max_retries=max_retries,
                substitutions_reference_path=substitutions_reference_path,
                pr_description_path=pr_description_path,
                github_repo=settings.github_repo,
                version_source=settings.version_source,
                repo_root=repo_root,
                config_dir=config_dir,
            )
        finally:
            # The output directory exists once curation has started.
            if new_dir.exists():
                history.add(name, version)
                history.write(history_path)
                logger.info(f"Added {name} {version} to {history_path}.")
    return new_dir
