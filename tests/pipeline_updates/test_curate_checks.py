"""Tests of the pipeline-tools checks that curation runs, without fakes."""

import json
import shutil

import pytest
import yaml
from helpers import DATA

from nipoppy_pipeline_tools import registry
from nipoppy_pipeline_tools.pipeline_updates.curate.context import build_context
from nipoppy_pipeline_tools.pipeline_updates.curate.validate import (
    check_report,
    run_pipeline_tools,
)

LICENSE = "/opt/pipeline-tools/licenses/license.txt"


@pytest.fixture
def curated(tmp_path, monkeypatch):
    """Return the context of tool 1.1.0, curated in a repo with tool 1.0.0.

    The 1.1.0 command line has a new flag.
    """
    monkeypatch.setattr(registry, "resolve_digest", lambda image: "sha256:" + "a" * 64)
    repo = tmp_path / "repo"
    reference = repo / "pipelines" / "processing" / "tool-1.0.0"
    shutil.copytree(DATA / "tool-1.0.0", reference)
    config_dir = repo / ".nipoppy-pipeline-tools"
    config_dir.mkdir()
    setup = {"pipelines": {"tool": {"variables": {"LICENSE_FILE": LICENSE}}}}
    (config_dir / "setup.yml").write_text(yaml.safe_dump(setup))
    policy = {"registry_allowlist": ["docker.io/example/"]}
    (config_dir / "policy.yml").write_text(yaml.safe_dump(policy))
    new = reference.with_name("tool-1.1.0")
    shutil.copytree(reference, new)
    config = json.loads((new / "config.json").read_text())
    config["VERSION"] = "1.1.0"
    (new / "config.json").write_text(json.dumps(config))
    descriptor = json.loads((new / "descriptor.json").read_text())
    descriptor["command-line"] += " --new-flag"
    (new / "descriptor.json").write_text(json.dumps(descriptor))
    context = build_context(new, reference)
    context.repo_root = repo
    return context


def test_check_report_runs_static_and_simulation(curated):
    report = check_report(curated)

    (pipeline,) = report.pipelines
    assert pipeline.path == "pipelines/processing/tool-1.1.0"
    assert set(pipeline.tiers) == {"static", "simulation"}
    extras = pipeline.tiers["simulation"].extras
    assert extras["reference_path"] == "pipelines/processing/tool-1.0.0"


def test_run_pipeline_tools_reports_command_diff(curated):
    result = run_pipeline_tools(curated)

    assert result.errors == []
    assert "+--new-flag" in result.command_diff["default"]


def test_run_pipeline_tools_invalid_settings(curated):
    setup = curated.repo_root / ".nipoppy-pipeline-tools" / "setup.yml"
    setup.write_text("pipelines: 3\n")

    result = run_pipeline_tools(curated)

    assert result.errors == []
    assert "pipelines" in result.setup_error
