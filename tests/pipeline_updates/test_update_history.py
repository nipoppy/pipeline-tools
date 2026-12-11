"""Tests of update_history.json."""

import json

import pytest

from nipoppy_pipeline_tools.schemas.update_history import UpdateHistory


def test_read_missing_file(tmp_path):
    assert UpdateHistory.read(tmp_path / "missing.json").pipelines == {}


def test_write_sorts_pipelines_and_versions(tmp_path):
    path = tmp_path / "history.json"
    history = UpdateHistory(pipelines={"mriqc": ["24.0.2"], "fmriprep": ["25.2.5"]})
    history.add("fmriprep", "20.2.7")
    history.add("fmriprep", "25.10.0")
    history.write(path)

    assert json.loads(path.read_text()) == {
        "schema_version": "1.0",
        "pipelines": {
            "fmriprep": ["20.2.7", "25.2.5", "25.10.0"],
            "mriqc": ["24.0.2"],
        },
    }
    assert UpdateHistory.read(path).latest("fmriprep") == "25.10.0"


@pytest.mark.parametrize("existing,indent", [(None, "  "), ("    ", "    ")])
def test_write_keeps_indentation(tmp_path, existing, indent):
    path = tmp_path / "history.json"
    if existing is not None:
        path.write_text(json.dumps({"schema_version": "1.0"}, indent=existing))
    UpdateHistory(pipelines={"fmriprep": ["25.2.5"]}).write(path)

    assert path.read_text().splitlines()[1].startswith(f'{indent}"')


def test_add_new_pipeline_and_existing_version():
    history = UpdateHistory()
    history.add("tool", "1.0")
    history.add("tool", "1.0")

    assert history.pipelines == {"tool": ["1.0"]}


def test_latest():
    history = UpdateHistory(pipelines={"tool": ["1.10.0", "1.9.0"]})

    assert history.latest("tool") == "1.10.0"
    assert history.latest("other") is None


@pytest.mark.parametrize(
    "data,match",
    [
        ({"pipelines": {}}, "no schema_version"),
        ({"schema_version": "2.0", "pipelines": {}}, "reads 1.x"),
        ({"schema_version": "1.0", "pipelines": {"tool": ["main"]}}, "not a valid"),
    ],
)
def test_read_invalid(tmp_path, data, match):
    path = tmp_path / "history.json"
    path.write_text(json.dumps(data))

    with pytest.raises(ValueError, match=match):
        UpdateHistory.read(path)


def test_add_invalid_version():
    with pytest.raises(ValueError, match="not a valid version"):
        UpdateHistory().add("tool", "latest")
