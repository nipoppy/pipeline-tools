"""Draft the config files of one new pipeline version."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import json5

from nipoppy_pipeline_tools.bundle import discover_bundles
from nipoppy_pipeline_tools.config import CONFIG_DIRNAME, UpdateSettings, load_config
from nipoppy_pipeline_tools.errors import SetupError
from nipoppy_pipeline_tools.nipoppy_cli import create_pipeline, executable
from nipoppy_pipeline_tools.pipeline_updates.curate import curate_config
from nipoppy_pipeline_tools.pipeline_updates.curate.context import (
    CONFIG_FILENAME,
    DEFAULT_N_MAX_RETRIES,
    PYBIDS_IGNORE_FILE_KEY,
    STEP_FILE_KEYS,
    read_config_data,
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


def _descriptor_files(
    reference_steps: list[dict[str, Any]], descriptors: dict[str | None, Path]
) -> dict[str, Path]:
    """Map each descriptor file name of ``reference_steps`` to its new descriptor.

    A descriptor given without a file name (key None) is for the only one.
    Raises SetupError if the descriptors don't match the reference's.
    """
    reference_files = {
        step["DESCRIPTOR_FILE"]
        for step in reference_steps
        if step.get("DESCRIPTOR_FILE")
    }
    if None in descriptors:
        if len(reference_files) != 1:
            raise SetupError(
                f"The reference config uses {len(reference_files)} descriptors; "
                "give each as --descriptor FILE=PATH."
            )
        return {reference_files.pop(): descriptors[None]}
    if set(descriptors) != reference_files:
        raise SetupError(
            "The descriptors must be those of the reference config, "
            f"{sorted(reference_files)}; got {sorted(descriptors)}."
        )
    return dict(descriptors)


def _leading_comments(text: str) -> str:
    """Return the comment lines at the start of JSON5 ``text``."""
    lines = []
    for line in text.splitlines(keepends=True):
        if not line.lstrip().startswith("//"):
            break
        lines.append(line)
    return "".join(lines)


def create_starting_config(
    work_dir: Path,
    reference_dir: Path,
    pipeline_type: str,
    descriptors: dict[str | None, Path],
) -> Path:
    """Write the starting config files of a new version and return their directory.

    Nipoppy creates config files from each of ``descriptors`` (see
    _descriptor_files). The steps are those of the reference config: each is the
    step created from its own descriptor, with the reference step's name and
    file names. The rest of config.json comes from the descriptor whose name is
    the pipeline's.
    """
    reference_data = read_config_data(reference_dir)
    reference_steps = reference_data.get("STEPS", [])
    created = {}
    for i, (file_name, path) in enumerate(
        sorted(_descriptor_files(reference_steps, descriptors).items())
    ):
        prepared = work_dir / f"descriptor-{i}.json"
        prepare_descriptor(path, prepared)
        created_dir = work_dir / f"created-{i}"
        create_pipeline(created_dir, pipeline_type, prepared)
        created[file_name] = created_dir
    base_dir = next(
        (
            created_dir
            for created_dir in created.values()
            if read_config_data(created_dir).get("NAME") == reference_data.get("NAME")
        ),
        next(iter(created.values())),
    )

    starting_dir = work_dir / "starting"
    starting_dir.mkdir()
    config_text = (base_dir / CONFIG_FILENAME).read_text()
    config = json5.loads(config_text)
    config["STEPS"] = []
    for reference_step in reference_steps:
        file_name = reference_step.get("DESCRIPTOR_FILE")
        created_dir = created.get(file_name, base_dir)
        step = dict(read_config_data(created_dir)["STEPS"][0])
        if "NAME" in reference_step:
            step = {"NAME": reference_step["NAME"], **step}
        if file_name is not None:
            shutil.copyfile(
                created_dir / step["DESCRIPTOR_FILE"], starting_dir / file_name
            )
            step["DESCRIPTOR_FILE"] = file_name
        for role in (*STEP_FILE_KEYS, PYBIDS_IGNORE_FILE_KEY):
            created_name = step.get(role)
            if created_name is None:
                continue
            if role in reference_step:
                step[role] = Path(reference_step[role]).stem + Path(created_name).suffix
            target = step[role].replace("[[STEP_NAME]]", step.get("NAME", "default"))
            shutil.copyfile(created_dir / created_name, starting_dir / target)
        config["STEPS"].append(step)
    (starting_dir / CONFIG_FILENAME).write_text(
        _leading_comments(config_text) + json.dumps(config, indent=4) + "\n"
    )
    return starting_dir


def _update_settings(config, name: str) -> UpdateSettings:
    entry = config.setup.pipelines.get(name)
    if entry is None or entry.updates is None:
        raise SetupError(f"{name} has no updates settings in setup.yml.")
    return entry.updates


def draft_config(
    repo_root: Path,
    name: str,
    version: str,
    descriptors: dict[str | None, Path],
    pipeline_repo: Path,
    config_dir: Path | None = None,
    pr_description_path: Path | None = None,
    max_retries: int = DEFAULT_N_MAX_RETRIES,
    substitutions_reference_path: Path | None = None,
) -> Path:
    """Write the curated config files of pipeline ``name`` at ``version``.

    ``descriptors`` maps the descriptor file names of the reference config to
    the new version's Boutiques descriptors (see create_starting_config), and
    ``pipeline_repo`` is a git checkout of its source code with the tags of
    both versions. The files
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
            starting_dir = create_starting_config(
                work_dir, reference.path, reference.pipeline_type_value, descriptors
            )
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
