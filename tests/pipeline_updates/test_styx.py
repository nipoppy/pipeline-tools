"""Tests of the conversion of 0.5+styx Boutiques descriptors to schema 0.5."""

import json
from pathlib import Path

import pytest
from boutiques import bosh
from boutiques.invocationSchemaHandler import InvocationValidationError

from nipoppy_pipeline_tools.pipeline_updates.styx import convert_descriptor

DPATH_STYX = Path(__file__).resolve().parents[1] / "data" / "styx"
FIXTURES = sorted(path.name for path in DPATH_STYX.glob("*.json"))


def _convert(fixture: str) -> dict:
    return convert_descriptor(json.loads((DPATH_STYX / fixture).read_text()))


def _inputs_by_id(descriptor: dict) -> dict:
    return {input_["id"]: input_ for input_ in descriptor["inputs"]}


def _write(tmp_path: Path, name: str, content: dict) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(content))
    return path


def _simulate(tmp_path: Path, descriptor: dict, invocation: dict) -> str:
    """Return the command line that official Boutiques builds for ``invocation``."""
    fpath_descriptor = _write(tmp_path, "descriptor.json", descriptor)
    fpath_invocation = _write(tmp_path, "invocation.json", invocation)
    output = bosh(
        ["exec", "simulate", str(fpath_descriptor), "-i", str(fpath_invocation)]
    )
    return output.shell_command


@pytest.mark.parametrize("fixture", FIXTURES)
def test_converted_descriptor_is_valid(fixture, tmp_path):
    converted = _convert(fixture)
    assert converted["schema-version"] == "0.5"
    assert all(isinstance(input_["type"], str) for input_ in converted["inputs"])
    # raises if invalid
    bosh(["validate", str(_write(tmp_path, fixture, converted))])


def test_input_is_not_modified():
    descriptor = json.loads((DPATH_STYX / "mutex_valued.json").read_text())
    original = json.loads(json.dumps(descriptor))
    convert_descriptor(descriptor)
    assert descriptor == original


def test_nargs_optional():
    inputs = _inputs_by_id(_convert("nargs_optional.json"))
    assert inputs["cifti_output"] == {
        "id": "cifti_output",
        "description": "Default: false",
        "type": "String",
        "value-key": "[CIFTI_OUTPUT]",
        "optional": True,
        "value-choices": ["91k", "170k"],
        "name": "cifti_output",
        "command-line-flag": "--cifti-output",
        "list": True,
        "min-list-entries": 0,
        "max-list-entries": 1,
    }
    assert inputs["nprocs"]["type"] == "Number"
    assert inputs["nprocs"]["integer"] is True
    assert inputs["hmc_init_frame"]["command-line-flag"] == "--hmc-init-frame"


@pytest.mark.parametrize(
    "invocation,expected",
    [
        ({"cifti_output": []}, "tool d --cifti-output"),
        ({"cifti_output": ["170k"]}, "tool d --cifti-output 170k"),
        ({"nprocs": [4]}, "tool d --nprocs 4"),
        ({}, "tool d"),
    ],
)
def test_nargs_optional_command_line(invocation, expected, tmp_path):
    converted = _convert("nargs_optional.json")
    command = _simulate(tmp_path, converted, {"bids_dir": "d", **invocation})
    assert command.strip() == expected


def test_count():
    inputs = _inputs_by_id(_convert("count.json"))
    assert inputs["verbose"] == {
        "id": "verbose",
        "name": "verbose",
        "value-key": "[VERBOSE]",
        "type": "String",
        "list": True,
        "min-list-entries": 0,
        "value-choices": ["--verbose"],
        "optional": True,
    }


def test_count_command_line(tmp_path):
    converted = _convert("count.json")
    command = _simulate(tmp_path, converted, {"verbose": ["--verbose"] * 3})
    assert command.strip() == "tool --verbose --verbose --verbose"


def test_mutex_valued():
    converted = _convert("mutex_valued.json")
    assert converted["command-line"] == (
        "tool [FS_SUBJECTS_DIR] [RUN_RECONALL] [DICOM_DIR_TEMPLATE] [FILES]"
        " [ATLASES] [SKIP_PARCELLATION]"
    )
    inputs = _inputs_by_id(converted)
    assert list(inputs) == [
        "fs_subjects_dir",
        "run_reconall",
        "dicom_dir_template",
        "files",
        "atlases",
        "skip_parcellation",
    ]
    assert all(input_["optional"] for input_ in inputs.values())
    assert inputs["run_reconall"]["type"] == "Flag"
    assert inputs["run_reconall"]["command-line-flag"] == "--fs-no-reconall"
    assert inputs["files"]["list"] is True
    assert inputs["files"]["command-line-flag"] == "--files"

    groups = {group["id"]: group for group in converted["groups"]}
    assert groups["dicom_dir_template_or_files"] == {
        "id": "dicom_dir_template_or_files",
        "name": "dicom_dir_template_or_files",
        "members": ["dicom_dir_template", "files"],
        "mutually-exclusive": True,
        "one-is-required": True,
    }
    assert "one-is-required" not in groups["atlases_or_skip_parcellation"]


def test_mutex_valued_command_line(tmp_path):
    converted = _convert("mutex_valued.json")
    command = _simulate(
        tmp_path,
        converted,
        {"files": ["f1", "f2"], "run_reconall": True, "skip_parcellation": True},
    )
    assert command.strip() == "tool --fs-no-reconall --files f1 f2 --skip-parcellation"


@pytest.mark.parametrize(
    "invocation",
    [
        {"files": ["f"], "dicom_dir_template": "t"},  # mutually exclusive
        {"skip_parcellation": True},  # one of dicom_dir_template/files required
    ],
)
def test_mutex_valued_invalid_invocation(invocation, tmp_path):
    converted = _convert("mutex_valued.json")
    with pytest.raises(InvocationValidationError):
        _simulate(tmp_path, converted, invocation)


@pytest.mark.parametrize("fixture", ["boolean_optional.json", "mutex_flags.json"])
def test_plain_inputs_unchanged(fixture):
    original = json.loads((DPATH_STYX / fixture).read_text())
    converted = _convert(fixture)
    assert converted["inputs"] == original["inputs"]
    assert converted["command-line"] == original["command-line"]


def test_fmriprep():
    converted = _convert("fmriprep-25.2.8.json")
    inputs = _inputs_by_id(converted)
    assert len(inputs) == 70
    assert inputs["use_syn_sdc"]["command-line-flag"] == "--use-syn-sdc"
    assert inputs["use_syn_sdc"]["value-choices"] == ["warn", "error"]
    assert inputs["verbose"]["value-choices"] == ["--verbose"]
    assert "groups" not in converted


def test_styx_only_fields_are_dropped():
    descriptor = json.loads((DPATH_STYX / "count.json").read_text())
    descriptor["stdout-output"] = {"id": "log"}
    descriptor["inputs"].append(
        {
            "id": "in_file",
            "name": "in_file",
            "type": "File",
            "value-key": "[IN_FILE]",
            "mutable": True,
            "resolve-parent": True,
        }
    )
    converted = convert_descriptor(descriptor)
    assert "stdout-output" not in converted
    assert _inputs_by_id(converted)["in_file"] == {
        "id": "in_file",
        "name": "in_file",
        "type": "File",
        "value-key": "[IN_FILE]",
    }


def test_wrong_schema_version():
    descriptor = json.loads((DPATH_STYX / "count.json").read_text())
    descriptor["schema-version"] = "0.5"
    with pytest.raises(ValueError, match="Expected schema-version"):
        convert_descriptor(descriptor)


SUBPARSERS_INPUT = {
    "id": "command",
    "name": "command",
    "value-key": "[COMMAND]",
    "type": [
        {
            "id": "run",
            "command-line": "run [IN] [OUT]",
            "inputs": [
                {"id": "in", "name": "in", "type": "String", "value-key": "[IN]"},
                {"id": "out", "name": "out", "type": "String", "value-key": "[OUT]"},
            ],
        },
        {"id": "check", "command-line": "check", "inputs": []},
    ],
}

NESTED_INPUT = {
    "id": "outer",
    "name": "outer",
    "value-key": "[OUTER]",
    "type": {
        "id": "outer",
        "command-line": "--outer [INNER]",
        "inputs": [
            {
                "id": "inner",
                "name": "inner",
                "value-key": "[INNER]",
                "type": {"id": "inner", "command-line": "--inner", "inputs": []},
            }
        ],
    },
}


@pytest.mark.parametrize(
    "input_,match",
    [
        (SUBPARSERS_INPUT, "Cannot convert alternative 'run'"),
        (NESTED_INPUT, "Cannot convert sub-command input 'outer'"),
    ],
)
def test_unsupported_subcommand(input_, match):
    descriptor = json.loads((DPATH_STYX / "count.json").read_text())
    descriptor["command-line"] += f" {input_['value-key']}"
    descriptor["inputs"].append(input_)
    with pytest.raises(ValueError, match=match):
        convert_descriptor(descriptor)
