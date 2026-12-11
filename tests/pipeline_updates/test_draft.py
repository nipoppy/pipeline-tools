"""Tests of drafting the config files of a new pipeline version."""

import json
from pathlib import Path

import pytest

from nipoppy_pipeline_tools.errors import SetupError
from nipoppy_pipeline_tools.pipeline_updates import draft
from nipoppy_pipeline_tools.schemas.update_history import UpdateHistory

DPATH_STYX = Path(__file__).resolve().parents[1] / "data" / "styx"


class FakeSteps:
    """Stands in for nipoppy pipeline create, the source diff and the curation.

    ``curation_error`` is raised by the curation after it created the output
    directory, or before if ``fail_before_start`` is set. ``calls`` maps each
    step to its arguments.
    """

    def __init__(self):
        self.curation_error = None
        self.fail_before_start = False
        self.calls = {}

    def create_pipeline(self, output_dir, pipeline_type, descriptor):
        self.calls["create"] = (output_dir, pipeline_type, descriptor)
        self.calls["descriptor"] = json.loads(Path(descriptor).read_text())
        output_dir.mkdir()
        (output_dir / "config.json").write_text("{}")

    def source_diff(self, repo, reference_version, version, directory):
        self.calls["diff"] = (repo, reference_version, version, directory)
        return "the diff"

    def curate_config(self, starting_dir, output_dir, reference_dir, diff, **kwargs):
        self.calls["curate"] = (starting_dir, output_dir, reference_dir, kwargs)
        self.calls["diff_text"] = Path(diff).read_text()
        if self.curation_error and self.fail_before_start:
            raise self.curation_error
        output_dir.mkdir()
        if self.curation_error:
            raise self.curation_error


@pytest.fixture
def steps(monkeypatch) -> FakeSteps:
    fake = FakeSteps()
    for name in ("create_pipeline", "source_diff", "curate_config"):
        monkeypatch.setattr(draft, name, getattr(fake, name))
    return fake


def _draft(repo, version="1.2.0"):
    return draft.draft_config(
        repo,
        "tool",
        version,
        DPATH_STYX / "count.json",
        repo / "checkout",
        pr_description_path=repo / "pr.md",
    )


def _history(repo):
    return UpdateHistory.read(repo / ".nipoppy-pipeline-tools" / "update_history.json")


def test_draft_config(update_repo, steps):
    new_dir = _draft(update_repo)

    assert new_dir == update_repo / "pipelines" / "processing" / "tool-1.2.0"
    assert steps.calls["create"][1] == "processing"
    assert steps.calls["descriptor"]["schema-version"] == "0.5"
    assert steps.calls["diff"] == (update_repo / "checkout", "1.1.0", "1.2.0", "tool")
    assert steps.calls["diff_text"] == "the diff"
    _, output_dir, reference_dir, kwargs = steps.calls["curate"]
    assert output_dir == new_dir
    assert reference_dir == update_repo / "pipelines" / "processing" / "tool-1.1.0"
    assert kwargs["github_repo"] == "example/tool"
    assert kwargs["version_source"] == "releases"
    assert kwargs["pr_description_path"] == update_repo / "pr.md"
    assert kwargs["repo_root"] == update_repo
    assert _history(update_repo).pipelines["tool"] == ["1.0.0", "1.1.0", "1.2.0"]


def test_draft_config_records_version_when_curation_fails(update_repo, steps):
    steps.curation_error = RuntimeError("still has issues")

    with pytest.raises(RuntimeError, match="still has issues"):
        _draft(update_repo)

    assert _history(update_repo).latest("tool") == "1.2.0"


def test_draft_config_records_nothing_when_curation_did_not_start(update_repo, steps):
    steps.curation_error = FileNotFoundError("no config.json")
    steps.fail_before_start = True

    with pytest.raises(FileNotFoundError):
        _draft(update_repo)

    assert _history(update_repo).latest("tool") == "1.1.0"


def test_draft_config_needs_update_settings(update_repo, steps):
    with pytest.raises(SetupError, match="no updates settings"):
        draft.draft_config(
            update_repo, "other", "1.0", DPATH_STYX / "count.json", update_repo
        )


def test_prepare_descriptor_keeps_schema_0_5(tmp_path):
    source = tmp_path / "source.json"
    descriptor = json.loads((DPATH_STYX / "count.json").read_text())
    source.write_text(json.dumps(draft.convert_descriptor(descriptor)))

    draft.prepare_descriptor(source, tmp_path / "out.json")

    assert json.loads((tmp_path / "out.json").read_text())["schema-version"] == "0.5"


def test_prepare_descriptor_invalid(tmp_path):
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"name": "tool", "schema-version": "0.5"}))

    with pytest.raises(SetupError, match="not a valid Boutiques descriptor"):
        draft.prepare_descriptor(source, tmp_path / "out.json")
