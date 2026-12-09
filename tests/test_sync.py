"""Tests for pulling from the mirror."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from nipoppy_pipeline_tools.cli import main
from nipoppy_pipeline_tools.schemas.zenodo_ids import ZenodoIds
from nipoppy_pipeline_tools.sync import Mirror, SyncResult

PATH = "pipelines/processing/tool-1.0.0"
CONFIG = json.dumps({"NAME": "tool", "VERSION": "1.0.0", "PIPELINE_TYPE": "processing"})
V1 = {"config.json": CONFIG, "a.json": "one"}
V2 = {"config.json": CONFIG, "b.json": "two"}


def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


def _add_record(mirror: Path, concept: str, record: str, files: dict[str, str]):
    directory = mirror / "records" / concept / record / "files"
    directory.mkdir(parents=True)
    for name, text in files.items():
        (directory / name).write_text(text)
    record = {
        "files": [
            {"key": k, "size": len(v), "checksum": f"md5:{_md5(v)}"}
            for k, v in files.items()
        ]
    }
    (directory.parent / "zenodo-record.json").write_text(json.dumps(record))


def _write_index(mirror: Path, entries: list[dict]) -> None:
    concepts = [
        {
            "concept_id": e["concept"],
            "latest_record_id": e["latest"],
            "pipeline_type": "processing",
            "pipeline_name": "tool",
            "pipeline_version": e.get("version", "1.0.0"),
            "config_schema_version": "1",
            "in_nipoppy_community": True,
            "path": f"records/{e['concept']}/{e['latest']}/files",
            "files": [
                {"key": k, "size": len(v), "md5": _md5(v)}
                for k, v in e["files"].items()
            ],
            "record_ids": e.get("record_ids", [e["latest"]]),
            "removed_record_ids": e.get("removed", []),
        }
        for e in entries
    ]
    (mirror / "index.json").write_text(
        json.dumps(
            {"schema_version": "1.0", "generated_at": "now", "concepts": concepts}
        )
    )


def _repo(tmp_path: Path, files: dict[str, str], ids: dict | None = None) -> Path:
    repo = tmp_path / "repo"
    bundle = repo / PATH
    bundle.mkdir(parents=True)
    for name, text in files.items():
        (bundle / name).write_text(text)
    if ids is not None:
        (repo / "zenodo_ids.json").write_text(
            json.dumps({"schema_version": "1.0", "concepts": ids})
        )
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    return repo


def _sync(repo: Path, mirror: Path, *args: str) -> str:
    summary = repo.parent / "summary.md"
    result = CliRunner().invoke(
        main,
        [
            "pull",
            "--repo-root",
            str(repo),
            "--mirror",
            str(mirror),
            "--summary",
            str(summary),
            *args,
        ],
    )
    assert result.exit_code == 0, result.output
    return summary.read_text()


@pytest.fixture
def mirror(tmp_path):
    root = tmp_path / "mirror"
    root.mkdir()
    return root


@pytest.fixture
def newer_mirror(mirror):
    _add_record(mirror, "c1", "10", V1)
    _add_record(mirror, "c1", "11", V2)
    _write_index(
        mirror,
        [{"concept": "c1", "latest": "11", "files": V2, "record_ids": ["10", "11"]}],
    )
    return mirror


class TestSummary:
    def test_header_and_mirror(self, tmp_path, newer_mirror):
        repo = _repo(tmp_path, V1, {"c1": {"path": PATH, "record_id": "10"}})
        summary = _sync(repo, newer_mirror)
        assert summary.startswith("# Update `zenodo_ids.json`\n")
        assert f"Pulled from the mirror at `{newer_mirror}`" in summary
        assert summary.index("Pulled from") < summary.index("## Updated")

    def test_github_mirror_is_linked(self):
        mirror = Mirror(
            "https://raw.githubusercontent.com/nipoppy/pipeline-store-mirror/main"
        )
        text = SyncResult().to_markdown(mirror=mirror)
        link = "https://github.com/nipoppy/pipeline-store-mirror"
        assert f"the [nipoppy/pipeline-store-mirror]({link}) repo" in text


class TestNewerVersion:
    def test_files_replaced_and_record_id_updated(self, tmp_path, newer_mirror):
        repo = _repo(tmp_path, V1, {"c1": {"path": PATH, "record_id": "10"}})
        summary = _sync(repo, newer_mirror)
        assert "10 -> 11" in summary
        names = sorted(p.name for p in (repo / PATH).iterdir())
        assert names == ["b.json", "config.json"]
        assert (repo / PATH / "b.json").read_text() == "two"
        assert ZenodoIds.read(repo / "zenodo_ids.json").concepts["c1"].record_id == "11"


class TestNotMirroredYet:
    def test_recorded_version_not_rolled_back(self, tmp_path, mirror):
        # Just published as 11; the mirror still only knows 10.
        _add_record(mirror, "c1", "10", V1)
        _write_index(mirror, [{"concept": "c1", "latest": "10", "files": V1}])
        repo = _repo(tmp_path, V2, {"c1": {"path": PATH, "record_id": "11"}})
        before = (repo / "zenodo_ids.json").read_text()
        summary = _sync(repo, mirror)
        assert "## Not in the mirror yet" in summary
        assert "version 11 not in the mirror yet" in summary
        assert (repo / PATH / "b.json").read_text() == "two"
        assert (repo / "zenodo_ids.json").read_text() == before


class TestOtherPipeline:
    def test_newer_version_of_another_pipeline_version_not_applied(
        self, tmp_path, mirror
    ):
        v2 = {**V2, "config.json": CONFIG.replace("1.0.0", "2.0.0")}
        _add_record(mirror, "c1", "10", V1)
        _add_record(mirror, "c1", "11", v2)
        _write_index(
            mirror,
            [
                {
                    "concept": "c1",
                    "latest": "11",
                    "files": v2,
                    "record_ids": ["10", "11"],
                    "version": "2.0.0",
                }
            ],
        )
        repo = _repo(tmp_path, V1, {"c1": {"path": PATH, "record_id": "10"}})
        before = (repo / "zenodo_ids.json").read_text()
        summary = _sync(repo, mirror)
        assert "different pipeline" in summary and "tool 2.0.0" in summary
        assert (repo / PATH / "a.json").read_text() == "one"
        assert (repo / "zenodo_ids.json").read_text() == before


class TestUnchanged:
    def test_nothing_written(self, tmp_path, mirror):
        _add_record(mirror, "c1", "10", V1)
        _write_index(mirror, [{"concept": "c1", "latest": "10", "files": V1}])
        repo = _repo(tmp_path, V1, {"c1": {"path": PATH, "record_id": "10"}})
        before = (repo / "zenodo_ids.json").read_text()
        summary = _sync(repo, mirror)
        assert "Up to date: 1" in summary
        assert (repo / "zenodo_ids.json").read_text() == before


class TestRemovedConcept:
    def test_missing_from_index_is_reported(self, tmp_path, mirror):
        _write_index(mirror, [])
        repo = _repo(tmp_path, V1, {"c1": {"path": PATH, "record_id": "10"}})
        summary = _sync(repo, mirror)
        assert "not in the mirror" in summary
        assert (repo / PATH / "a.json").read_text() == "one"

    def test_removed_version_is_reported(self, tmp_path, mirror):
        _add_record(mirror, "c1", "10", V1)
        _write_index(
            mirror, [{"concept": "c1", "latest": "10", "files": V1, "removed": ["10"]}]
        )
        repo = _repo(tmp_path, V1, {"c1": {"path": PATH, "record_id": "10"}})
        summary = _sync(repo, mirror)
        assert "was removed" in summary
        assert (repo / PATH / "a.json").read_text() == "one"


class TestPublishedLocally:
    def test_matching_bundle_is_added(self, tmp_path, mirror):
        _write_index(mirror, [{"concept": "c1", "latest": "10", "files": V1}])
        repo = _repo(tmp_path, V1)
        summary = _sync(repo, mirror)
        assert "concept c1" in summary
        entry = ZenodoIds.read(repo / "zenodo_ids.json").concepts["c1"]
        assert (entry.path, entry.record_id) == (PATH, "10")

    def test_older_version_is_added_then_updated(self, tmp_path, newer_mirror):
        repo = _repo(tmp_path, V1)
        summary = _sync(repo, newer_mirror)
        assert "concept c1, record 10" in summary and "10 -> 11" in summary
        assert ZenodoIds.read(repo / "zenodo_ids.json").concepts["c1"].record_id == "11"
        assert (repo / PATH / "b.json").read_text() == "two"

    def test_removed_older_version_not_matched(self, tmp_path, mirror):
        _add_record(mirror, "c1", "10", V1)
        _add_record(mirror, "c1", "11", V2)
        _write_index(
            mirror,
            [
                {
                    "concept": "c1",
                    "latest": "11",
                    "files": V2,
                    "record_ids": ["10", "11"],
                    "removed": ["10"],
                }
            ],
        )
        repo = _repo(tmp_path, V1)
        _sync(repo, mirror)
        assert not (repo / "zenodo_ids.json").exists()

    def test_different_files_not_added(self, tmp_path, mirror):
        _write_index(mirror, [{"concept": "c1", "latest": "10", "files": V2}])
        repo = _repo(tmp_path, V1)
        summary = _sync(repo, mirror)
        assert not (repo / "zenodo_ids.json").exists()
        assert "## Not linked to a Zenodo record" in summary
        assert f"`{PATH}`: files differ from concept c1 (latest record 10)" in summary

    def test_unpublished_pipeline_reported(self, tmp_path, mirror):
        _write_index(
            mirror, [{"concept": "c1", "latest": "10", "files": V1, "version": "2"}]
        )
        repo = _repo(tmp_path, V1)
        summary = _sync(repo, mirror)
        assert f"`{PATH}`: no Zenodo record of this pipeline" in summary

    def test_ambiguous_match_not_added(self, tmp_path, mirror):
        _write_index(
            mirror,
            [
                {"concept": "c1", "latest": "10", "files": V1},
                {"concept": "c2", "latest": "20", "files": V1},
            ],
        )
        repo = _repo(tmp_path, V1)
        summary = _sync(repo, mirror)
        assert not (repo / "zenodo_ids.json").exists()
        assert "matches several concepts: c1, c2" in summary


class TestLocalChanges:
    def test_reported_without_changing_files(self, tmp_path, mirror):
        _add_record(mirror, "c1", "10", V1)
        _write_index(mirror, [{"concept": "c1", "latest": "10", "files": V1}])
        repo = _repo(tmp_path, V2, {"c1": {"path": PATH, "record_id": "10"}})
        summary = _sync(repo, mirror)
        assert "Local changes not published" in summary
        assert (repo / PATH / "b.json").read_text() == "two"


class TestDryRun:
    def test_nothing_written(self, tmp_path, newer_mirror):
        repo = _repo(tmp_path, V1, {"c1": {"path": PATH, "record_id": "10"}})
        before = (repo / "zenodo_ids.json").read_text()
        summary = _sync(repo, newer_mirror, "--dry-run")
        assert "dry run" in summary and "10 -> 11" in summary
        assert (repo / "zenodo_ids.json").read_text() == before
        assert (repo / PATH / "a.json").exists()


class TestZenodoIdsOption:
    def test_relative_to_current_directory(self, tmp_path, newer_mirror, monkeypatch):
        repo = _repo(tmp_path, V1)
        (repo / "meta").mkdir()
        ids = repo / "meta" / "ids.json"
        ids.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "concepts": {"c1": {"path": PATH, "record_id": "10"}},
                }
            )
        )
        monkeypatch.chdir(repo / "meta")
        summary = _sync(repo, newer_mirror, "--zenodo-ids", "ids.json")
        assert "10 -> 11" in summary
        assert ZenodoIds.read(ids).concepts["c1"].record_id == "11"


class TestErrors:
    def test_other_major_index_version_fails(self, tmp_path, mirror):
        _write_index(mirror, [])
        index = json.loads((mirror / "index.json").read_text())
        index["schema_version"] = "2.0"
        (mirror / "index.json").write_text(json.dumps(index))
        repo = _repo(tmp_path, V1)
        result = CliRunner().invoke(
            main, ["pull", "--repo-root", str(repo), "--mirror", str(mirror)]
        )
        assert result.exit_code == 2
        assert "schema_version" in result.output

    @pytest.mark.parametrize("path", ["", ".", "/abs", "../outside", "a/../.."])
    def test_path_outside_repo_fails(self, tmp_path, newer_mirror, path):
        repo = _repo(tmp_path, V1, {"c1": {"path": path, "record_id": "10"}})
        result = CliRunner().invoke(
            main,
            ["pull", "--repo-root", str(repo), "--mirror", str(newer_mirror)],
        )
        assert result.exit_code == 2
        assert "inside the repo" in result.output
        assert (repo / PATH / "a.json").exists() and (repo / ".git").exists()

    def test_missing_mirror_fails(self, tmp_path):
        repo = _repo(tmp_path, V1)
        result = CliRunner().invoke(
            main,
            [
                "pull",
                "--repo-root",
                str(repo),
                "--mirror",
                str(tmp_path / "no"),
            ],
        )
        assert result.exit_code == 2
