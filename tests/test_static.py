"""Tests for the static tier checks."""

import json
from pathlib import Path

import pytest

from nipoppy_pipeline_tools.bundle import Bundle
from nipoppy_pipeline_tools.config import ChecksConfig, Exemption, Policy
from nipoppy_pipeline_tools.findings import Severity, Tier, TierStatus
from nipoppy_pipeline_tools.tiers.base import CheckContext, SkipCheck
from nipoppy_pipeline_tools.tiers.runner import apply_policy, run_tier
from nipoppy_pipeline_tools.tiers.static import checks_convention as static_convention
from nipoppy_pipeline_tools.tiers.static import checks_nipoppy as static_nipoppy
from nipoppy_pipeline_tools.tiers.static import checks_safety as static_safety

ALLOWLIST = ["docker.io/nipreps/"]


def descriptor(**fields) -> dict:
    return {
        "name": "tool",
        "tool-version": "1.0.0",
        "description": "A tool.",
        "schema-version": "0.5",
        "command-line": "tool [IN]",
        "inputs": [{"id": "in", "name": "in", "type": "String", "value-key": "[IN]"}],
        **fields,
    }


def make_bundle(
    root: Path,
    config=None,
    files=None,
    pipeline_type="processing",
    name="tool",
    version="1.0.0",
) -> Bundle:
    """Write a valid bundle, with ``config`` fields and ``files`` replaced."""
    path = root / "pipelines" / pipeline_type / f"{name}-{version}"
    path.mkdir(parents=True)
    contents = {
        "config.json": {
            "NAME": name,
            "VERSION": version,
            "PIPELINE_TYPE": pipeline_type,
            "SCHEMA_VERSION": "1.0",
            "CONTAINER_INFO": {
                "FILE": "x.sif",
                "URI": "docker://nipreps/[[PIPELINE_NAME]]:1.0.0",
            },
            "STEPS": [
                {
                    "DESCRIPTOR_FILE": "descriptor.json",
                    "INVOCATION_FILE": "invocation.json",
                    "HPC_CONFIG_FILE": "hpc.json",
                }
            ],
            **(
                {"PROC_DEPENDENCIES": [{"NAME": "dep", "VERSION": "2.0.0"}]}
                if pipeline_type == "extraction"
                else {}
            ),
            **(config or {}),
        },
        "descriptor.json": descriptor(),
        "invocation.json": {"in": "[[NIPOPPY_PARTICIPANT_ID]]"},
        "hpc.json": {},
        **(files or {}),
    }
    for file_name, content in contents.items():
        if content is None:
            continue
        text = content if isinstance(content, str) else json.dumps(content)
        (path / file_name).write_text(text)
    return Bundle.from_dir(path)


def context(root, **policy) -> CheckContext:
    policy.setdefault("registry_allowlist", ALLOWLIST)
    return CheckContext(repo_root=root, config=ChecksConfig(policy=Policy(**policy)))


def run(check, bundle, root, **policy):
    return check(bundle, context(root, **policy))


class TestStaticTier:
    def test_valid_bundle_passes_every_check(self, tmp_path):
        bundle = make_bundle(tmp_path)
        result = run_tier(Tier.STATIC, bundle, context(tmp_path))
        assert result.findings == []
        assert result.status == TierStatus.PASSED
        assert len(result.checks_run) == 17 and not result.skipped_checks


def _config_without_schema_version() -> dict:
    return {
        "NAME": "tool",
        "VERSION": "1.0.0",
        "PIPELINE_TYPE": "processing",
        "STEPS": [{"DESCRIPTOR_FILE": "descriptor.json"}],
    }


class TestNipoppyChecks:
    @pytest.mark.parametrize(
        "config,files,check_id,file",
        [
            (
                {},
                {"config.json": _config_without_schema_version()},
                "static/nipoppy/config",
                "config.json",
            ),
            ({}, {"config.json": "{bad"}, "static/nipoppy/config", "config.json"),
            (
                {},
                {"descriptor.json": {"name": "tool"}},
                "static/nipoppy/descriptor",
                "descriptor.json",
            ),
            (
                {},
                {
                    "descriptor.json": descriptor(
                        **{"command-line": "[[NIPOPPY_X]] [IN]"}
                    )
                },
                "static/nipoppy/descriptor",
                "descriptor.json",
            ),
            (
                {},
                {"invocation.json": {"in": 1}},
                "static/nipoppy/invocation",
                "invocation.json",
            ),
            (
                {},
                {"invocation.json": None},
                "static/nipoppy/invocation",
                "invocation.json",
            ),
            ({}, {"hpc.json": "{bad"}, "static/nipoppy/step-files", "hpc.json"),
        ],
    )
    def test_nipoppy_error_goes_to_its_check(
        self, tmp_path, config, files, check_id, file
    ):
        bundle = make_bundle(tmp_path, config=config, files=files)
        result = run_tier(Tier.STATIC, bundle, context(tmp_path))
        nipoppy = [
            f for f in result.findings if f.check_id.startswith("static/nipoppy/")
        ]
        assert [(f.check_id, f.file) for f in nipoppy] == [(check_id, file)]
        assert str(bundle.path.resolve()) not in nipoppy[0].message
        if check_id != "static/nipoppy/config":
            assert "static/nipoppy/config" in result.checks_run
        assert "static/nipoppy/pipeline-layout" in result.skipped_checks

    def test_subdirectory_is_a_layout_error(self, tmp_path):
        bundle = make_bundle(tmp_path)
        (bundle.path / "sub").mkdir()
        findings = run(static_nipoppy.check_bundle_layout, bundle, tmp_path)
        assert [f.file for f in findings] == ["sub"]
        assert run(static_nipoppy.check_descriptor, bundle, tmp_path) == []

    def test_file_outside_bundle_is_a_layout_error(self, tmp_path):
        bundle = make_bundle(
            tmp_path, config={"STEPS": [{"HPC_CONFIG_FILE": "../outside.json"}]}
        )
        (bundle.path.parent / "outside.json").write_text("{}")
        findings = run(static_nipoppy.check_bundle_layout, bundle, tmp_path)
        assert [f.file for f in findings] == ["config.json"]

    def test_later_checks_skip_after_an_error(self, tmp_path):
        bundle = make_bundle(tmp_path, files={"hpc.json": "{bad"})
        with pytest.raises(SkipCheck):
            run(static_nipoppy.check_bundle_layout, bundle, tmp_path)
        assert run(static_nipoppy.check_config, bundle, tmp_path) == []

    def test_revalidates_after_edit(self, tmp_path):
        bundle = make_bundle(tmp_path, files={"hpc.json": "{bad"})
        assert run(static_nipoppy.check_step_files, bundle, tmp_path)
        (bundle.path / "hpc.json").write_text("{}\n")
        assert run(static_nipoppy.check_step_files, bundle, tmp_path) == []


def _bids_steps(*steps) -> dict:
    return {
        "STEPS": [
            {"NAME": f"s{i}", "ANALYSIS_LEVEL": level, "UPDATE_STATUS": update}
            for i, (level, update) in enumerate(steps)
        ]
    }


class TestConventionChecks:
    @pytest.mark.parametrize(
        "check,files",
        [
            (
                static_convention.check_legacy_placeholders,
                {"descriptor.json": descriptor(**{"command-line": "tool [IN]"})},
            ),
            (static_convention.check_no_default_values, {}),
            (static_convention.check_no_custom_nipoppy, {}),
            (static_convention.check_no_bind_flag, {}),
            (static_convention.check_unreferenced_files, {"README.md": "notes"}),
        ],
    )
    def test_conventions_pass(self, tmp_path, check, files):
        assert run(check, make_bundle(tmp_path, files=files), tmp_path) == []

    def test_legacy_placeholders(self, tmp_path):
        command = "[[NIPOPPY_CONTAINER_COMMAND]] [[NIPOPPY_FPATH_CONTAINER]] tool [IN]"
        bundle = make_bundle(
            tmp_path, files={"descriptor.json": descriptor(**{"command-line": command})}
        )
        findings = run(static_convention.check_legacy_placeholders, bundle, tmp_path)
        assert [f.subject for f in findings] == [
            "[[NIPOPPY_CONTAINER_COMMAND]]",
            "[[NIPOPPY_FPATH_CONTAINER]]",
        ]

    @pytest.mark.parametrize(
        "command,script_pipelines,count",
        [
            ("tool [IN]", [], 0),
            ("[IN] tool", [], 1),
            ("python [SCRIPT_PATH] [IN]", ["tool"], 0),
            ("fspython [SCRIPT_PATH] [IN]", ["tool"], 0),
            ("tool [IN]", ["tool"], 1),
            ("python [SCRIPT_PATH] [IN]", ["other"], 0),
        ],
    )
    def test_command_start(self, tmp_path, command, script_pipelines, count):
        bundle = make_bundle(
            tmp_path, files={"descriptor.json": descriptor(**{"command-line": command})}
        )
        findings = run(
            static_convention.check_command_start,
            bundle,
            tmp_path,
            script_pipelines=script_pipelines,
        )
        assert len(findings) == count

    def test_no_default_values(self, tmp_path):
        inputs = [
            {
                "id": "in",
                "name": "in",
                "type": "String",
                "value-key": "[IN]",
                "default-value": "x",
            }
        ]
        bundle = make_bundle(
            tmp_path, files={"descriptor.json": descriptor(inputs=inputs)}
        )
        findings = run(static_convention.check_no_default_values, bundle, tmp_path)
        assert [(f.file, f.subject) for f in findings] == [("descriptor.json", "in")]

    def test_no_custom_nipoppy(self, tmp_path):
        bundle = make_bundle(
            tmp_path, files={"descriptor.json": descriptor(custom={"nipoppy": {}})}
        )
        assert run(static_convention.check_no_custom_nipoppy, bundle, tmp_path)

    def test_no_bind_flag(self, tmp_path):
        bundle = make_bundle(
            tmp_path, config={"CONTAINER_CONFIG": {"ARGS": ["--bind", "/data"]}}
        )
        assert run(static_convention.check_no_bind_flag, bundle, tmp_path)

    @pytest.mark.parametrize("arg", ["--bind=/data", "--bind"])
    def test_no_bind_flag_forms(self, tmp_path, arg):
        bundle = make_bundle(tmp_path, config={"CONTAINER_CONFIG": {"ARGS": [arg]}})
        assert run(static_convention.check_no_bind_flag, bundle, tmp_path)

    def test_no_bind_flag_ignores_longer_flags(self, tmp_path):
        bundle = make_bundle(
            tmp_path, config={"CONTAINER_CONFIG": {"ARGS": ["--binding-mode"]}}
        )
        assert run(static_convention.check_no_bind_flag, bundle, tmp_path) == []

    def test_no_bind_flag_without_config_skips(self, tmp_path):
        bundle = make_bundle(tmp_path)
        (bundle.path / "config.json").unlink()
        with pytest.raises(SkipCheck):
            static_convention.check_no_bind_flag(bundle, None)

    @pytest.mark.parametrize(
        "steps,count",
        [
            ((("participant_session", True), ("participant_session", False)), 0),
            ((("participant_session", False), ("participant_session", False)), 1),
            ((("participant_session", True), ("participant_session", True)), 1),
            ((("group", False),), 0),
        ],
    )
    def test_update_status(self, tmp_path, steps, count):
        bundle = make_bundle(
            tmp_path, config=_bids_steps(*steps), pipeline_type="bidsification"
        )
        assert (
            len(run(static_convention.check_update_status, bundle, tmp_path)) == count
        )

    def test_update_status_ignores_other_types(self, tmp_path):
        bundle = make_bundle(tmp_path)
        assert run(static_convention.check_update_status, bundle, tmp_path) == []

    @pytest.mark.parametrize(
        "script_path,count",
        [
            ("[[NIPOPPY_DPATH_PIPELINES]]/extraction/tool-1.0.0/script.py", 0),
            (
                "[[NIPOPPY_DPATH_PIPELINES]]/extraction/[[PIPELINE_NAME]]-1.0.0/script.py",
                0,
            ),
            ("[[NIPOPPY_DPATH_PIPELINES]]/processing/dep-2.0.0/script.py", 0),
            ("[[NIPOPPY_DPATH_PIPELINES]]/extraction/tool-1.0.0/missing.py", 1),
            ("[[NIPOPPY_DPATH_PIPELINES]]/extraction/tool-1.0.0/../x/script.py", 1),
            ("/abs/script.py", 1),
        ],
    )
    def test_script_exists(self, tmp_path, script_path, count):
        bundle = make_bundle(
            tmp_path,
            pipeline_type="extraction",
            files={"invocation.json": {"in": "x", "script_path": script_path}},
        )
        (bundle.path / "script.py").write_text("")
        dependency = make_bundle(tmp_path / "repo", name="dep", version="2.0.0")
        (dependency.path / "script.py").write_text("")
        ctx = context(tmp_path)
        ctx.bundles = [bundle, dependency]
        findings = static_convention.check_script_exists(bundle, ctx)
        assert len(findings) == count
        assert all(f.subject == script_path for f in findings)

    def test_script_path_needed_without_container(self, tmp_path):
        with_container = make_bundle(tmp_path / "a", pipeline_type="extraction")
        assert (
            run(static_convention.check_script_exists, with_container, tmp_path) == []
        )
        without = make_bundle(
            tmp_path / "b", pipeline_type="extraction", config={"CONTAINER_INFO": {}}
        )
        assert run(static_convention.check_script_exists, without, tmp_path)

    def test_unreferenced_files(self, tmp_path):
        bundle = make_bundle(
            tmp_path,
            files={
                "invocation.json": {
                    "in": "[[NIPOPPY_DPATH_PIPELINES]]/processing/"
                    "tool-1.0.0/filter.json"
                },
                "filter.json": {},
                "zenodo.json": {},
                "extra.json": {},
            },
        )
        findings = run(static_convention.check_unreferenced_files, bundle, tmp_path)
        assert [(f.file, f.subject) for f in findings] == [("extra.json", "extra.json")]

    def test_own_paths_exist(self, tmp_path):
        own = "[[NIPOPPY_DPATH_PIPELINES]]/processing/tool-1.0.0"
        invocation = {
            "filter": f"{own}/filter.json",
            "missing": f"{own}/missing.json",
            "other": "[[NIPOPPY_DPATH_PIPELINES]]/processing/other-1.0/x.json",
        }
        bundle = make_bundle(
            tmp_path, files={"invocation.json": invocation, "filter.json": {}}
        )
        findings = run(static_convention.check_own_paths_exist, bundle, tmp_path)
        assert [(f.file, f.subject) for f in findings] == [
            ("invocation.json", "missing.json")
        ]
        # an error by default
        result = run_tier(Tier.STATIC, bundle, context(tmp_path))
        (finding,) = [
            f
            for f in result.findings
            if f.check_id == "static/convention/own-paths-exist"
        ]
        assert finding.blocking

    def test_conventions_skip_on_invalid_config(self, tmp_path):
        bundle = make_bundle(tmp_path, files={"config.json": "{bad"})
        with pytest.raises(SkipCheck):
            run(static_convention.check_no_default_values, bundle, tmp_path)


def _exempt(bundle, tmp_path, findings, subject, **policy):
    """Apply a policy that exempts ``subject`` and return blocking findings."""
    ctx = context(
        tmp_path,
        exemptions=[
            Exemption(
                check_id=findings[0].check_id,
                pipeline="pipelines/processing/tool-1.0.0",
                subject=subject,
                reason="reviewed",
            )
        ],
        **policy,
    )
    for finding in findings:
        finding.severity = Severity.ERROR
    apply_policy(findings, bundle, ctx)
    return [f for f in findings if f.blocking]


class TestSafetyChecks:
    def test_image_registry(self, tmp_path):
        bundle = make_bundle(
            tmp_path,
            config={
                "CONTAINER_INFO": {
                    "FILE": "x.sif",
                    "URI": "docker://evil/[[PIPELINE_NAME]]:1",
                }
            },
            files={
                "descriptor.json": descriptor(
                    **{"container-image": {"type": "docker", "image": "nipreps/tool:1"}}
                )
            },
        )
        findings = run(static_safety.check_image_registry, bundle, tmp_path)
        assert [(f.file, f.subject) for f in findings] == [
            ("config.json", "docker.io/evil/tool")
        ]
        assert _exempt(bundle, tmp_path, findings, "docker.io/evil/tool") == []

    def test_image_registry_passes_without_container(self, tmp_path):
        bundle = make_bundle(tmp_path, config={"CONTAINER_INFO": {}})
        assert run(static_safety.check_image_registry, bundle, tmp_path) == []
        assert (
            run(
                static_safety.check_image_registry,
                make_bundle(tmp_path / "b"),
                tmp_path,
            )
            == []
        )

    @pytest.mark.parametrize(
        "value",
        [
            "x; rm -rf /",
            "x && y",
            "x | y",
            "`id`",
            "$(id)",
            "${HOME}",
            "$HOME/x",
            "x > /etc/passwd",
            "x\ny",
        ],
    )
    def test_shell_characters_in_invocation(self, tmp_path, value):
        bundle = make_bundle(tmp_path, files={"invocation.json": {"in": value}})
        findings = run(static_safety.check_shell_characters, bundle, tmp_path)
        assert [(f.file, f.subject) for f in findings] == [("invocation.json", value)]
        assert _exempt(bundle, tmp_path, findings, value) == []
        other = run(static_safety.check_shell_characters, bundle, tmp_path)
        assert _exempt(bundle, tmp_path, other, value + " ") != []

    @pytest.mark.parametrize(
        "value",
        [
            "[[NIPOPPY_DPATH_POST_REORG]]/sub-{subject}/[[NIPOPPY_BIDS_SESSION_ID]]/*",
            "[[FREESURFER_LICENSE_FILE]]",
            "16G",
            "price $5",
        ],
    )
    def test_shell_characters_allows_normal_values(self, tmp_path, value):
        bundle = make_bundle(tmp_path, files={"invocation.json": {"in": value}})
        assert run(static_safety.check_shell_characters, bundle, tmp_path) == []

    def test_shell_characters_in_descriptor(self, tmp_path):
        inputs = [
            {
                "id": "in",
                "name": "in",
                "type": "String",
                "value-key": "[IN]",
                "command-line-flag": "--x;id",
            }
        ]
        command = "tool [IN] | tee log"
        bundle = make_bundle(
            tmp_path,
            files={
                "descriptor.json": descriptor(
                    inputs=inputs, **{"command-line": command}
                )
            },
        )
        findings = run(static_safety.check_shell_characters, bundle, tmp_path)
        assert [f.subject for f in findings] == [command, "--x;id"]

    @pytest.mark.parametrize(
        "container_config,subjects",
        [
            (
                {
                    "BIND_PATHS": [
                        "[[NIPOPPY_DPATH_SCRATCH]]/work:/work",
                        "[[LICENSE]]",
                    ],
                    "ENV_VARS": {"FS_LICENSE": "[[LICENSE]]", "N": "4"},
                },
                [],
            ),
            ({"BIND_PATHS": ["/data:/data"]}, ["/data:/data"]),
            ({"BIND_PATHS": ["~/x"]}, ["~/x"]),
            ({"BIND_PATHS": ["[[UNDECLARED]]"]}, ["[[UNDECLARED]]"]),
            ({"BIND_PATHS": ["relative"]}, ["relative"]),
            (
                {"BIND_PATHS": ["[[NIPOPPY_DPATH_ROOT]]/../.."]},
                ["[[NIPOPPY_DPATH_ROOT]]/../.."],
            ),
            ({"ENV_VARS": {"A": "/etc"}}, ["/etc"]),
            ({"ENV_VARS": {"A": "$HOME/x"}}, ["$HOME/x"]),
            ({"ENV_VARS": {"A": "~"}}, ["~"]),
            (
                {"ENV_VARS": {"A": "[[NIPOPPY_DPATH_ROOT]]/.."}},
                ["[[NIPOPPY_DPATH_ROOT]]/.."],
            ),
        ],
    )
    def test_mount_paths(self, tmp_path, container_config, subjects):
        bundle = make_bundle(
            tmp_path,
            config={
                "VARIABLES": {"LICENSE": "License file"},
                "CONTAINER_CONFIG": container_config,
            },
        )
        findings = run(static_safety.check_mount_paths, bundle, tmp_path)
        assert [f.subject for f in findings] == subjects
        if subjects:
            assert _exempt(bundle, tmp_path, findings, subjects[0]) == []

    def test_mount_paths_checks_steps(self, tmp_path):
        step = {
            "DESCRIPTOR_FILE": "descriptor.json",
            "INVOCATION_FILE": "invocation.json",
            "CONTAINER_CONFIG": {"BIND_PATHS": ["/home"]},
        }
        bundle = make_bundle(tmp_path, config={"STEPS": [step]})
        findings = run(static_safety.check_mount_paths, bundle, tmp_path)
        assert [f.subject for f in findings] == ["/home"]

    @pytest.mark.parametrize(
        "args,subjects",
        [
            (["--bind", "[[NIPOPPY_DPATH_SCRATCH]]:/scratch", "--cleanenv"], []),
            (["-B", "[[LICENSE]],[[NIPOPPY_DPATH_ROOT]]/x:/x"], []),
            (["--mount", "type=bind,src=[[NIPOPPY_DPATH_ROOT]],dst=/data"], []),
            (["--nv", "--writable-tmpfs"], []),
            (["--bind", "/data:/data"], ["/data:/data"]),
            (["--bind=/data"], ["/data"]),
            (["-B", "[[LICENSE]],~/x:/x"], ["~/x:/x"]),
            (["-v", "$HOME:/home"], ["$HOME:/home"]),
            (
                ["--volume=[[NIPOPPY_DPATH_ROOT]]/..:/up"],
                ["[[NIPOPPY_DPATH_ROOT]]/..:/up"],
            ),
            (
                ["--mount", "type=bind,source=/etc,target=/etc"],
                ["type=bind,source=/etc,target=/etc"],
            ),
            (["--mount=type=bind,src=/,dst=/host"], ["type=bind,src=/,dst=/host"]),
        ],
    )
    def test_mount_paths_in_args(self, tmp_path, args, subjects):
        step = {
            "DESCRIPTOR_FILE": "descriptor.json",
            "INVOCATION_FILE": "invocation.json",
            "CONTAINER_CONFIG": {"ARGS": args},
        }
        configs = ({"CONTAINER_CONFIG": {"ARGS": args}}, {"STEPS": [step]})
        for i, config in enumerate(configs):
            root = tmp_path / str(i)
            bundle = make_bundle(
                root, config={"VARIABLES": {"LICENSE": "License file"}, **config}
            )
            findings = run(static_safety.check_mount_paths, bundle, root)
            assert [f.subject for f in findings] == subjects
