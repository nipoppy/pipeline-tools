"""Schemas of ``policy.yml`` and ``setup.yml`` in ``.nipoppy-pipeline-tools/``.

The policy decides what passes, so changing it can weaken safety; protect it with
CODEOWNERS. The setup only holds inputs for running the checks and drafting new
pipeline versions, and is the file that bots edit.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    field_validator,
    model_validator,
)

from nipoppy_pipeline_tools.catalog import OVERRIDABLE_CHECK_IDS, SAFETY_CHECK_IDS
from nipoppy_pipeline_tools.findings import Severity, Tier
from nipoppy_pipeline_tools.paths import repo_relative
from nipoppy_pipeline_tools.zenodo import check_community_id

CONFIG_DIRNAME = ".nipoppy-pipeline-tools"
POLICY_FILENAME = "policy.yml"
SETUP_FILENAME = "setup.yml"
VALIDATION_TIERS = (Tier.STATIC, Tier.SIMULATION, Tier.END_TO_END)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# A Zenodo community's UUID, not its name.
CommunityId = Annotated[str, AfterValidator(check_community_id)]


# --- policy.yml -----------------------------------------------------------


class Exemption(_Model):
    """One reviewed exemption for one finding subject on one pipeline."""

    check_id: str
    pipeline: str = Field(description="Pipeline directory relative to the repo root.")
    subject: str = Field(
        min_length=1,
        description="Exact finding subject, e.g. the image repository for "
        "static/safety/image-registry.",
    )
    reason: str = Field(
        min_length=1, description="Why this is safe, and where it was reviewed."
    )

    @field_validator("check_id")
    @classmethod
    def _exemptable(cls, value: str) -> str:
        if value not in SAFETY_CHECK_IDS:
            raise ValueError(
                f"Check {value} can't be exempted; only {sorted(SAFETY_CHECK_IDS)} can."
            )
        return value

    @field_validator("pipeline")
    @classmethod
    def _normalize_pipeline(cls, value: str) -> str:
        return repo_relative(value)


class Policy(_Model):
    """Contents of ``policy.yml``."""

    registry_allowlist: list[str] = Field(
        default_factory=list,
        description="Allowed image repository prefixes, each ending in '/', e.g. "
        "docker.io/nipreps/. Images are compared in lowercase, with the registry "
        "written out: nipreps/fmriprep:24.1.1 is docker.io/nipreps/fmriprep.",
    )
    fail_on_warning: bool = Field(
        default=False, description="Whether warnings make checks fail, like errors."
    )
    severity_overrides: dict[str, Severity] = Field(
        default_factory=dict,
        description="Check ID to severity (error, warning or info), e.g. "
        "{static/convention/no-default-values: info}. Only static/convention/* checks.",
    )
    script_pipelines: list[str] = Field(
        default_factory=list,
        description="Pipeline names whose command line starts with "
        "'python [SCRIPT_PATH]' (static/convention/command-start).",
    )
    exemptions: list[Exemption] = Field(default_factory=list)
    required_tiers: list[Tier] = Field(
        default_factory=lambda: [Tier.STATIC, Tier.SIMULATION],
        description="Tiers that must have passed before publishing "
        "(publication/required-tiers). Add end-to-end to require it.",
    )

    @field_validator("required_tiers")
    @classmethod
    def _validation_tiers(cls, value: list[Tier]) -> list[Tier]:
        bad = [t.value for t in value if t not in VALIDATION_TIERS]
        if bad:
            raise ValueError(
                f"Required tiers must be one of static, simulation, "
                f"end-to-end; got {bad}."
            )
        return value

    @field_validator("registry_allowlist")
    @classmethod
    def _trailing_slash(cls, value: list[str]) -> list[str]:
        bad = [entry for entry in value if not entry.endswith("/")]
        if bad:
            raise ValueError(f"Allowlist entries must end with '/': {bad}")
        return value

    @field_validator("severity_overrides")
    @classmethod
    def _overridable(cls, value: dict[str, Severity]) -> dict[str, Severity]:
        bad = sorted(set(value) - OVERRIDABLE_CHECK_IDS)
        if bad:
            raise ValueError(
                f"Severity can't be overridden for {bad}; only for static/convention/*."
            )
        return value


# --- setup.yml -------------------------------------------------------


# Where the end-to-end job sees the caches (licenses/, templateflow/, data/ and
# containers/<sha256 of image>.sif). Use paths under it as pipeline variable
# values in setup.yml, e.g. /opt/pipeline-tools/licenses/freesurfer.txt. Where
# the caches are elsewhere, $PIPELINE_TOOLS_MOUNT_ROOT replaces this prefix.
E2E_MOUNT_ROOT = PurePosixPath("/opt/pipeline-tools")


_HPC_TIME = re.compile(r"^(?:(?P<days>\d+)-)?(?P<rest>\d+(?::\d+){0,2})$")
# Slurm --mem: a number of megabytes, or a number with a K, M, G or T suffix.
_SLURM_MEM = re.compile(r"^(?P<number>\d+)(?P<unit>[KMGT]?)$")
_MEM_UNIT_MB = {"K": 1 / 1024, "": 1, "M": 1, "G": 1024, "T": 1024 * 1024}


def parse_hpc_time(value: Any) -> float | None:
    """Return seconds for a Slurm-style time limit, or None if not understood.

    Accepts ``minutes``, ``minutes:seconds``, ``hours:minutes:seconds`` and,
    with a ``days-`` prefix, ``days-hours``, ``days-hours:minutes`` and
    ``days-hours:minutes:seconds``.
    """
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    match = _HPC_TIME.match(str(value).strip())
    if match is None:
        return None
    numbers = [int(n) for n in match.group("rest").split(":")]
    if match.group("days") is None:
        units = {1: [60], 2: [60, 1], 3: [3600, 60, 1]}[len(numbers)]
        total = 0
    else:
        units = [3600, 60, 1][: len(numbers)]
        total = int(match.group("days")) * 86400
    return float(total + sum(n * u for n, u in zip(numbers, units, strict=True)))


class SlurmResources(_Model):
    """Slurm resources of an end-to-end job on a cluster.

    The job takes its resources from the steps' HPC configs. These fields are
    used for what the HPC configs don't set. Unset fields take the value from
    ``e2e_defaults.slurm``.
    """

    mem: str | None = Field(
        default=None, description="Memory, in Slurm's --mem syntax, e.g. 32G."
    )
    cpus: PositiveInt | None = Field(
        default=None, description="Number of CPUs (Slurm's --cpus-per-task)."
    )
    time: str | None = Field(
        default=None, description="Time limit, in Slurm's --time syntax, e.g. 4:00:00."
    )

    @field_validator("mem")
    @classmethod
    def _mem(cls, value: str | None) -> str | None:
        if value is not None and not _SLURM_MEM.match(value):
            raise ValueError(f"not a Slurm memory size, e.g. 32G: {value}")
        return value

    @field_validator("time")
    @classmethod
    def _time(cls, value: str | None) -> str | None:
        if value is not None and not parse_hpc_time(value):
            raise ValueError(f"not a Slurm time limit, e.g. 4:00:00: {value}")
        return value

    @property
    def mem_mb(self) -> int | None:
        """Return ``mem`` in megabytes, rounded up."""
        if self.mem is None:
            return None
        match = _SLURM_MEM.match(self.mem)
        return math.ceil(int(match["number"]) * _MEM_UNIT_MB[match["unit"]])

    @property
    def time_minutes(self) -> int | None:
        """Return ``time`` in minutes, rounded up."""
        if self.time is None:
            return None
        return math.ceil(parse_hpc_time(self.time) / 60)

    def merged_over(self, defaults: SlurmResources) -> SlurmResources:
        """Return ``defaults`` with the fields set here replacing theirs."""
        return defaults.model_copy(update=self.model_dump(exclude_none=True))


class OpenNeuroData(_Model):
    """An OpenNeuro dataset, downloaded at a fixed version."""

    type: Literal["openneuro"]
    dataset_id: str = Field(description="OpenNeuro dataset id, e.g. ds000114.")
    dataset_version: str = Field(description="Dataset version, e.g. 1.0.2.")


# Test data sources. New source types are added to this union, each with its own
# ``type`` value.
DataSource = Annotated[OpenNeuroData, Field(discriminator="type")]


class EndToEndSetup(_Model):
    """End-to-end tier settings for one pipeline.

    Bidsification pipelines aren't supported yet.
    """

    data: DataSource
    participant_id: str = Field(description="Participant to run, without sub-.")
    session_id: str | None = Field(
        default=None, description="Session to run, without ses-."
    )
    steps: list[str] | None = Field(
        default=None, description="Steps to run, in order. Default: all steps."
    )
    invocation_overrides: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Per step name, invocation values that replace the pipeline's "
        "for the real run only (not the simulation), e.g. to make it faster: "
        "{default: {sloppy: true}}.",
    )
    timeout_minutes: PositiveInt | None = Field(
        default=None, description="Default: e2e_defaults.timeout_minutes."
    )
    slurm: SlurmResources = Field(
        default_factory=SlurmResources,
        description="Resources of the job on a Slurm cluster, for what the steps' "
        "HPC configs don't set.",
    )


class PipelineSetup(_Model):
    """Setup for a pipeline, or for one of its versions."""

    variables: dict[str, str] = Field(
        default_factory=dict,
        description="Values of the pipeline's [[VARIABLES]]. Paths must be valid on "
        "the end-to-end runner VM, e.g. under /opt/pipeline-tools. The simulation "
        "tier only puts them in command lines, so they needn't exist there.",
    )
    reference: str | None = Field(
        default=None,
        description="Bundle directory, relative to the repo root, whose rendered "
        "command lines the simulation tier compares against. Default: the "
        "previous version of the same pipeline in the repo.",
    )
    e2e: EndToEndSetup | None = None
    communities: list[CommunityId] = Field(
        default_factory=list,
        description="Ids of Zenodo communities that publish asks to include a new "
        "record of this pipeline in, besides the repo-wide communities.",
    )
    nipoppy_community: bool = Field(
        default=False,
        description="Ask the Nipoppy Zenodo community to include each upload of "
        "this pipeline, with nipoppy pipeline upload --community.",
    )

    @field_validator("reference")
    @classmethod
    def _relative_reference(cls, value: str | None) -> str | None:
        return None if value is None else repo_relative(value)


_GITHUB_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PARSER_LOCATION = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")


def _parser_location(value: str | None) -> str | None:
    if value is not None and not _PARSER_LOCATION.match(value):
        raise ValueError(f"Expected MODULE:ATTRIBUTE, got {value!r}.")
    return value


class StepParser(_Model):
    """The command-line parser that one step's descriptor is generated from."""

    parser_type: str = Field(
        description="Type of the parser, e.g. argparse, as python-cli-to-boutiques "
        "expects it."
    )
    parser_location: Annotated[str, AfterValidator(_parser_location)] = Field(
        description="Python path of the parser, as MODULE:ATTRIBUTE."
    )


class UpdateSettings(_Model):
    """How ``detect-versions`` and ``draft-config`` find and draft new versions.

    Give either ``parser_type`` and ``parser_location``, when every step uses
    the same descriptor, or ``steps``.
    """

    github_repo: str = Field(
        description="GitHub repository of the pipeline, e.g. nipreps/fmriprep."
    )
    version_source: Literal["releases", "tags"] = Field(
        description="Whether new versions are GitHub releases or only tags."
    )
    parser_type: str | None = Field(
        default=None,
        description="Type of the pipeline's command-line parser, e.g. argparse, "
        "as python-cli-to-boutiques expects it.",
    )
    parser_location: Annotated[str | None, AfterValidator(_parser_location)] = Field(
        default=None,
        description="Python path of the parser, as MODULE:ATTRIBUTE, e.g. "
        "fmriprep.cli.parser:_build_parser.",
    )
    steps: dict[str, StepParser] | None = Field(
        default=None,
        description="Parser of each step, by step name, for pipelines whose steps "
        "use different descriptors.",
    )
    docker_image: str = Field(
        description="Container image without a tag, e.g. nipreps/fmriprep. The "
        "version is its tag."
    )
    source_code_directory: str = Field(
        description="Directory with the pipeline's source code, relative to its "
        "repository root. Its changes are summarized for the LLM."
    )

    @field_validator("github_repo")
    @classmethod
    def _owner_and_name(cls, value: str) -> str:
        if not _GITHUB_REPO.match(value):
            raise ValueError(f"Expected OWNER/NAME, got {value!r}.")
        return value

    @field_validator("source_code_directory")
    @classmethod
    def _relative(cls, value: str) -> str:
        return repo_relative(value)

    @model_validator(mode="after")
    def _one_parser_setting(self) -> UpdateSettings:
        single = self.parser_type is not None or self.parser_location is not None
        if single and self.steps is not None:
            raise ValueError(
                "Give parser_type and parser_location, or steps, not both."
            )
        if self.steps is None and (
            self.parser_type is None or self.parser_location is None
        ):
            raise ValueError("Give parser_type and parser_location, or steps.")
        if self.steps == {}:
            raise ValueError("steps must name at least one step.")
        return self

    def parser(self, step_name: str | None) -> StepParser | None:
        """Return the parser of step ``step_name``, or None if steps don't name it."""
        if self.steps is None:
            return StepParser(
                parser_type=self.parser_type, parser_location=self.parser_location
            )
        return self.steps.get(step_name or "")


class PipelineEntry(PipelineSetup):
    """Setup for every version of a pipeline, keyed by pipeline name.

    An entry in ``versions`` replaces this setup entirely for that version. Quote
    version keys in YAML, e.g. ``"24.1"``. The entry applies to every pipeline
    type with this name; use ``versions`` to tell them apart.
    """

    versions: dict[str, PipelineSetup] = Field(default_factory=dict)
    updates: UpdateSettings | None = Field(
        default=None,
        description="Settings for drafting the config files of new versions. "
        "Pipelines without them are left out of detect-versions.",
    )


_DEFAULT_SLURM = SlurmResources(mem="64G", cpus=8, time="12:00:00")


class EndToEndDefaults(_Model):
    """Repo-wide end-to-end settings."""

    timeout_minutes: PositiveInt = 720
    slurm: SlurmResources = Field(
        default_factory=lambda: _DEFAULT_SLURM,
        description="Resources of the job on a Slurm cluster, for what the steps' "
        "HPC configs and e2e.slurm don't set. Unset fields keep their default: "
        "64G, 8 CPUs, 12:00:00.",
    )

    @field_validator("slurm")
    @classmethod
    def _fill_slurm(cls, value: SlurmResources) -> SlurmResources:
        return value.merged_over(_DEFAULT_SLURM)


class Setup(_Model):
    """Contents of ``setup.yml``."""

    pipeline_globs: list[str] = Field(
        default_factory=lambda: ["pipelines/*/*"],
        description="Globs of pipeline directories, relative to the repo root.",
    )

    @field_validator("pipeline_globs")
    @classmethod
    def _relative_globs(cls, value: list[str]) -> list[str]:
        return [repo_relative(glob) for glob in value]

    mirror_path: str | None = Field(
        default=None,
        description="Local checkout of the pipeline-store-mirror repo, absolute "
        "or relative to the repo root. Used to find the processing pipelines that "
        "extraction pipelines depend on when they aren't in this repo.",
    )
    e2e_defaults: EndToEndDefaults = Field(default_factory=EndToEndDefaults)
    communities: list[CommunityId] = Field(
        default_factory=list,
        description="Ids of the Zenodo communities that publish asks to include "
        "every new record in; a pipeline's own communities are added. New versions "
        "stay in their record's communities.",
    )
    pipelines: dict[str, PipelineEntry] = Field(default_factory=dict)

    def for_pipeline(self, name: str, version: str) -> PipelineSetup | None:
        """Return the setup for pipeline ``name`` at ``version``.

        A ``versions`` entry wins over the pipeline-level setup. Returns None if
        the pipeline has no entry.
        """
        entry = self.pipelines.get(name)
        if entry is None:
            return None
        if version in entry.versions:
            return entry.versions[version]
        # Every field but versions, so that new fields aren't forgotten.
        return PipelineSetup(
            **{name: getattr(entry, name) for name in PipelineSetup.model_fields}
        )

    def communities_for(self, name: str, version: str) -> list[str]:
        """Return the repo-wide communities, then those of pipeline ``name``."""
        settings = self.for_pipeline(name, version)
        own = settings.communities if settings else []
        return list(dict.fromkeys(self.communities + own))

    def nipoppy_community_for(self, name: str, version: str) -> bool:
        """Return whether pipeline ``name`` at ``version`` has nipoppy_community."""
        settings = self.for_pipeline(name, version)
        return settings is not None and settings.nipoppy_community

    def unmatched_entries(self, pipelines: set[tuple[str, str]]) -> list[str]:
        """Return entries that match none of the ``(name, version)`` pairs."""
        names = {name for name, _ in pipelines}
        unmatched = []
        for name, entry in self.pipelines.items():
            if name not in names:
                unmatched.append(name)
                continue
            unmatched.extend(
                f"{name} {version}"
                for version in entry.versions
                if (name, version) not in pipelines
            )
        return unmatched


# --- loading --------------------------------------------------------------


@dataclass
class ChecksConfig:
    """The policy and setup of a repo.

    ``*_path`` is None when the file doesn't exist and defaults are used.
    """

    policy: Policy = field(default_factory=Policy)
    setup: Setup = field(default_factory=Setup)
    policy_path: Path | None = None
    setup_path: Path | None = None


def load_config(config_dir: str | Path) -> ChecksConfig:
    """Load ``policy.yml`` and ``setup.yml`` from ``config_dir``.

    A missing or empty file gives that file's defaults. Raises ValueError (or
    its subclass ValidationError) if a file is invalid.
    """
    config_dir = Path(config_dir)
    policy_path = config_dir / POLICY_FILENAME
    setup_path = config_dir / SETUP_FILENAME
    return ChecksConfig(
        policy=Policy.model_validate(_read_yaml(policy_path)),
        setup=Setup.model_validate(_read_yaml(setup_path)),
        policy_path=policy_path if policy_path.is_file() else None,
        setup_path=setup_path if setup_path.is_file() else None,
    )


def _read_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as error:
        raise ValueError(f"{path} is not valid YAML: {error}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping, not {type(data).__name__}")
    return data
