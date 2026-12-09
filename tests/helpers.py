"""Helpers shared by the tests."""

import subprocess
from pathlib import Path

DATA = Path(__file__).parent / "data" / "simulation"
"""Test bundles, one directory per pipeline."""

TOOL_PATH = "pipelines/processing/tool-1.0.0"
"""Where most tests put the test bundle, relative to the repo root."""


def git(repo: Path, *args: str) -> str:
    """Run git in REPO with a test identity and return its output."""
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def by_id(result, check_id: str) -> list:
    """Return the findings of a tier result with this check id."""
    return [f for f in result.findings if f.check_id == check_id]
