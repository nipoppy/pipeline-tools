"""Authoring repos with update settings, for the pipeline_updates tests."""

import json
from pathlib import Path

import pytest
import yaml

from nipoppy_pipeline_tools.schemas.update_history import UpdateHistory

UPDATES = {
    "github_repo": "example/tool",
    "version_source": "releases",
    "parser_type": "argparse",
    "parser_location": "tool.cli:build_parser",
    "docker_image": "example/tool",
    "source_code_directory": "tool",
}


def write_bundle(
    repo: Path,
    name: str,
    version: str,
    kind: str = "processing",
    steps: list[dict] | None = None,
):
    """Write a minimal pipeline directory and return its path.

    ``steps`` default to one step with ``descriptor.json``. Each descriptor file
    of the steps is written, with the descriptor's name as its stem.
    """
    if steps is None:
        steps = [{"DESCRIPTOR_FILE": "descriptor.json"}]
    path = repo / "pipelines" / kind / f"{name}-{version}"
    path.mkdir(parents=True)
    config = {
        "NAME": name,
        "VERSION": version,
        "PIPELINE_TYPE": kind,
        "SCHEMA_VERSION": "1",
        "STEPS": [{"INVOCATION_FILE": "invocation.json", **s} for s in steps],
    }
    (path / "config.json").write_text(json.dumps(config))
    for step in steps:
        file_name = step["DESCRIPTOR_FILE"]
        stem = Path(file_name).stem.removeprefix("descriptor-")
        descriptor_name = name if stem == "descriptor" else stem
        (path / file_name).write_text(json.dumps({"name": descriptor_name}))
    return path


@pytest.fixture
def update_repo(tmp_path) -> Path:
    """Return a repo with tool 1.0.0 and 1.1.0, updates settings and history."""
    repo = tmp_path / "repo"
    write_bundle(repo, "tool", "1.0.0")
    write_bundle(repo, "tool", "1.1.0")
    config_dir = repo / ".nipoppy-pipeline-tools"
    config_dir.mkdir()
    setup = {"pipelines": {"tool": {"updates": UPDATES}, "other": {}}}
    (config_dir / "setup.yml").write_text(yaml.safe_dump(setup))
    UpdateHistory(pipelines={"tool": ["1.0.0", "1.1.0"]}).write(
        config_dir / "update_history.json"
    )
    return repo
