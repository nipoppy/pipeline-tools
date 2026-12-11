"""Tests of the detection of new pipeline versions."""

import json

import pytest
from conftest import UPDATES, write_bundle

from nipoppy_pipeline_tools.bundle import Bundle, discover_bundles
from nipoppy_pipeline_tools.config import UpdateSettings, load_config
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
        "descriptors": [
            {
                "descriptor_file": "descriptor.json",
                "prog_name": "tool",
                "parser_type": "argparse",
                "parser_location": "tool.cli:build_parser",
            }
        ],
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


TWO_DESCRIPTORS = [
    {"NAME": "prepare", "DESCRIPTOR_FILE": "descriptor-helper.json"},
    {"NAME": "convert", "DESCRIPTOR_FILE": "descriptor-tool.json"},
]
STEP_PARSERS = {
    "prepare": {"parser_type": "argparse", "parser_location": "tool.helper:parser"},
    "convert": {"parser_type": "argparse", "parser_location": "tool.cli:parser"},
}


def _settings(**changes):
    return UpdateSettings.model_validate({**UPDATES, **changes})


def _reference(tmp_path, steps):
    return Bundle.from_dir(write_bundle(tmp_path, "tool", "1.0", steps=steps))


def test_descriptors_one_per_step_parser(tmp_path):
    settings = _settings(parser_type=None, parser_location=None, steps=STEP_PARSERS)

    found = detect.descriptors("tool", settings, _reference(tmp_path, TWO_DESCRIPTORS))

    assert found == [
        {
            "descriptor_file": "descriptor-helper.json",
            "prog_name": "helper",
            "parser_type": "argparse",
            "parser_location": "tool.helper:parser",
        },
        {
            "descriptor_file": "descriptor-tool.json",
            "prog_name": "tool",
            "parser_type": "argparse",
            "parser_location": "tool.cli:parser",
        },
    ]


def test_descriptors_steps_sharing_a_descriptor(tmp_path):
    steps = [
        {"NAME": "prepare", "DESCRIPTOR_FILE": "descriptor.json"},
        {"NAME": "convert", "DESCRIPTOR_FILE": "descriptor.json"},
    ]

    (found,) = detect.descriptors("tool", _settings(), _reference(tmp_path, steps))

    assert found["descriptor_file"] == "descriptor.json"


@pytest.mark.parametrize(
    "changes,steps,match",
    [
        ({}, TWO_DESCRIPTORS, "use 2 descriptors; give each step's parser"),
        (
            {
                "parser_type": None,
                "parser_location": None,
                "steps": {"prepare": STEP_PARSERS["prepare"]},
            },
            TWO_DESCRIPTORS,
            "no parser for step convert",
        ),
        (
            {
                "parser_type": None,
                "parser_location": None,
                "steps": {**STEP_PARSERS, "extra": STEP_PARSERS["prepare"]},
            },
            TWO_DESCRIPTORS,
            "doesn't have: extra",
        ),
        (
            {"parser_type": None, "parser_location": None, "steps": STEP_PARSERS},
            [
                {"NAME": "prepare", "DESCRIPTOR_FILE": "descriptor.json"},
                {"NAME": "convert", "DESCRIPTOR_FILE": "descriptor.json"},
            ],
            "must have the same parser",
        ),
    ],
)
def test_descriptors_invalid_settings(tmp_path, changes, steps, match):
    with pytest.raises(SetupError, match=match):
        detect.descriptors("tool", _settings(**changes), _reference(tmp_path, steps))


def test_descriptor_matrix():
    entry = {
        "name": "tool",
        "tag": "v1.0",
        "version": "1.0",
        "github_repo": "example/tool",
        "docker_image": "example/tool",
        "descriptors": [{"descriptor_file": "a.json"}, {"descriptor_file": "b.json"}],
        "reference_dir": "pipelines/processing/tool-0.9",
    }

    assert detect.descriptor_matrix([entry]) == [
        {
            "name": "tool",
            "tag": "v1.0",
            "version": "1.0",
            "github_repo": "example/tool",
            "docker_image": "example/tool",
            "descriptor_file": file_name,
        }
        for file_name in ("a.json", "b.json")
    ]
