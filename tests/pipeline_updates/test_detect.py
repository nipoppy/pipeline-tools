"""Tests of the detection of new pipeline versions."""

import json

import pytest
from conftest import write_bundle

from nipoppy_pipeline_tools.bundle import discover_bundles
from nipoppy_pipeline_tools.config import load_config
from nipoppy_pipeline_tools.errors import SetupError
from nipoppy_pipeline_tools.pipeline_updates import detect
from nipoppy_pipeline_tools.schemas.update_history import UpdateHistory


class FakeGitHub:
    """Stands in for the gh command.

    ``versions`` are the releases or tags of every repo, and ``open_branches``
    the branches with an open pull request. ``calls`` holds the arguments.
    """

    def __init__(self):
        self.versions = ["1.0.0", "1.1.0", "1.2.0rc1", "1.2.0", "v1.10.0", "latest"]
        self.open_branches = set()
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "api":
            return "\n".join(self.versions) + "\n"
        branch = args[args.index("--head") + 1]
        return json.dumps([{"number": 1}] if branch in self.open_branches else [])


@pytest.fixture
def github(monkeypatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(detect, "gh", fake)
    return fake


def _detect(repo, history=None, pr_branch_prefix=None):
    config_dir = repo / ".nipoppy-pipeline-tools"
    config = load_config(config_dir)
    if history is None:
        history = UpdateHistory.read(config_dir / "update_history.json")
    bundles = discover_bundles(repo, config.setup.pipeline_globs)
    return detect.detect_new_versions(repo, config, history, bundles, pr_branch_prefix)


def test_detect_new_versions(update_repo, github):
    entries = _detect(update_repo)

    assert [e["tag"] for e in entries] == ["1.2.0", "v1.10.0"]
    assert [e["version"] for e in entries] == ["1.2.0", "1.10.0"]
    assert entries[1]["output_dir"] == "pipelines/processing/tool-1.10.0"
    assert entries[0] == {
        "name": "tool",
        "tag": "1.2.0",
        "version": "1.2.0",
        "reference_version": "1.1.0",
        "pipeline_type": "processing",
        "reference_dir": "pipelines/processing/tool-1.1.0",
        "output_dir": "pipelines/processing/tool-1.2.0",
        "github_repo": "example/tool",
        "version_source": "releases",
        "parser_type": "argparse",
        "parser_location": "tool.cli:build_parser",
        "docker_image": "example/tool",
        "source_code_directory": "tool",
    }
    assert github.calls[0] == (
        "api",
        "--paginate",
        "repos/example/tool/releases",
        "--jq",
        ".[].tag_name",
    )


def test_detect_new_versions_none_new(update_repo, github):
    github.versions = ["1.0.0", "1.1.0"]

    assert _detect(update_repo) == []


def test_detect_new_versions_skips_existing_directory(update_repo, github):
    write_bundle(update_repo, "tool", "1.2.0")

    entries = _detect(update_repo)

    assert [e["version"] for e in entries] == ["1.10.0"]


def test_detect_new_versions_skips_open_pull_request(update_repo, github):
    github.open_branches = {"bot/draft-tool-1.2.0"}

    entries = _detect(update_repo, pr_branch_prefix="bot/draft-")

    assert [e["version"] for e in entries] == ["1.10.0"]


def test_detect_new_versions_does_not_check_pull_requests_without_prefix(
    update_repo, github
):
    _detect(update_repo)

    assert all(call[0] == "api" for call in github.calls)


def test_detect_new_versions_needs_history(update_repo, github):
    with pytest.raises(SetupError, match="no versions in the update history"):
        _detect(update_repo, history=UpdateHistory())


def test_detect_new_versions_needs_reference_directory(update_repo, github):
    history = UpdateHistory(pipelines={"tool": ["1.0.0", "1.1.0", "1.1.5"]})

    with pytest.raises(SetupError, match="latest version in the update history"):
        _detect(update_repo, history=history)


def test_reference_bundle_matches_tag_prefix(update_repo):
    bundles = discover_bundles(update_repo, ["pipelines/*/*"])
    history = UpdateHistory(pipelines={"tool": ["v1.1.0"]})

    reference = detect.reference_bundle("tool", history, bundles)

    assert reference.pipeline_version == "1.1.0"


def test_has_open_pull_request(github):
    github.open_branches = {"bot/draft-tool-1.2.0"}

    assert detect.has_open_pull_request("bot/draft-tool-1.2.0")
    assert not detect.has_open_pull_request("bot/draft-tool-1.3.0")


def test_gh_error(monkeypatch):
    monkeypatch.setenv("PATH", "")

    with pytest.raises(detect.GitHubError):
        detect.gh("api", "repos/example/tool/tags")


@pytest.mark.parametrize(
    "tag,version",
    [("v1.3.4", "1.3.4"), ("V2.0", "2.0"), ("1.0", "1.0"), ("version1", "version1")],
)
def test_version_name(tag, version):
    assert detect.version_name(tag) == version
