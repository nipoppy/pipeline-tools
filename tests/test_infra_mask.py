"""Tests of infra/slurm/mask.sh, which masks cluster paths in job outputs."""

import subprocess
from pathlib import Path

import pytest

MASK_SH = Path(__file__).parents[1] / "infra" / "slurm" / "mask.sh"
MASKS = [
    "/scratch/u1/e2e/jobs", "<jobs_dir>",
    "/lustre09/project/42/u1/cache", "<cache_dir>",
    "/project/42/u1/cache", "<cache_dir>",
    "/scratch/u1", "<scratch_dir>",
    "/home/u1", "<home_dir>",
    "/a.b|c", "<odd>",
    "--word", "def-lab", "<account>",
    "--word", "u1", "<user>",
]  # fmt: skip


def bash(script: str, *args: str, stdin: str = "") -> str:
    """Run ``script`` after sourcing mask.sh, and return its stdout."""
    result = subprocess.run(
        ["bash", "-c", f'source "{MASK_SH}"; {script}', "bash", *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def masked(text: str) -> str:
    return bash('mask_stream "$(mask_sed_script "$@")"', *MASKS, stdin=text)


@pytest.mark.parametrize(
    "text,expected",
    [
        # The longest path wins over one it starts with.
        ("/scratch/u1/e2e/jobs/job-1/work", "<jobs_dir>/job-1/work"),
        ("/scratch/u1/other", "<scratch_dir>/other"),
        (
            "bind /lustre09/project/42/u1/cache/data:/data",
            "bind <cache_dir>/data:/data",
        ),
        ("/project/42/u1/cache/licenses", "<cache_dir>/licenses"),
        ("HOME=/home/u1 and /home/u10", "HOME=<home_dir> and <home_dir>0"),
        # Regex and sed characters in a value are literal.
        ("/a.b|c/x and /aXb|c", "<odd>/x and /aXb|c"),
        # Words only as whole words, after the paths.
        ("user u1, account def-lab", "user <user>, account <account>"),
        ("u10 xu1 def-labs", "u10 xu1 def-labs"),
        ("/var/u1/x", "/var/<user>/x"),
        ("nothing to mask", "nothing to mask"),
    ],
)
def test_mask_stream(text, expected):
    assert masked(text + "\n") == expected + "\n"


def test_empty_values_are_skipped():
    script = bash('mask_sed_script "$@"', "", "<empty>", "--word", "", "<user>")
    assert script == ""


def test_mask_files_masks_every_file(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "run.log").write_text("cd /scratch/u1/e2e/jobs/job-1\n")
    (tmp_path / "report.json").write_text('{"path": "/home/u1/x"}\n')
    # A log with a null byte, which grep would take for a binary file.
    (tmp_path / "logs" / "tool.log").write_bytes(b"out\x00 /home/u1/x\n")
    bash('mask_files "$(mask_sed_script "${@:2}")" "$1"', str(tmp_path), *MASKS)
    assert (tmp_path / "logs" / "run.log").read_text() == "cd <jobs_dir>/job-1\n"
    assert (tmp_path / "report.json").read_text() == '{"path": "<home_dir>/x"}\n'
    assert (tmp_path / "logs" / "tool.log").read_bytes() == b"out\x00 <home_dir>/x\n"
