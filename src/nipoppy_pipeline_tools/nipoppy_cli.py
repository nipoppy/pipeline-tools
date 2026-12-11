"""Run Nipoppy's command-line interface in a subprocess."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from nipoppy.utils.utils import FPATH_DEFAULT_LAYOUT

# Keeps Nipoppy's console output on one line per message and free of colour
# codes, so messages can be read back from it.
CONSOLE_ENV = {"COLUMNS": "10000", "NO_COLOR": "1"}
# Empty, so that nipoppy init makes containers/ a plain directory of the study
# instead of a link to a shared store. Unsetting it isn't enough: Nipoppy would
# then take it from <study>/.env or ~/.nipoppy/.env.
NO_CONTAINER_STORE_ENV = {"NIPOPPY_CONTAINER_STORE": ""}
BOX_CHARACTERS = " \t│─╭╮╰╯"

# Nipoppy's message after an upload, e.g. "Pipeline successfully uploaded at
# https://doi.org/10.5281/zenodo.123".
UPLOADED_MESSAGE = "successfully uploaded at"
DOI_RECORD_ID = re.compile(r"zenodo\.(\d+)")

# Given explicitly so that NIPOPPY_LAYOUT, from the environment or a .env file,
# doesn't change where Nipoppy puts the study's files.
LAYOUT_ARGS = ("--layout", str(FPATH_DEFAULT_LAYOUT))


class NipoppyCLIError(Exception):
    """A Nipoppy command exited with an error."""


def executable(name: str) -> str:
    """Return the path of command ``name`` next to the Python interpreter, if any.

    Otherwise returns ``name``, to be found on PATH. The interpreter's directory
    comes first so that ``nipoppy`` and ``bosh`` are the installed versions.
    """
    candidate = Path(sys.executable).parent / name
    return str(candidate) if candidate.exists() else name


def nipoppy_env() -> dict[str, str]:
    """Return the environment for Nipoppy commands."""
    return {**os.environ, **CONSOLE_ENV, **NO_CONTAINER_STORE_ENV}


def run_nipoppy(*args: str) -> None:
    """Run ``nipoppy`` with ``args``.

    Raises NipoppyCLIError with the subcommand (the arguments before the first
    option) and the last line of its output if it fails.
    """
    process = subprocess.run(
        [executable("nipoppy"), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=nipoppy_env(),
    )
    if process.returncode != 0:
        # Nipoppy prints errors in boxes; keep the text inside them.
        lines = [
            text
            for line in (process.stdout + process.stderr).splitlines()
            if (text := line.strip(BOX_CHARACTERS))
        ]
        command = []
        for arg in args:
            if arg.startswith("-"):
                break
            command.append(arg)
        detail = lines[-1] if lines else "no output"
        raise NipoppyCLIError(
            f"nipoppy {' '.join(command)} exited with {process.returncode}: {detail}"
        )


def init_study(study_root: Path, *args: str) -> None:
    """Create a study at ``study_root`` with Nipoppy's default config and layout.

    Its ``containers`` folder is a plain, empty directory of the study, whatever
    NIPOPPY_CONTAINER_STORE says. ``args`` are added to ``nipoppy init``.
    """
    run_nipoppy(
        "init",
        "--study",
        str(study_root),
        "--default-config",
        *LAYOUT_ARGS,
        *args,
    )


def install_pipeline(study_root: Path, source: Path) -> None:
    """Install the bundle at ``source`` in the study, without its container."""
    run_nipoppy(
        "pipeline",
        "install",
        "--study",
        str(study_root),
        "--skip-container",
        *LAYOUT_ARGS,
        str(source),
    )


def create_pipeline(output_dir: Path, pipeline_type: str, descriptor: Path) -> None:
    """Write starting config files for ``descriptor`` to the new ``output_dir``."""
    run_nipoppy(
        "pipeline",
        "create",
        "--type",
        pipeline_type,
        "--source-descriptor",
        str(descriptor),
        str(output_dir),
    )


@dataclass
class UploadResult:
    """Outcome of ``nipoppy pipeline upload``."""

    succeeded: bool
    # Id of the uploaded Zenodo record; None if nothing was uploaded, e.g. because
    # the files were the same as the latest version.
    record_id: str | None = None


def upload_pipeline(
    pipeline_dir: Path,
    password_file: Path,
    zenodo_id: str | None = None,
    community: bool = False,
) -> UploadResult:
    """Upload ``pipeline_dir`` to Zenodo with ``nipoppy pipeline upload --yes``.

    Nipoppy's output is copied to stdout as it runs.
    """
    args = ["pipeline", "upload", "--password-file", str(password_file), "--yes"]
    if zenodo_id is not None:
        args += ["--zenodo-id", zenodo_id]
    if community:
        args.append("--community")
    args.append(str(pipeline_dir))
    process = subprocess.Popen(
        [executable("nipoppy"), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=nipoppy_env(),
    )
    record_id = None
    for line in process.stdout:
        sys.stdout.write(line)
        if UPLOADED_MESSAGE in line and (match := DOI_RECORD_ID.search(line)):
            record_id = match.group(1)
    return UploadResult(process.wait() == 0, record_id)
