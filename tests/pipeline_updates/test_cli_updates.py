"""Tests of the detect-versions and draft-config commands."""

import json

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from nipoppy_pipeline_tools.cli import main
from nipoppy_pipeline_tools.config import UpdateSettings
from nipoppy_pipeline_tools.errors import EXIT_BLOCKING, EXIT_USAGE
from nipoppy_pipeline_tools.pipeline_updates import detect, draft


@pytest.fixture
def github(monkeypatch):
    def gh(*args):
        if args[0] == "api":
            return "1.1.0\n1.2.0\n"
        return "[]"

    monkeypatch.setattr(detect, "gh", gh)


def test_detect_versions_prints_matrix(update_repo, github):
    result = CliRunner().invoke(
        main, ["detect-versions", "--repo-root", str(update_repo)]
    )

    assert result.exit_code == 0, result.output
    (entry,) = json.loads(result.stdout)
    assert entry["version"] == "1.2.0"


def test_detect_versions_github_output(update_repo, github, tmp_path):
    output = tmp_path / "github_output"
    output.write_text("other=1\n")

    result = CliRunner().invoke(
        main,
        [
            "detect-versions",
            "--repo-root",
            str(update_repo),
            "--github-output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    first, second = output.read_text().splitlines()
    assert first == "other=1"
    assert json.loads(second.removeprefix("matrix="))[0]["version"] == "1.2.0"


def test_detect_versions_gh_error(update_repo, monkeypatch):
    def gh(*args):
        raise detect.GitHubError("HTTP 401: Bad credentials")

    monkeypatch.setattr(detect, "gh", gh)

    result = CliRunner().invoke(
        main, ["detect-versions", "--repo-root", str(update_repo)]
    )

    assert result.exit_code == EXIT_USAGE
    assert "Bad credentials" in result.output


@pytest.fixture
def draft_args(update_repo, tmp_path):
    descriptor = tmp_path / "descriptor.json"
    descriptor.write_text("{}")
    return [
        "draft-config",
        "tool",
        "1.2.0",
        "--descriptor",
        str(descriptor),
        "--pipeline-repo",
        str(tmp_path),
        "--repo-root",
        str(update_repo),
    ]


@pytest.mark.parametrize("value", ["-1", "two"])
def test_draft_config_rejects_invalid_max_retries(draft_args, value):
    result = CliRunner().invoke(main, [*draft_args, "--max-retries", value])

    assert result.exit_code == EXIT_USAGE
    assert "--max-retries" in result.output


def test_draft_config_passes_options(draft_args, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        draft, "draft_config", lambda *args, **kwargs: calls.append((args, kwargs))
    )

    result = CliRunner().invoke(
        main,
        [
            *draft_args,
            "--max-retries",
            "0",
            "--pr-description",
            str(tmp_path / "pr.md"),
        ],
    )

    assert result.exit_code == 0, result.output
    ((args, kwargs),) = calls
    assert args[1:3] == ("tool", "1.2.0")
    assert kwargs["max_retries"] == 0
    assert kwargs["pr_description_path"] == tmp_path / "pr.md"


@pytest.mark.parametrize(
    "error,exit_code",
    [
        (RuntimeError("still has issues"), EXIT_BLOCKING),
        (FileExistsError("output exists"), EXIT_USAGE),
    ],
)
def test_draft_config_exit_codes(draft_args, monkeypatch, error, exit_code):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(draft, "draft_config", fail)

    result = CliRunner().invoke(main, draft_args)

    assert result.exit_code == exit_code


@pytest.mark.parametrize(
    "field,value",
    [
        ("github_repo", "fmriprep"),
        ("version_source", "branches"),
        ("parser_location", "fmriprep.cli.parser"),
        ("source_code_directory", "/fmriprep"),
    ],
)
def test_update_settings_invalid(field, value):
    settings = {
        "github_repo": "nipreps/fmriprep",
        "version_source": "releases",
        "parser_type": "argparse",
        "parser_location": "fmriprep.cli.parser:_build_parser",
        "docker_image": "nipreps/fmriprep",
        "source_code_directory": "fmriprep",
    }
    UpdateSettings.model_validate(settings)

    with pytest.raises(ValidationError, match=field):
        UpdateSettings.model_validate({**settings, field: value})
