"""Tests for the publication tier and the publish command, with Zenodo mocked."""

import json
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner
from helpers import TOOL_PATH, git
from nipoppy.zenodo_api import ZenodoAPIError

from nipoppy_pipeline_tools import checking, cli, zenodo
from nipoppy_pipeline_tools import publish as publishing
from nipoppy_pipeline_tools.bundle import Bundle, bundle_files
from nipoppy_pipeline_tools.catalog import CHECK_CATALOG
from nipoppy_pipeline_tools.config import ChecksConfig, Policy, Setup
from nipoppy_pipeline_tools.findings import (
    PipelineReport,
    Report,
    Tier,
    TierResult,
    TierStatus,
)
from nipoppy_pipeline_tools.nipoppy_cli import UploadResult
from nipoppy_pipeline_tools.tiers import publication as pub
from nipoppy_pipeline_tools.tiers.base import REGISTRY, CheckContext
from nipoppy_pipeline_tools.tiers.publication import checks as pub_checks
from nipoppy_pipeline_tools.tiers.runner import run_tier

PUBLICATION_IDS = {i for i, (t, _, _) in CHECK_CATALOG.items() if t == Tier.PUBLICATION}


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    bundle = root / TOOL_PATH
    bundle.mkdir(parents=True)
    (bundle / "config.json").write_text(
        json.dumps({"NAME": "tool", "VERSION": "1.0.0", "PIPELINE_TYPE": "processing"})
    )
    (bundle / "invocation.json").write_text("{}")
    git(root, "init", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-m", "init")
    return root


@pytest.fixture
def bundle(repo) -> Bundle:
    return Bundle.from_dir(repo / TOOL_PATH)


def make_report(bundle: Bundle, statuses=None, files="current") -> Report:
    statuses = statuses or {Tier.STATIC: "passed", Tier.SIMULATION: "passed"}
    return Report(
        tool_version="0",
        nipoppy_version="0",
        tiers_requested=[],
        pipelines=[
            PipelineReport(
                path=TOOL_PATH,
                pipeline_type="processing",
                pipeline_name="tool",
                pipeline_version="1.0.0",
                files=bundle_files(bundle.path) if files == "current" else files,
                tiers={
                    t.value: TierResult(tier=t, status=TierStatus(s))
                    for t, s in statuses.items()
                },
            )
        ],
    )


class FakeZenodo:
    def __init__(self, latest=None, error=None):
        self.latest, self.error = latest, error
        self.closed = False

    def close(self):
        self.closed = True

    def get_latest_version_id(self, record_id):
        if self.error:
            raise self.error
        return self.latest or record_id


def make_ctx(repo, bundle, report="default", **kwargs) -> CheckContext:
    if report == "default":
        report = make_report(bundle)
    return CheckContext(
        repo_root=repo, bundles=[bundle], validated_report=report, **kwargs
    )


def ids_json(record_id):
    return json.dumps(
        {
            "schema_version": "1.0",
            "concepts": {"1": {"path": TOOL_PATH, "record_id": record_id}},
        }
    )


def write_ids(repo, record_id="5"):
    (repo / "zenodo_ids.json").write_text(ids_json(record_id))


def run(check_id, bundle, ctx):
    return REGISTRY[check_id].function(bundle, ctx)


class TestTier:
    def test_complete(self):
        assert pub.COMPLETE
        assert PUBLICATION_IDS <= set(REGISTRY)

    def test_all_pass(self, repo, bundle):
        result = run_tier(Tier.PUBLICATION, bundle, make_ctx(repo, bundle))
        assert result.status == TierStatus.PASSED
        assert sorted(result.checks_run) == sorted(PUBLICATION_IDS)


class TestUnchangedFiles:
    check_id = "publication/unchanged-files"

    def test_pass(self, repo, bundle):
        assert run(self.check_id, bundle, make_ctx(repo, bundle)) == []

    def test_changed_added_removed(self, repo, bundle):
        ctx = make_ctx(repo, bundle)
        (bundle.path / "invocation.json").write_text('{"a": 1}')
        (bundle.path / "new.json").write_text("{}")
        (bundle.path / "config.json").unlink()
        messages = {f.subject: f.message for f in run(self.check_id, bundle, ctx)}
        assert "changed" in messages["invocation.json"]
        assert "added" in messages["new.json"]
        assert "removed" in messages["config.json"]

    def test_no_report(self, repo, bundle):
        findings = run(self.check_id, bundle, make_ctx(repo, bundle, report=None))
        assert len(findings) == 1

    def test_bundle_not_in_report(self, repo, bundle):
        report = make_report(bundle)
        report.pipelines[0].path = "elsewhere"
        assert run(self.check_id, bundle, make_ctx(repo, bundle, report))

    def test_report_without_files(self, repo, bundle):
        report = make_report(bundle, files=None)
        assert run(self.check_id, bundle, make_ctx(repo, bundle, report))


class TestRequiredTiers:
    check_id = "publication/required-tiers"

    def test_pass(self, repo, bundle):
        assert run(self.check_id, bundle, make_ctx(repo, bundle)) == []

    @pytest.mark.parametrize("status", ["failed", "skipped"])
    def test_not_passed(self, repo, bundle, status):
        report = make_report(bundle, {Tier.STATIC: "passed", Tier.SIMULATION: status})
        findings = run(self.check_id, bundle, make_ctx(repo, bundle, report))
        assert [f.subject for f in findings] == ["simulation"]

    def test_nothing_to_check(self, repo, bundle):
        report = make_report(bundle)
        [entry] = report.pipelines
        entry.tiers["simulation"] = TierResult(
            Tier.SIMULATION, TierStatus.SKIPPED, not_applicable=True
        )
        assert run(self.check_id, bundle, make_ctx(repo, bundle, report)) == []

    def test_missing_tier(self, repo, bundle):
        report = make_report(bundle, {Tier.STATIC: "passed"})
        findings = run(self.check_id, bundle, make_ctx(repo, bundle, report))
        assert [f.subject for f in findings] == ["simulation"]

    def test_policy_requires_end_to_end(self, repo, bundle):
        policy = Policy(required_tiers=["static", "simulation", "end-to-end"])
        ctx = make_ctx(repo, bundle, config=ChecksConfig(policy=policy))
        findings = run(self.check_id, bundle, ctx)
        assert [f.subject for f in findings] == ["end-to-end"]

    def test_policy_rejects_other_tiers(self):
        with pytest.raises(ValueError):
            Policy(required_tiers=["publication"])


class TestLatestBase:
    check_id = "publication/latest-base"

    def test_no_entry_is_new_record(self, repo, bundle):
        ctx = make_ctx(repo, bundle, zenodo=FakeZenodo(error=RuntimeError("no")))
        assert run(self.check_id, bundle, ctx) == []

    def test_latest(self, repo, bundle):
        write_ids(repo, "5")
        ctx = make_ctx(repo, bundle, zenodo=FakeZenodo(latest="5"))
        assert run(self.check_id, bundle, ctx) == []

    def test_newer_version_exists(self, repo, bundle):
        write_ids(repo, "5")
        ctx = make_ctx(repo, bundle, zenodo=FakeZenodo(latest="6"))
        (finding,) = run(self.check_id, bundle, ctx)
        assert "latest version is 6" in finding.message

    @pytest.mark.parametrize(
        "error", [ZenodoAPIError("down"), httpx.ConnectError("offline")]
    )
    def test_unreachable_blocks(self, repo, bundle, error):
        write_ids(repo, "5")
        ctx = make_ctx(repo, bundle, zenodo=FakeZenodo(error=error))
        (finding,) = run(self.check_id, bundle, ctx)
        assert "Can't get the latest version" in finding.message

    @pytest.mark.parametrize("error", [None, ZenodoAPIError("down")])
    def test_own_client_is_closed(self, repo, bundle, monkeypatch, error):
        write_ids(repo, "5")
        client = FakeZenodo(latest="5", error=error)
        monkeypatch.setattr(pub_checks, "ZenodoClient", lambda: client)
        run(self.check_id, bundle, make_ctx(repo, bundle))
        assert client.closed

    def test_given_client_is_left_open(self, repo, bundle):
        write_ids(repo, "5")
        client = FakeZenodo(latest="5")
        run(self.check_id, bundle, make_ctx(repo, bundle, zenodo=client))
        assert not client.closed

    def test_custom_path(self, repo, bundle, tmp_path):
        path = tmp_path / "ids.json"
        path.write_text(ids_json("5"))
        ctx = make_ctx(
            repo, bundle, zenodo=FakeZenodo(latest="6"), zenodo_ids_path=path
        )
        assert run(self.check_id, bundle, ctx)

    def test_invalid_ids_file(self, repo, bundle):
        (repo / "zenodo_ids.json").write_text(json.dumps({"schema_version": "9.0"}))
        assert run(self.check_id, bundle, make_ctx(repo, bundle))


class TestCleanTree:
    check_id = "publication/clean-tree"

    def test_clean(self, repo, bundle):
        assert run(self.check_id, bundle, make_ctx(repo, bundle)) == []

    def test_modified_file(self, repo, bundle):
        (bundle.path / "invocation.json").write_text('{"a": 1}')
        (finding,) = run(self.check_id, bundle, make_ctx(repo, bundle))
        assert "uncommitted" in finding.message

    def test_untracked_file(self, repo, bundle):
        (bundle.path / "new.json").write_text("{}")
        assert run(self.check_id, bundle, make_ctx(repo, bundle))

    def test_changes_elsewhere_ignored(self, repo, bundle):
        (repo / "README.md").write_text("x")
        assert run(self.check_id, bundle, make_ctx(repo, bundle)) == []

    def test_other_branch(self, repo, bundle):
        git(repo, "switch", "-c", "feature")
        (finding,) = run(self.check_id, bundle, make_ctx(repo, bundle))
        assert "feature" in finding.message

    def test_default_branch_option(self, repo, bundle):
        git(repo, "switch", "-c", "release")
        ctx = make_ctx(repo, bundle, default_branch="release")
        assert run(self.check_id, bundle, ctx) == []

    def test_disabled(self, repo, bundle):
        git(repo, "switch", "-c", "feature")
        (bundle.path / "invocation.json").write_text("{}x")
        ctx = make_ctx(repo, bundle, require_clean_tree=False)
        assert run(self.check_id, bundle, ctx) == []

    def test_not_a_repo(self, tmp_path):
        path = tmp_path / "plain" / TOOL_PATH
        path.mkdir(parents=True)
        bundle = Bundle.from_dir(path)
        ctx = make_ctx(tmp_path / "plain", bundle)
        assert run(self.check_id, bundle, ctx)


class FakeUpload:
    """Stands in for upload_pipeline; records each call's arguments."""

    calls = []
    succeeds = True
    record_id = "77"

    @classmethod
    def upload(cls, pipeline_dir, password_file, zenodo_id=None, community=False):
        cls.calls.append(
            {
                "pipeline_dir": pipeline_dir,
                "password_file": password_file,
                "zenodo_id": zenodo_id,
                "community": community,
            }
        )
        return UploadResult(cls.succeeds, cls.record_id if cls.succeeds else None)


@pytest.fixture
def publish(repo, tmp_path, monkeypatch):
    """Return a function that runs ``publish`` with the upload mocked.

    Static and simulation are faked with the statuses in ``publish.statuses``.
    """
    FakeUpload.calls = []
    FakeUpload.succeeds = True
    statuses = {Tier.STATIC: TierStatus.PASSED, Tier.SIMULATION: TierStatus.PASSED}
    real_run_tier = checking.run_tier

    def fake_run_tier(tier, bundle, ctx):
        if tier == Tier.PUBLICATION:
            return real_run_tier(tier, bundle, ctx)
        result = TierResult(tier=tier, status=statuses[tier])
        ctx.prior_results[tier] = result
        return result

    monkeypatch.setattr(checking, "run_tier", fake_run_tier)
    monkeypatch.setattr(publishing, "upload_pipeline", FakeUpload.upload)
    token = tmp_path / "token"
    token.write_text("secret")
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    write_index(mirror, [])

    def invoke(*args, input=None):
        return CliRunner().invoke(
            cli.main,
            [
                "publish",
                str(repo / TOOL_PATH),
                "--repo-root",
                str(repo),
                "--zenodo-token-file",
                str(token),
                "--mirror",
                str(mirror),
                *args,
            ],
            input=input,
        )

    invoke.statuses = statuses
    invoke.mirror = mirror
    return invoke


def write_index(mirror, concepts):
    (mirror / "index.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "generated_at": "2026-01-01",
                "concepts": concepts,
            }
        )
    )


def index_entry(concept_id="8", record_id="9", version="1.0.0", removed=()):
    return {
        "concept_id": concept_id,
        "latest_record_id": record_id,
        "pipeline_type": "processing",
        "pipeline_name": "tool",
        "pipeline_version": version,
        "config_schema_version": "1",
        "in_nipoppy_community": False,
        "path": f"records/{concept_id}/{record_id}/files",
        "files": [],
        "record_ids": [record_id],
        "removed_record_ids": list(removed),
    }


class TestPublish:
    def test_uploads_after_confirmation(self, publish):
        result = publish("--zenodo-id", "7", "--community", input="y\n")
        assert result.exit_code == 0, result.output
        (call,) = FakeUpload.calls
        assert call["zenodo_id"] == "7"
        assert call["community"] is True
        assert str(call["pipeline_dir"]).endswith(TOOL_PATH)
        assert call["password_file"].name == "token"

    def test_new_record(self, publish):
        result = publish("--yes")
        assert result.exit_code == 0, result.output
        (call,) = FakeUpload.calls
        assert call["zenodo_id"] is None

    def test_failed_upload(self, publish):
        FakeUpload.succeeds = False
        result = publish("--yes")
        assert result.exit_code == 2
        assert "Upload failed" in result.output

    def test_declined(self, publish):
        result = publish(input="n\n")
        assert result.exit_code != 0
        assert FakeUpload.calls == []

    def test_refuses_failed_validation(self, publish):
        publish.statuses[Tier.SIMULATION] = TierStatus.FAILED
        result = publish("--yes")
        assert result.exit_code == cli.EXIT_BLOCKING
        assert "publication/required-tiers" in result.output
        assert FakeUpload.calls == []

    def test_refuses_dirty_tree(self, publish, repo):
        (repo / TOOL_PATH / "invocation.json").write_text('{"a": 1}')
        result = publish("--yes")
        assert result.exit_code == cli.EXIT_BLOCKING
        assert "publication/clean-tree" in result.output
        assert FakeUpload.calls == []

    def test_no_clean_tree_check(self, publish, repo):
        (repo / TOOL_PATH / "invocation.json").write_text('{"a": 1}')
        result = publish("--yes", "--no-clean-tree-check")
        assert result.exit_code == 0, result.output

    def test_refuses_when_zenodo_unreachable(self, publish, repo, monkeypatch):
        write_ids(repo)
        git(repo, "add", ".")
        git(repo, "commit", "-m", "ids")
        monkeypatch.setattr(
            pub_checks, "ZenodoClient", lambda: FakeZenodo(error=ZenodoAPIError("down"))
        )
        result = publish("--yes")
        assert result.exit_code == cli.EXIT_BLOCKING
        assert "publication/latest-base" in result.output
        assert FakeUpload.calls == []

    def test_end_to_end_required(self, publish, repo, tmp_path):
        (repo / ".nipoppy-pipeline-tools").mkdir()
        (repo / ".nipoppy-pipeline-tools" / "policy.yml").write_text(
            "required_tiers: [static, simulation, end-to-end]\n"
        )
        git(repo, "add", ".")
        git(repo, "commit", "-m", "policy")
        assert publish("--yes").exit_code == cli.EXIT_BLOCKING

        bundle = Bundle.from_dir(repo / TOOL_PATH)
        e2e = make_report(bundle, {Tier.END_TO_END: "passed"})
        path = tmp_path / "e2e.json"
        e2e.write_json(path)
        result = publish("--yes", "--end-to-end-report", str(path))
        assert result.exit_code == 0, result.output

    def test_end_to_end_report_other_files(self, publish, repo, tmp_path):
        bundle = Bundle.from_dir(repo / TOOL_PATH)
        e2e = make_report(bundle, {Tier.END_TO_END: "passed"}, files={"a": "b"})
        path = tmp_path / "e2e.json"
        e2e.write_json(path)
        result = publish("--yes", "--end-to-end-report", str(path))
        assert result.exit_code == cli.EXIT_USAGE
        assert FakeUpload.calls == []

    def test_uses_concept_from_zenodo_ids(self, publish, repo, monkeypatch):
        write_ids(repo)
        git(repo, "add", ".")
        git(repo, "commit", "-m", "ids")
        monkeypatch.setattr(pub_checks, "ZenodoClient", lambda: FakeZenodo())
        result = publish("--yes")
        assert result.exit_code == 0, result.output
        assert "new version of Zenodo record 1" in result.output
        (call,) = FakeUpload.calls
        assert call["zenodo_id"] == "1"

    @pytest.mark.parametrize("zenodo_id", ["1", "5", "zenodo.5"])
    def test_zenodo_id_matches_zenodo_ids(self, publish, repo, monkeypatch, zenodo_id):
        write_ids(repo)
        git(repo, "add", ".")
        git(repo, "commit", "-m", "ids")
        monkeypatch.setattr(pub_checks, "ZenodoClient", lambda: FakeZenodo())
        result = publish("--yes", "--zenodo-id", zenodo_id)
        assert result.exit_code == 0, result.output
        (call,) = FakeUpload.calls
        assert call["zenodo_id"] == zenodo_id

    def test_update_zenodo_ids(self, publish, repo, monkeypatch):
        write_ids(repo)
        git(repo, "add", ".")
        git(repo, "commit", "-m", "ids")
        monkeypatch.setattr(pub_checks, "ZenodoClient", lambda: FakeZenodo())
        result = publish("--yes", "--update-zenodo-ids")
        assert result.exit_code == 0, result.output
        ids = json.loads((repo / "zenodo_ids.json").read_text())
        assert ids["concepts"]["1"]["record_id"] == FakeUpload.record_id

    def test_zenodo_ids_unchanged_without_option(self, publish, repo, monkeypatch):
        write_ids(repo)
        git(repo, "add", ".")
        git(repo, "commit", "-m", "ids")
        monkeypatch.setattr(pub_checks, "ZenodoClient", lambda: FakeZenodo())
        assert publish("--yes").exit_code == 0
        assert (repo / "zenodo_ids.json").read_text() == ids_json("5")

    def test_update_zenodo_ids_without_record_id(self, publish, repo, monkeypatch):
        write_ids(repo)
        git(repo, "add", ".")
        git(repo, "commit", "-m", "ids")
        monkeypatch.setattr(pub_checks, "ZenodoClient", lambda: FakeZenodo())
        monkeypatch.setattr(FakeUpload, "record_id", None)
        result = publish("--yes", "--update-zenodo-ids")
        assert result.exit_code == 0, result.output
        assert "no new record id" in result.output
        assert (repo / "zenodo_ids.json").read_text() == ids_json("5")

    def test_refuses_zenodo_id_not_in_zenodo_ids(self, publish, repo):
        write_ids(repo)
        result = publish("--yes", "--zenodo-id", "99")
        assert result.exit_code == cli.EXIT_USAGE
        assert "concept 1 (record 5)" in result.output
        assert FakeUpload.calls == []

    def test_refuses_new_record_of_published_version(self, publish):
        write_index(publish.mirror, [index_entry()])
        result = publish("--yes")
        assert result.exit_code == cli.EXIT_USAGE
        assert "concept 8 (record 9)" in result.output
        assert FakeUpload.calls == []

    def test_new_record_flag(self, publish):
        write_index(publish.mirror, [index_entry()])
        result = publish("--yes", "--new-record")
        assert result.exit_code == 0, result.output
        (call,) = FakeUpload.calls
        assert call["zenodo_id"] is None

    def test_zenodo_id_skips_mirror(self, publish):
        write_index(publish.mirror, [index_entry()])
        assert publish("--yes", "--zenodo-id", "8").exit_code == 0

    @pytest.mark.parametrize(
        "entry", [index_entry(version="2.0.0"), index_entry(removed=["9"])]
    )
    def test_other_or_removed_records_ignored(self, publish, entry):
        write_index(publish.mirror, [entry])
        assert publish("--yes").exit_code == 0

    def test_unreadable_mirror(self, publish):
        (publish.mirror / "index.json").unlink()
        result = publish("--yes")
        assert result.exit_code == cli.EXIT_USAGE
        assert "--new-record" in result.output
        assert FakeUpload.calls == []

    def test_report_written(self, publish, tmp_path):
        path = tmp_path / "report.json"
        assert publish("--yes", "--report", str(path)).exit_code == 0
        report = Report.read_json(path)
        assert set(report.pipelines[0].tiers) == {"static", "simulation", "publication"}


class TestCheckOption:
    def test_validated_report_option(self, repo, bundle, tmp_path):
        path = tmp_path / "report.json"
        make_report(bundle).write_json(path)
        result = CliRunner().invoke(
            cli.main,
            [
                "check",
                str(repo / TOOL_PATH),
                "--repo-root",
                str(repo),
                "--tiers",
                "publication",
                "--validated-report",
                str(path),
            ],
        )
        assert result.exit_code == 0, result.output


SECOND_PATH = "pipelines/processing/other-2.0.0"


@pytest.fixture
def publish_changed(publish, repo, tmp_path, monkeypatch):
    """Return a function that runs ``publish --changed-since`` with mocks.

    The repo gets a second pipeline without a Zenodo entry, then a commit that
    changes both pipelines.
    """
    second = repo / SECOND_PATH
    second.mkdir(parents=True)
    (second / "config.json").write_text(
        json.dumps({"NAME": "other", "VERSION": "2.0.0", "PIPELINE_TYPE": "processing"})
    )
    write_ids(repo)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "second pipeline")
    (repo / TOOL_PATH / "invocation.json").write_text('{"a": 1}')
    (second / "invocation.json").write_text("{}")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "change both")
    monkeypatch.setattr(pub_checks, "ZenodoClient", lambda: FakeZenodo())
    token = tmp_path / "token"

    def invoke(*args, input=None):
        return CliRunner().invoke(
            cli.main,
            [
                "publish",
                "--repo-root",
                str(repo),
                "--zenodo-token-file",
                str(token),
                *([] if input else ["--yes"]),
                *args,
            ],
            input=input,
        )

    invoke.statuses = publish.statuses
    return invoke


def write_both_ids(repo):
    concepts = {
        "1": {"path": TOOL_PATH, "record_id": "5"},
        "2": {"path": SECOND_PATH, "record_id": "6"},
    }
    (repo / "zenodo_ids.json").write_text(
        json.dumps({"schema_version": "1.0", "concepts": concepts})
    )


class TestPublishChanged:
    def test_publishes_changed_pipelines_with_a_record(self, publish_changed, tmp_path):
        summary = tmp_path / "summary.md"
        result = publish_changed("--changed-since", "HEAD~1", "--summary", str(summary))
        assert result.exit_code == 0, result.output
        (call,) = FakeUpload.calls
        assert call["zenodo_id"] == "1"
        assert call["pipeline_dir"].name == "tool-1.0.0"
        text = summary.read_text()
        assert f"`{TOOL_PATH}`: uploaded" in text
        assert f"`{SECOND_PATH}`: no entry in zenodo_ids.json" in text

    def test_update_zenodo_ids(self, publish_changed, repo):
        result = publish_changed("--changed-since", "HEAD~1", "--update-zenodo-ids")
        assert result.exit_code == 0, result.output
        ids = json.loads((repo / "zenodo_ids.json").read_text())
        assert ids["concepts"]["1"]["record_id"] == FakeUpload.record_id

    def test_nothing_changed(self, publish_changed):
        result = publish_changed("--changed-since", "HEAD")
        assert result.exit_code == 0, result.output
        assert "nothing to publish" in result.output
        assert FakeUpload.calls == []

    def test_failed_checks(self, publish_changed):
        publish_changed.statuses[Tier.SIMULATION] = TierStatus.FAILED
        result = publish_changed("--changed-since", "HEAD~1")
        assert result.exit_code == cli.EXIT_BLOCKING
        assert "checks failed; not uploaded" in result.output
        assert FakeUpload.calls == []

    def test_failed_upload(self, publish_changed):
        FakeUpload.succeeds = False
        result = publish_changed("--changed-since", "HEAD~1")
        assert result.exit_code == cli.EXIT_USAGE
        assert "upload failed" in result.output

    def test_error_doesnt_stop_the_others(
        self, publish_changed, repo, tmp_path, monkeypatch
    ):
        write_both_ids(repo)
        real_check = publishing.Publisher._check

        def check(self, bundle, e2e_report):
            if bundle.path.name == "tool-1.0.0":
                raise cli.SetupError("Internal error: boom")
            return real_check(self, bundle, e2e_report)

        monkeypatch.setattr(publishing.Publisher, "_check", check)
        summary = tmp_path / "summary.md"
        result = publish_changed("--changed-since", "HEAD~1", "--summary", str(summary))
        assert result.exit_code == cli.EXIT_USAGE, result.output
        assert "boom" in result.output
        (call,) = FakeUpload.calls
        assert call["zenodo_id"] == "2"
        text = summary.read_text()
        assert f"`{TOOL_PATH}`: failed before upload" in text
        assert f"`{SECOND_PATH}`: uploaded" in text

    def test_declined_skips_only_that_pipeline(self, publish_changed, repo):
        write_both_ids(repo)
        # other-2.0.0 comes first.
        result = publish_changed("--changed-since", "HEAD~1", input="n\ny\n")
        assert result.exit_code == 0, result.output
        (call,) = FakeUpload.calls
        assert call["zenodo_id"] == "1"
        assert f"`{SECOND_PATH}`: declined; not uploaded" in result.output

    @pytest.mark.parametrize(
        "args",
        [
            [],
            [TOOL_PATH, "--changed-since", "HEAD~1"],
            ["--changed-since", "HEAD~1", "--zenodo-id", "1"],
            ["--changed-since", "HEAD~1", "--new-record"],
            [TOOL_PATH, "--summary", "summary.md"],
        ],
    )
    def test_invalid_combinations(self, publish_changed, repo, args):
        args = [str(repo / a) if a == TOOL_PATH else a for a in args]
        result = publish_changed(*args)
        assert result.exit_code == cli.EXIT_USAGE, result.output
        assert FakeUpload.calls == []


COMMUNITY = "3f8c1e2a-1b2c-4d5e-8f90-a1b2c3d4e5f6"


@pytest.fixture
def inclusions(repo, monkeypatch):
    """Set ``communities`` in setup.yml and record the inclusion requests."""
    config_dir = repo / ".nipoppy-pipeline-tools"
    config_dir.mkdir()
    (config_dir / "setup.yml").write_text(f"communities: ['{COMMUNITY}']\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "setup")
    requests = []

    def request(record_id, community_ids, token_file):
        requests.append((record_id, community_ids))

    monkeypatch.setattr(cli, "request_inclusion", request)
    monkeypatch.setattr(publishing, "request_inclusion", request)
    return requests


class TestCommunities:
    def test_new_record_is_requested(self, publish, inclusions):
        result = publish("--yes")
        assert result.exit_code == 0, result.output
        assert inclusions == [("77", [COMMUNITY])]
        assert "Requested inclusion of Zenodo record 77 in 1 community" in result.output

    def test_pipeline_communities_are_added(self, publish, inclusions, repo):
        nipoppy = "1c136bd0-655e-495f-8460-884751d4fdf4"
        (repo / ".nipoppy-pipeline-tools" / "setup.yml").write_text(
            f"communities: ['{COMMUNITY}']\n"
            f"pipelines:\n  tool:\n    communities: ['{nipoppy}', '{COMMUNITY}']\n"
            "  other:\n    communities: ['00000000-0000-4000-8000-000000000000']\n"
        )
        git(repo, "commit", "-am", "communities")
        assert publish("--yes").exit_code == 0
        assert inclusions == [("77", [COMMUNITY, nipoppy])]

    @pytest.mark.parametrize("zenodo_id", [None, "8"])
    def test_nipoppy_community_setting(self, publish, inclusions, repo, zenodo_id):
        (repo / ".nipoppy-pipeline-tools" / "setup.yml").write_text(
            "pipelines:\n  tool:\n    nipoppy_community: true\n"
        )
        git(repo, "commit", "-am", "nipoppy community")
        args = ["--zenodo-id", zenodo_id] if zenodo_id else []
        assert publish("--yes", *args).exit_code == 0
        # Nipoppy asks, for new records and new versions alike.
        assert FakeUpload.calls[-1]["community"] is True
        assert inclusions == []

    def test_nipoppy_community_is_off_by_default(self, publish, inclusions):
        assert publish("--yes").exit_code == 0
        assert FakeUpload.calls[-1]["community"] is False

    def test_new_version_isnt_requested(self, publish, inclusions):
        assert publish("--yes", "--zenodo-id", "8").exit_code == 0
        assert inclusions == []

    def test_request_fails(self, publish, inclusions, monkeypatch):
        def fail(*args):
            raise ZenodoAPIError("not allowed")

        monkeypatch.setattr(publishing, "request_inclusion", fail)
        result = publish("--yes")
        assert result.exit_code == cli.EXIT_USAGE
        assert "inclusion request failed: not allowed" in result.output

    def test_record_id_unknown(self, publish, inclusions, monkeypatch):
        monkeypatch.setattr(FakeUpload, "record_id", None)
        result = publish("--yes")
        assert result.exit_code == cli.EXIT_USAGE
        assert "request-inclusion" in result.output
        assert inclusions == []

    @pytest.mark.parametrize("community", ["my-lab", COMMUNITY.upper()])
    def test_setup_rejects_names(self, community):
        with pytest.raises(ValueError, match="isn't a Zenodo community id"):
            Setup(communities=[community])


class TestRequestInclusionCommand:
    @pytest.fixture
    def run(self, repo, tmp_path, monkeypatch):
        token = tmp_path / "token"
        token.write_text("secret")
        requests = []

        def request(record_id, community_ids, token_file):
            for community_id in community_ids:
                zenodo.check_community_id(community_id)
            requests.append((record_id, community_ids))

        monkeypatch.setattr(cli, "request_inclusion", request)

        def invoke(*args):
            return CliRunner().invoke(
                cli.main,
                [
                    "request-inclusion",
                    *args,
                    "--zenodo-token-file",
                    str(token),
                    "--repo-root",
                    str(repo),
                ],
            )

        invoke.requests = requests
        return invoke

    def test_communities_from_setup(self, run, inclusions):
        # inclusions writes setup.yml and replaces run's request recorder.
        result = run("12")
        assert result.exit_code == 0, result.output
        assert inclusions == [("12", [COMMUNITY])]

    def test_pipeline(self, run, inclusions, repo):
        write_ids(repo, record_id="5")
        result = run(str(repo / TOOL_PATH))
        assert result.exit_code == 0, result.output
        assert inclusions == [("5", [COMMUNITY])]

    def test_pipeline_with_nipoppy_community(self, run, inclusions, repo):
        (repo / ".nipoppy-pipeline-tools" / "setup.yml").write_text(
            f"communities: ['{COMMUNITY}']\n"
            "pipelines:\n  tool:\n    nipoppy_community: true\n"
        )
        write_ids(repo, record_id="5")
        result = run(str(repo / TOOL_PATH))
        assert result.exit_code == 0, result.output
        assert inclusions == [("5", [COMMUNITY, zenodo.NIPOPPY_COMMUNITY_ID])]

    def test_pipeline_without_record(self, run, inclusions, repo):
        result = run(str(repo / TOOL_PATH))
        assert result.exit_code == cli.EXIT_USAGE
        assert "no entry in zenodo_ids.json" in result.output

    def test_community_option(self, run):
        other = "00000000-0000-4000-8000-000000000000"
        assert run("12", "--community", other).exit_code == 0
        assert run.requests == [("12", [other])]

    @pytest.mark.parametrize(
        "args",
        [
            ["12"],
            ["zenodo.12", "--community", COMMUNITY],
            ["12", "--community", "lab"],
        ],
    )
    def test_invalid(self, run, args):
        result = run(*args)
        assert result.exit_code == cli.EXIT_USAGE, result.output
        assert run.requests == []

    def test_request_fails(self, run, monkeypatch):
        def fail(*args):
            raise ZenodoAPIError("not allowed")

        monkeypatch.setattr(cli, "request_inclusion", fail)
        result = run("12", "--community", COMMUNITY)
        assert result.exit_code == cli.EXIT_USAGE
        assert "not allowed" in result.output
