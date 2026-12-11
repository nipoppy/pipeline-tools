"""Tests of the check that a pipeline's parser entry point can be imported."""

import subprocess
import sys
from pathlib import Path

import pytest

from nipoppy_pipeline_tools.pipeline_updates import probe_parser
from nipoppy_pipeline_tools.pipeline_updates.probe_parser import (
    EXIT_IMPORT_FAILED,
    EXIT_MISSING,
    EXIT_OK,
    EXIT_USAGE,
    probe,
)

PARSER = "def build_parser():\n    return None\n"


@pytest.fixture
def packages(tmp_path, monkeypatch) -> Path:
    """Return a directory on sys.path with a package ``fakepipe``.

    ``fakepipe.cli`` has a parser, ``fakepipe.broken`` imports a missing
    dependency and ``fakepipe.raises`` fails with an AttributeError on import.
    """
    package = tmp_path / "fakepipe"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "cli.py").write_text(PARSER)
    (package / "broken.py").write_text("import not_installed_dependency\n" + PARSER)
    (package / "raises.py").write_text("import os\nos.not_there\n" + PARSER)
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in list(sys.modules):
        if name.split(".")[0] == "fakepipe":
            monkeypatch.delitem(sys.modules, name)
    return tmp_path


@pytest.mark.parametrize(
    "location,expected",
    [
        ("fakepipe.cli:build_parser", EXIT_OK),
        ("fakepipe.broken:build_parser", EXIT_IMPORT_FAILED),
        ("fakepipe.raises:build_parser", EXIT_IMPORT_FAILED),
        ("fakepipe.missing:build_parser", EXIT_MISSING),
        ("otherpipe.cli:build_parser", EXIT_MISSING),
        ("fakepipe.cli:missing", EXIT_MISSING),
        ("fakepipe.cli", EXIT_USAGE),
    ],
)
def test_probe(packages, location, expected):
    code, message = probe(location)

    assert code == expected, message


@pytest.mark.parametrize(
    "location,expected",
    [("fakepipe.cli:build_parser", EXIT_OK), ("fakepipe.cli:missing", EXIT_MISSING)],
)
def test_script_exit_code(packages, location, expected):
    process = subprocess.run(
        [sys.executable, probe_parser.__file__, location],
        env={"PYTHONPATH": str(packages)},
        capture_output=True,
        text=True,
    )

    assert process.returncode == expected, process.stderr


def test_script_does_not_import_its_sibling_modules(tmp_path):
    # "styx" is also the name of a module next to the script.
    (tmp_path / "styx.py").write_text("from_pipeline = True\n")
    process = subprocess.run(
        [sys.executable, probe_parser.__file__, "styx:from_pipeline"],
        env={"PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
    )

    assert process.returncode == EXIT_OK, process.stderr
