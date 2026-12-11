"""Tests of the source code diff between two pipeline versions."""

from pathlib import Path

import pytest
from helpers import git

from nipoppy_pipeline_tools.git import GitError
from nipoppy_pipeline_tools.pipeline_updates.source_diff import (
    _is_source,
    find_tag,
    source_diff,
)


@pytest.mark.parametrize(
    "path,expected",
    [
        ("pkg/module.py", True),
        ("pkg/sub/module.py", True),
        ("pkg/tests/test_module.py", False),
        ("pkg/sub/tests/data.json", False),
        ("pkg/conftest.py", False),
        ("pkg/test_module.py", False),
        ("pkg/test_data.json", True),
        ("other/module.py", False),
        ("pkgx/module.py", False),
    ],
)
def test_is_source(path, expected):
    assert _is_source(path, "pkg") is expected


@pytest.fixture
def repo(tmp_path) -> Path:
    """Return a repo with tags 1.0 and 2.0 that change source and test files."""
    repo = tmp_path / "repo"
    (repo / "pkg" / "tests").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "pkg" / "module.py").write_text("x = 1\n")
    (repo / "pkg" / "tests" / "test_module.py").write_text("a = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "1.0")
    git(repo, "tag", "1.0")
    (repo / "pkg" / "module.py").write_text("x = 2\n")
    (repo / "pkg" / "tests" / "test_module.py").write_text("a = 2\n")
    (repo / "README.md").write_text("readme\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "2.0")
    git(repo, "tag", "2.0")
    return repo


def test_source_diff_leaves_out_tests_and_other_directories(repo):
    diff = source_diff(repo, "1.0", "2.0", "pkg")

    assert "pkg/module.py" in diff
    assert "+x = 2" in diff
    assert "test_module.py" not in diff
    assert "README.md" not in diff


def test_source_diff_empty_when_no_source_changed(repo):
    assert source_diff(repo, "1.0", "2.0", "other") == ""


def test_source_diff_unknown_ref(repo):
    with pytest.raises(GitError, match="No tag of version 3.0"):
        source_diff(repo, "1.0", "3.0", "pkg")


def test_source_diff_finds_v_prefixed_tags(repo):
    git(repo, "tag", "v2.1", "2.0")

    assert source_diff(repo, "1.0", "2.1", "pkg") == source_diff(
        repo, "1.0", "2.0", "pkg"
    )


def test_find_tag_prefers_exact_name(repo):
    git(repo, "tag", "v1.0", "1.0")

    assert find_tag(repo, "1.0") == "1.0"
    assert find_tag(repo, "v1.0") == "v1.0"
