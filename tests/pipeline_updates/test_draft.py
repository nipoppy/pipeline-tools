"""Tests of drafting the config files of a new pipeline version."""

import json
from pathlib import Path

import pytest
from conftest import write_bundle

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
        """Write a one-step config like Nipoppy's, named after the descriptor."""
        self.calls.setdefault("create", []).append(
            (output_dir, pipeline_type, descriptor)
        )
        data = json.loads(Path(descriptor).read_text())
        self.calls.setdefault("descriptor", []).append(data)
        output_dir.mkdir()
        config = {
            "NAME": data["name"],
            "VERSION": "1.2.0",
            "STEPS": [
                {
                    "INVOCATION_FILE": "invocation.json5",
                    "DESCRIPTOR_FILE": "descriptor.json",
                    "HPC_CONFIG_FILE": "hpc.json5",
                    "UPDATE_STATUS": True,
                }
            ],
            "PIPELINE_TYPE": pipeline_type,
        }
        (output_dir / "config.json").write_text(
            "// Nipoppy will apply string substitutions\n" + json.dumps(config)
        )
        (output_dir / "descriptor.json").write_text(json.dumps(data))
        (output_dir / "invocation.json5").write_text(json.dumps({"of": data["name"]}))
        (output_dir / "hpc.json5").write_text("{}")

    def source_diff(self, repo, reference_version, version, directory):
        self.calls["diff"] = (repo, reference_version, version, directory)
        return "the diff"

    def curate_config(self, starting_dir, output_dir, reference_dir, diff, **kwargs):
        self.calls["curate"] = (starting_dir, output_dir, reference_dir, kwargs)
        self.calls["diff_text"] = Path(diff).read_text()
        # the starting directory is removed once drafting ends
        self.calls["starting"] = {p.name: p.read_text() for p in starting_dir.iterdir()}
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


def _draft(repo, version="1.2.0", descriptors=None):
    return draft.draft_config(
        repo,
        "tool",
        version,
        descriptors or {None: DPATH_STYX / "count.json"},
        repo / "checkout",
        pr_description_path=repo / "pr.md",
    )


def _descriptor(tmp_path, name):
    """Write a valid descriptor named ``name`` and return its path."""
    data = json.loads((DPATH_STYX / "count.json").read_text())
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({**draft.convert_descriptor(data), "name": name}))
    return path


def test_draft_config_merges_descriptors_into_reference_steps(
    update_repo, steps, tmp_path
):
    write_bundle(
        update_repo,
        "tool",
        "1.1.1",
        steps=[
            {
                "NAME": "prepare",
                "DESCRIPTOR_FILE": "descriptor-helper.json",
                "INVOCATION_FILE": "invocation-[[STEP_NAME]].json",
                "ANALYSIS_LEVEL": "group",
            },
            {
                "NAME": "convert",
                "DESCRIPTOR_FILE": "descriptor-tool.json",
                "INVOCATION_FILE": "invocation-[[STEP_NAME]].json",
                "UPDATE_STATUS": True,
            },
        ],
    )
    history_path = update_repo / ".nipoppy-pipeline-tools" / "update_history.json"
    UpdateHistory(pipelines={"tool": ["1.0.0", "1.1.1"]}).write(history_path)

    _draft(
        update_repo,
        descriptors={
            "descriptor-helper.json": _descriptor(tmp_path, "helper"),
            "descriptor-tool.json": _descriptor(tmp_path, "tool"),
        },
    )

    starting = steps.calls["starting"]
    config_text = starting["config.json"]
    assert config_text.startswith("// Nipoppy will apply string substitutions\n")
    config = json.loads(config_text.split("\n", 1)[1])
    # the rest of config.json comes from the pipeline's own descriptor
    assert config["NAME"] == "tool"
    assert config["STEPS"] == [
        {
            "NAME": name,
            "INVOCATION_FILE": "invocation-[[STEP_NAME]].json5",
            "DESCRIPTOR_FILE": f"descriptor-{descriptor}.json",
            "HPC_CONFIG_FILE": "hpc.json5",
            "UPDATE_STATUS": True,
        }
        for name, descriptor in (("prepare", "helper"), ("convert", "tool"))
    ]
    assert json.loads(starting["invocation-prepare.json5"]) == {"of": "helper"}
    assert json.loads(starting["invocation-convert.json5"]) == {"of": "tool"}
    assert json.loads(starting["descriptor-helper.json"])["name"] == "helper"
    assert sorted(starting) == [
        "config.json",
        "descriptor-helper.json",
        "descriptor-tool.json",
        "hpc.json5",
        "invocation-convert.json5",
        "invocation-prepare.json5",
    ]
    assert len(steps.calls["create"]) == 2


@pytest.mark.parametrize(
    "descriptors,match",
    [
        ({None: "one"}, "uses 2 descriptors"),
        ({"descriptor-helper.json": "one"}, "must be those of the reference"),
    ],
)
def test_draft_config_descriptors_must_match_reference(
    update_repo, steps, tmp_path, descriptors, match
):
    write_bundle(
        update_repo,
        "tool",
        "1.1.1",
        steps=[
            {"NAME": "prepare", "DESCRIPTOR_FILE": "descriptor-helper.json"},
            {"NAME": "convert", "DESCRIPTOR_FILE": "descriptor-tool.json"},
        ],
    )
    history_path = update_repo / ".nipoppy-pipeline-tools" / "update_history.json"
    UpdateHistory(pipelines={"tool": ["1.1.1"]}).write(history_path)
    path = _descriptor(tmp_path, "tool")

    with pytest.raises(SetupError, match=match):
        _draft(update_repo, descriptors={k: path for k in descriptors})


def _history(repo):
    return UpdateHistory.read(repo / ".nipoppy-pipeline-tools" / "update_history.json")


def test_draft_config(update_repo, steps):
    new_dir = _draft(update_repo)

    assert new_dir == update_repo / "pipelines" / "processing" / "tool-1.2.0"
    assert steps.calls["create"][0][1] == "processing"
    assert steps.calls["descriptor"][0]["schema-version"] == "0.5"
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
            update_repo, "other", "1.0", {None: DPATH_STYX / "count.json"}, update_repo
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
