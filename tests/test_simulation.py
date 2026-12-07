"""Tests for the simulation tier."""

import json
import shutil
from pathlib import Path

import httpx
import pytest

from nipoppy_pipeline_tools.bundle import Bundle
from nipoppy_pipeline_tools.catalog import CHECK_CATALOG
from nipoppy_pipeline_tools.config import ChecksConfig, Setup
from nipoppy_pipeline_tools.findings import Severity, Tier, TierStatus
from nipoppy_pipeline_tools.tiers.base import CheckContext
from nipoppy_pipeline_tools.tiers.runner import run_tier
from nipoppy_pipeline_tools.tiers.simulation import checks as sim
from nipoppy_pipeline_tools.tiers.simulation import registry
from nipoppy_pipeline_tools.tiers.simulation.diff import (
    diff_commands,
    normalize_command,
)

DATA = Path(__file__).parent / "data" / "simulation"


DIGEST = "sha256:" + "a" * 64


LICENSE = "/opt/pipeline-tools/licenses/license.txt"


SIMULATION_IDS = {i for i, (t, _, _) in CHECK_CATALOG.items() if t == Tier.SIMULATION}


def make_bundle(
    repo: Path,
    source: str = "tool-1.0.0",
    version: str | None = None,
    config=None,
    invocation=None,
    files: dict | None = None,
) -> Bundle:
    """Copy a test bundle into ``repo`` and edit its JSON files."""
    config_data = json.loads((DATA / source / "config.json").read_text())
    name = config_data["NAME"]
    version = version or config_data["VERSION"]
    path = repo / "pipelines" / config_data["PIPELINE_TYPE"] / f"{name}-{version}"
    shutil.copytree(DATA / source, path)
    config_data["VERSION"] = version
    if config:
        config(config_data)
    (path / "config.json").write_text(json.dumps(config_data))
    if invocation:
        data = json.loads((path / "invocation.json").read_text())
        invocation(data)
        (path / "invocation.json").write_text(json.dumps(data))
    for file_name, content in (files or {}).items():
        (path / file_name).write_text(json.dumps(content))
    return Bundle.from_dir(path)


def make_ctx(tmp_path, bundles, variables=True, **kwargs) -> CheckContext:
    pipelines = {}
    if variables:
        pipelines["tool"] = {"variables": {"LICENSE_FILE": LICENSE}}
    return CheckContext(
        repo_root=tmp_path / "repo",
        config=ChecksConfig(setup=Setup.model_validate({"pipelines": pipelines})),
        bundles=bundles,
        work_dir=tmp_path / "work",
        **kwargs,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path / "repo"


@pytest.fixture
def digests(monkeypatch) -> list:
    """Answer registry lookups with DIGEST and record the images asked for."""
    asked = []

    def resolve(image):
        asked.append(image)
        return DIGEST

    monkeypatch.setattr(registry, "resolve_digest", resolve)
    return asked


def by_id(result, check_id):
    return [f for f in result.findings if f.check_id == check_id]


class TestImageDigest:
    def test_image_tag_not_found(self, repo, tmp_path, monkeypatch):
        def not_found(image):
            raise registry.ImageNotFoundError("no such tag")

        monkeypatch.setattr(registry, "resolve_digest", not_found)
        bundle = make_bundle(repo)
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        [finding] = by_id(result, "simulation/image-digest")
        assert finding.subject == "docker://example/tool:1.0.0"
        assert result.status == TierStatus.FAILED
        assert "image_digest" not in result.extras

    def test_registry_unreachable_skips_check(self, repo, tmp_path, monkeypatch):
        def offline(image):
            raise registry.RegistryUnavailableError("offline")

        monkeypatch.setattr(registry, "resolve_digest", offline)
        bundle = make_bundle(repo)
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        assert result.status == TierStatus.PASSED, result.findings
        assert "offline" in result.skipped_checks["simulation/image-digest"]

    def test_no_container_nothing_to_resolve(self, repo, tmp_path, digests):
        bundle = make_bundle(repo, config=lambda c: c.pop("CONTAINER_INFO"))
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        assert result.status == TierStatus.PASSED, result.findings
        assert digests == [] and "image_digest" not in result.extras


class TestCommandDiff:
    def test_command_diff_against_reference(self, repo, tmp_path, digests):
        reference = make_bundle(
            repo,
            version="0.9.0",
            invocation=lambda i: (i.pop("license"), i.update(nprocs=2)),
        )
        bundle = make_bundle(repo)
        ctx = make_ctx(tmp_path, [reference, bundle], reference=reference)
        result = run_tier(Tier.SIMULATION, bundle, ctx)
        assert result.status == TierStatus.PASSED
        [finding] = by_id(result, "simulation/command-diff")
        assert finding.severity == Severity.INFO and not finding.blocking
        assert result.extras["reference_path"] == "pipelines/processing/tool-0.9.0"
        diff = result.extras["command_diff"]["default"].split("\n")
        assert diff[:2] == ["--- a/pipeline", "+++ b/pipeline"]
        assert "-2" in diff and "+4" in diff
        assert "+--license" in diff and f"+{LICENSE}" in diff
        # Paths that differ only by study and version aren't reported.
        changed = [line for line in diff[2:] if line[:1] in "+-"]
        assert not any("<study>" in line for line in changed)
        assert "1 of 1 step" in finding.message
        # The reference's commands don't replace the bundle's.
        assert "--nprocs 4" in result.extras["rendered_commands"]["default"]

    def test_command_diff_same_commands(self, repo, tmp_path, digests):
        reference = make_bundle(repo, version="0.9.0")
        bundle = make_bundle(repo)
        ctx = make_ctx(tmp_path, [reference, bundle], reference=reference)
        result = run_tier(Tier.SIMULATION, bundle, ctx)
        assert result.extras["command_diff"] == {"default": "no changes"}
        [finding] = by_id(result, "simulation/command-diff")
        assert "same" in finding.message


class TestDependencies:
    def test_extraction_with_dependency_in_repo(self, repo, tmp_path, digests):
        dependency = make_bundle(repo)
        bundle = make_bundle(repo, "extract-0.1.0")
        result = run_tier(
            Tier.SIMULATION, bundle, make_ctx(tmp_path, [dependency, bundle])
        )
        assert result.status == TierStatus.PASSED, result.findings
        command = result.extras["rendered_commands"]["default"]
        assert "derivatives/tool/1.0.0/output" in command

    def test_extraction_with_dependency_in_mirror(self, repo, tmp_path, digests):
        mirror = tmp_path / "mirror"
        shutil.copytree(DATA / "tool-1.0.0", mirror / "records" / "1" / "2" / "files")
        bundle = make_bundle(repo, "extract-0.1.0")
        ctx = make_ctx(tmp_path, [bundle], mirror_root=mirror)
        result = run_tier(Tier.SIMULATION, bundle, ctx)
        assert result.status == TierStatus.PASSED, result.findings

    def test_extraction_without_dependency_skips_study_checks(
        self, repo, tmp_path, digests
    ):
        bundle = make_bundle(
            repo,
            "extract-0.1.0",
            config=lambda c: c.update(
                CONTAINER_INFO={"FILE": "x.sif", "URI": "docker://example/x:1"}
            ),
        )
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        assert result.status == TierStatus.PASSED
        assert result.checks_run == ["simulation/image-digest"]
        assert result.extras["image_digest"] == f"docker.io/example/x@{DIGEST}"
        for check_id in SIMULATION_IDS - {"simulation/image-digest"}:
            assert "tool 1.0.0" in result.skipped_checks[check_id]


class TestSimulationTier:
    def test_valid_bundle_passes(self, repo, tmp_path, digests):
        bundle = make_bundle(repo)
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        assert result.status == TierStatus.PASSED, result.findings
        assert result.findings == []
        assert set(result.checks_run) == SIMULATION_IDS
        command = result.extras["rendered_commands"]["default"]
        assert "tool " in command
        assert "--participant-label 01" in command
        assert f"--license {LICENSE}" in command
        assert command.startswith("apptainer run")
        assert "tool_1.0.0.sif" in command
        container = result.extras["container_command"]["default"]
        assert container.startswith("apptainer run") and command.startswith(container)
        assert result.extras["image_digest"] == f"docker.io/example/tool@{DIGEST}"
        assert [(i.repository, i.reference) for i in digests] == [
            ("example/tool", "1.0.0")
        ]
        assert "command_diff" not in result.extras

    def test_simulates_once_per_bundle(self, repo, tmp_path, digests, monkeypatch):
        calls = []
        original = sim.simulate_bundle

        def counting(*args, **kwargs):
            calls.append(args[0])
            return original(*args, **kwargs)

        monkeypatch.setattr(sim, "simulate_bundle", counting)
        bundle = make_bundle(repo)
        run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        assert len(calls) == 1

    def test_missing_variable(self, repo, tmp_path, digests):
        bundle = make_bundle(repo)
        result = run_tier(
            Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle], variables=False)
        )
        [finding] = by_id(result, "simulation/variables")
        assert finding.subject == "LICENSE_FILE"
        assert "setup.yml" in finding.message
        assert finding.file == "config.json"
        assert finding.blocking and result.status == TierStatus.FAILED
        # Still rendered, with the variable left in it; nothing created for the bind.
        assert by_id(result, "simulation/runs") == []
        assert "[[LICENSE_FILE]]" in result.extras["rendered_commands"]["default"]
        assert not (tmp_path / "[[LICENSE_FILE]]").exists()

    def test_undeclared_variable_left_in_invocation(self, repo, tmp_path, digests):
        bundle = make_bundle(repo, invocation=lambda i: i.update(license="[[OTHER]]"))
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        [finding] = by_id(result, "simulation/variables")
        assert finding.subject == "OTHER"
        assert "invocation of step default" in finding.message
        assert finding.file == "invocation.json"

    def test_variable_left_in_descriptor(self, repo, tmp_path, digests):
        # e.g. [[NO_SUBMM_RECON]] in the command line for a [NO_SUBMM_RECON] input.
        descriptor = json.loads((DATA / "tool-1.0.0" / "descriptor.json").read_text())
        descriptor["command-line"] += " [[NO_SUCH_INPUT]]"
        bundle = make_bundle(repo, files={"descriptor.json": descriptor})
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        [finding] = by_id(result, "simulation/variables")
        assert finding.subject == "NO_SUCH_INPUT"
        assert finding.file == "descriptor.json"

    def test_nipoppy_placeholder_left(self, repo, tmp_path, digests):
        bundle = make_bundle(
            repo, invocation=lambda i: i.update(participant="[[NIPOPPY_NO_SUCH_THING]]")
        )
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        [finding] = by_id(result, "simulation/nipoppy-placeholders")
        assert finding.subject == "[[NIPOPPY_NO_SUCH_THING]]"
        assert finding.file == "invocation.json"
        assert result.status == TierStatus.FAILED

    def test_one_finding_per_failing_step(self, repo, tmp_path, digests):
        def add_steps(config):
            step = config["STEPS"][0]
            config["STEPS"] += [
                {**step, "NAME": "broken", "INVOCATION_FILE": "broken.json"},
                {**step, "NAME": "also-broken", "INVOCATION_FILE": "broken.json"},
            ]

        # Install validation accepts it, but Nipoppy can't substitute the placeholder.
        broken = json.loads((DATA / "tool-1.0.0" / "invocation.json").read_text())
        broken["participant"] = "[[NIPOPPY_BAD-NAME]]"
        bundle = make_bundle(repo, config=add_steps, files={"broken.json": broken})
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        findings = by_id(result, "simulation/runs")
        assert {f.subject for f in findings} == {"broken", "also-broken"}
        assert result.status == TierStatus.FAILED
        assert set(result.extras["rendered_commands"]) == {"default"}

    def test_bundle_that_does_not_install(self, repo, tmp_path, digests):
        def break_config(config):
            config["STEPS"][0]["DESCRIPTOR_FILE"] = "missing.json"

        bundle = make_bundle(repo, config=break_config)
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        [finding] = result.findings
        assert finding.check_id == "simulation/runs" and finding.blocking
        assert "install" in finding.message and "static/nipoppy/*" in finding.message
        assert result.status == TierStatus.FAILED
        assert "simulation/runs" in result.skipped_checks["simulation/variables"]
        assert "simulation/image-digest" in result.checks_run

    def test_step_without_descriptor_or_invocation(self, repo, tmp_path, digests):
        def drop_files(config):
            config["STEPS"][0].pop("INVOCATION_FILE")
            config["STEPS"][0].pop("DESCRIPTOR_FILE")

        bundle = make_bundle(repo, config=drop_files)
        result = run_tier(Tier.SIMULATION, bundle, make_ctx(tmp_path, [bundle]))
        assert result.status == TierStatus.SKIPPED
        assert "nothing to simulate" in result.skipped_reason
        assert result.not_applicable


def mock_registry(manifest_status=200, digest=DIGEST):
    """Return a transport acting like Docker Hub, and the requests it got."""
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "auth.docker.io":
            assert request.url.params["scope"] == "repository:nipreps/fmriprep:pull"
            return httpx.Response(200, json={"token": "t0k"})
        if request.headers.get("Authorization") != "Bearer t0k":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="https://auth.docker.io/token",'
                    'service="registry.docker.io",'
                    'scope="repository:nipreps/fmriprep:pull"'
                },
            )
        return httpx.Response(
            manifest_status, headers={"Docker-Content-Digest": digest}
        )

    return httpx.MockTransport(handler), requests


class TestRegistry:
    @pytest.mark.parametrize(
        "uri,expected",
        [
            (
                "docker://nipreps/fmriprep:24.1.1",
                ("docker.io", "nipreps/fmriprep", "24.1.1"),
            ),
            ("docker://ubuntu", ("docker.io", "library/ubuntu", "latest")),
            ("docker://ghcr.io/org/tool:v1", ("ghcr.io", "org/tool", "v1")),
            ("localhost:5000/tool:1", ("localhost:5000", "tool", "1")),
            ("docker://org/tool@sha256:abc", ("docker.io", "org/tool", "sha256:abc")),
        ],
    )
    def test_parse_image(self, uri, expected):
        image = registry.parse_image(uri)
        assert (image.registry, image.repository, image.reference) == expected

    def test_parse_image_other_scheme(self):
        assert registry.parse_image("library://org/tool:1") is None

    def test_resolve_digest_with_token(self):
        transport, requests = mock_registry()
        image = registry.parse_image("docker://nipreps/fmriprep:24.1.1")
        assert registry.resolve_digest(image, transport=transport) == DIGEST
        manifest = requests[-1]
        assert manifest.method == "HEAD"
        assert str(manifest.url) == (
            "https://registry-1.docker.io/v2/nipreps/fmriprep/manifests/24.1.1"
        )
        assert "application/vnd.oci.image.index.v1+json" in manifest.headers["Accept"]

    def test_resolve_digest_missing_tag(self):
        transport, _ = mock_registry(manifest_status=404)
        image = registry.parse_image("docker://nipreps/fmriprep:0.0.0")
        with pytest.raises(registry.ImageNotFoundError):
            registry.resolve_digest(image, transport=transport)

    def test_resolve_digest_server_error_is_unavailable(self):
        transport, _ = mock_registry(manifest_status=503)
        image = registry.parse_image("docker://nipreps/fmriprep:24.1.1")
        with pytest.raises(registry.RegistryUnavailableError):
            registry.resolve_digest(image, transport=transport)

    def test_resolve_digest_no_network(self):
        def handler(request):
            raise httpx.ConnectError("no network", request=request)

        image = registry.parse_image("docker://nipreps/fmriprep:24.1.1")
        with pytest.raises(registry.RegistryUnavailableError):
            registry.resolve_digest(image, transport=httpx.MockTransport(handler))

    def test_resolve_digest_without_header_hashes_manifest(self):
        def handler(request):
            return httpx.Response(200, content=b"{}")

        image = registry.parse_image("docker://ghcr.io/org/tool:1")
        digest = registry.resolve_digest(image, transport=httpx.MockTransport(handler))
        assert digest == (
            "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
        )

    def test_invalid_reference_is_not_found_without_network(self):
        def handler(request):
            raise AssertionError("no request expected")

        image = registry.parse_image("docker://<OWNER>/tool:1.0")
        with pytest.raises(registry.ImageNotFoundError):
            registry.resolve_digest(image, transport=httpx.MockTransport(handler))


class TestDiff:
    def test_diff_commands(self):
        diff = diff_commands("tool --a 2 --new", "tool --a 1 --old x", "pipeline")
        assert diff == [
            "--- a/pipeline",
            "+++ b/pipeline",
            "@@ -1,5 +1,4 @@",
            " tool",
            " --a",
            "-1",
            "---old",
            "-x",
            "+2",
            "+--new",
        ]
        assert diff_commands("tool --b 1", "tool --b 1", "pipeline") == []

    def test_diff_commands_shows_every_token(self):
        # Repeated flags are kept, not merged.
        assert diff_commands("tool --verbose --verbose", "tool -vv", "p", 0) == [
            "--- a/p",
            "+++ b/p",
            "@@ -2 +2,2 @@",
            "--vv",
            "+--verbose",
            "+--verbose",
        ]
        # Reordering is a change.
        assert diff_commands("tool --b 1 --b 2", "tool --b 2 --b 1", "p", 0)[2:] == [
            "@@ -2,0 +3,2 @@",
            "+1",
            "+--b",
            "@@ -4,2 +5,0 @@",
            "---b",
            "-1",
        ]
        # A token with a space stays one quoted token.
        assert diff_commands("tool 'a b'", "tool a b", "p", 0)[3:] == [
            "-a",
            "-b",
            "+'a b'",
        ]

    def test_normalize_command(self):
        command = "tool /s/derivatives/tool/1.0/out --version 1.0"
        assert normalize_command(command, "/s", "1.0") == (
            "tool '<study>/derivatives/tool/<version>/out' --version 1.0"
        )
