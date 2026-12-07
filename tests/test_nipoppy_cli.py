"""Tests for running Nipoppy's CLI."""

import io
import subprocess
from pathlib import Path

import pytest

from nipoppy_pipeline_tools import nipoppy_cli


class Commands(list):
    """Command lines run, answered with ``result``."""

    result = subprocess.CompletedProcess([], 0, stdout="", stderr="")


@pytest.fixture
def commands(monkeypatch) -> Commands:
    ran = Commands()

    def run(args, **kwargs):
        ran.append(args)
        return ran.result

    monkeypatch.setattr(nipoppy_cli.subprocess, "run", run)
    return ran


class Uploads(list):
    """Command lines started with Popen, answered with ``output`` and ``returncode``."""

    output = (
        "INFO Pipeline successfully uploaded at https://doi.org/10.5281/zenodo.42\n"
    )
    returncode = 0


@pytest.fixture
def uploads(monkeypatch) -> Uploads:
    started = Uploads()

    class Process:
        def __init__(self, args, **kwargs):
            started.append(args)
            self.stdout = io.StringIO(started.output)

        def wait(self):
            return started.returncode

    monkeypatch.setattr(nipoppy_cli.subprocess, "Popen", Process)
    return started


class TestUploadPipeline:
    def test_new_record(self, uploads, capsys):
        result = nipoppy_cli.upload_pipeline(Path("pipe"), Path("token"))
        assert result == nipoppy_cli.UploadResult(True, "42")
        ([_, *args],) = uploads
        assert args == [
            "pipeline",
            "upload",
            "--password-file",
            "token",
            "--yes",
            "pipe",
        ]
        assert "zenodo.42" in capsys.readouterr().out

    def test_new_version_in_community(self, uploads):
        nipoppy_cli.upload_pipeline(
            Path("pipe"), Path("token"), zenodo_id="7", community=True
        )
        ([_, *args],) = uploads
        assert args[-4:] == ["--zenodo-id", "7", "--community", "pipe"]

    def test_unchanged_files(self, uploads):
        uploads.output = "WARNING Pipeline files are unchanged; skipping upload\n"
        result = nipoppy_cli.upload_pipeline(Path("pipe"), Path("token"), "7")
        assert result == nipoppy_cli.UploadResult(True, None)

    def test_failure(self, uploads):
        uploads.returncode = 1
        assert not nipoppy_cli.upload_pipeline(Path("pipe"), Path("token")).succeeded


class TestRunNipoppy:
    def test_error_names_subcommand_and_last_line(self, commands):
        commands.result = subprocess.CompletedProcess(
            [], 3, stdout="starting\n", stderr="ERROR bad source\n\n"
        )
        with pytest.raises(nipoppy_cli.NipoppyCLIError) as error:
            nipoppy_cli.run_nipoppy("pipeline", "install", "--study", "s", "src")
        assert str(error.value) == (
            "nipoppy pipeline install exited with 3: ERROR bad source"
        )

    def test_error_text_taken_out_of_its_box(self, commands):
        stderr = "╭─ Error ──────╮\n│ No such option '--study'. │\n╰──────────────╯\n"
        commands.result = subprocess.CompletedProcess([], 2, stdout="", stderr=stderr)
        with pytest.raises(nipoppy_cli.NipoppyCLIError) as error:
            nipoppy_cli.run_nipoppy("init", "--study", "s")
        assert str(error.value) == (
            "nipoppy init exited with 2: No such option '--study'."
        )


class TestStudyCommands:
    def test_init_pins_layout(self, commands, tmp_path):
        nipoppy_cli.init_study(tmp_path / "study", "--bids-source", "bids")
        ([_, *args],) = commands
        assert "--container-store" not in args
        assert args[args.index("--layout") + 1] == str(nipoppy_cli.FPATH_DEFAULT_LAYOUT)
        assert args[-2:] == ["--bids-source", "bids"]

    @pytest.mark.parametrize("source", ["environment", "home .env", "study .env"])
    def test_init_ignores_container_store(self, tmp_path, monkeypatch, source):
        """Real Nipoppy: containers/ stays a directory of the study."""
        store = tmp_path / "store"
        store.mkdir()
        study_root = tmp_path / "study"
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("NIPOPPY_CONTAINER_STORE", raising=False)
        line = f"NIPOPPY_CONTAINER_STORE={store}\n"
        if source == "environment":
            monkeypatch.setenv("NIPOPPY_CONTAINER_STORE", str(store))
        elif source == "home .env":
            (home / ".nipoppy").mkdir(parents=True)
            (home / ".nipoppy" / ".env").write_text(line)
        else:
            study_root.mkdir()
            (study_root / ".env").write_text(line)
            # nipoppy init refuses a non-empty directory without --force.
        args = ("--force",) if source == "study .env" else ()
        nipoppy_cli.init_study(study_root, *args)
        containers = study_root / "containers"
        assert containers.is_dir() and not containers.is_symlink()

    def test_install_pins_layout(self, commands):
        nipoppy_cli.install_pipeline(Path("study"), Path("bundle"))
        ([_, *args],) = commands
        assert "--layout" in args
        assert args[-1] == "bundle"
