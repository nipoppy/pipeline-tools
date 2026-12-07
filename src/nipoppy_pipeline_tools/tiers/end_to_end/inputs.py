"""The items the end-to-end tier fetches into the caches, and their image digest.

The tier and the ``e2e-inputs`` command both use these functions, so a cluster
can fetch the items before the job runs offline. The job then reads the digests
from the file that ``e2e-inputs`` wrote ($PIPELINE_TOOLS_E2E_INPUTS) instead of
resolving the image tags again.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from nipoppy.env import PipelineTypeEnum

from nipoppy_pipeline_tools.bundle import Bundle, relative_path
from nipoppy_pipeline_tools.config import EndToEndSetup, SlurmResources
from nipoppy_pipeline_tools.findings import Tier
from nipoppy_pipeline_tools.tiers.base import CheckContext, SkipCheck, SkipTier
from nipoppy_pipeline_tools.tiers.end_to_end import hpc
from nipoppy_pipeline_tools.tiers.simulation import registry
from nipoppy_pipeline_tools.tiers.simulation.checks import container_uri

INPUTS_ENV = "PIPELINE_TOOLS_E2E_INPUTS"
INPUTS_SCHEMA_VERSION = 1


@dataclass
class BundleInputs:
    """What one bundle's end-to-end run needs.

    ``image`` and ``dataset`` are the arguments of the cache-fetch command.
    ``slurm`` holds the job's resources, and ``slurm_source`` where each one
    comes from: "hpc.json", "setup.yml" or both.
    """

    image_digest: str
    image: list[str]
    dataset: list[str]
    slurm: SlurmResources
    slurm_source: dict[str, str]

    def to_json(self) -> dict[str, Any]:
        """Return the entry of this bundle in the inputs file."""
        data = asdict(self)
        data["slurm"] = {
            "mem_mb": self.slurm.mem_mb,
            "cpus": self.slurm.cpus,
            "time_minutes": self.slurm.time_minutes,
        }
        return data


def setup_for(bundle: Bundle, ctx: CheckContext) -> EndToEndSetup:
    """Return the bundle's end-to-end setup, or raise SkipTier."""
    pipeline_setup = ctx.config.setup.for_pipeline(
        bundle.pipeline_name, bundle.pipeline_version
    )
    if pipeline_setup is None or pipeline_setup.e2e is None:
        raise SkipTier(
            f"No end-to-end setup for {bundle.pipeline_name} "
            f"{bundle.pipeline_version} in setup.yml."
        )
    if bundle.pipeline_type != PipelineTypeEnum.PROCESSING:
        kind = bundle.pipeline_type.value if bundle.pipeline_type else "unknown"
        raise SkipTier(f"The end-to-end tier doesn't support {kind} pipelines yet.")
    return pipeline_setup.e2e


def image_digest(bundle: Bundle, ctx: CheckContext) -> str:
    """Return ``repository@sha256:...`` for the bundle's image, or raise SkipTier.

    Takes it from the file in $PIPELINE_TOOLS_E2E_INPUTS if that is set, else
    from the simulation tier's result, else resolves the image tag.
    """
    if os.environ.get(INPUTS_ENV):
        return _prefetched_digest(bundle, ctx, Path(os.environ[INPUTS_ENV]))
    simulation = ctx.prior_results.get(Tier.SIMULATION)
    digest = simulation.extras.get("image_digest") if simulation else None
    if digest:
        return digest
    try:
        uri = container_uri(bundle, ctx)
    except SkipCheck as skip:
        raise SkipTier(skip.reason) from skip
    if not uri:
        raise SkipTier("The pipeline has no CONTAINER_INFO.URI.")
    image = registry.parse_image(uri)
    if image is None or "[[" in uri:
        raise SkipTier(f"Can't resolve a digest for the image {uri}.")
    try:
        return f"{image.name}@{registry.resolve_digest(image)}"
    except (registry.ImageNotFoundError, registry.RegistryUnavailableError) as error:
        raise SkipTier(f"Can't resolve the digest of {uri}: {error}") from error


def _prefetched_digest(bundle: Bundle, ctx: CheckContext, path: Path) -> str:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise SkipTier(f"Can't read the inputs file {path}: {error}") from error
    if data.get("schema_version") != INPUTS_SCHEMA_VERSION:
        raise SkipTier(f"Unsupported inputs file version in {path}.")
    key = relative_path(bundle.path, ctx.repo_root)
    entry = data.get("pipelines", {}).get(key)
    if entry is None:
        reason = data.get("skipped", {}).get(key, "it isn't in the file")
        raise SkipTier(f"Its inputs weren't fetched: {reason}")
    return entry["image_digest"]


def fetch_args(setup: EndToEndSetup, digest: str) -> tuple[list[str], list[str]]:
    """Return the cache-fetch arguments of the image and of the dataset."""
    data = setup.data
    dataset = [
        data.type,
        data.dataset_id,
        data.dataset_version,
        setup.participant_id,
    ]
    if setup.session_id is not None:
        dataset.append(setup.session_id)
    return ["image", f"docker://{digest}"], dataset


def bundle_inputs(bundle: Bundle, ctx: CheckContext) -> BundleInputs:
    """Return what the bundle's end-to-end run needs, or raise SkipTier."""
    setup = setup_for(bundle, ctx)
    digest = image_digest(bundle, ctx)
    image, dataset = fetch_args(setup, digest)
    fallback = setup.slurm.merged_over(ctx.config.setup.e2e_defaults.slurm)
    slurm, source = job_resources(bundle.path, setup.steps, fallback)
    return BundleInputs(digest, image, dataset, slurm, source)


def job_resources(
    bundle_dir: Path, steps: list[str] | None, fallback: SlurmResources
) -> tuple[SlurmResources, dict[str, str]]:
    """Return the Slurm resources of a job running ``steps`` of ``bundle_dir``.

    Each step's HPC config gives its resources, with ``fallback`` filling the
    fields it doesn't set. The job gets the largest memory and CPU count and the
    sum of the times. Also returns, per field, where the values came from:
    "hpc.json", "setup.yml" or "hpc.json, setup.yml". Without steps, the job gets
    ``fallback``.
    """
    per_step = hpc.step_resources(bundle_dir)
    names = steps if steps is not None else list(per_step)
    configs = [per_step.get(name, SlurmResources()) for name in names]
    if not configs:
        return fallback, dict.fromkeys(("mem", "cpus", "time"), "setup.yml")
    filled = [config.merged_over(fallback) for config in configs]
    source = {
        field: _source([getattr(config, field) is not None for config in configs])
        for field in ("mem", "cpus", "time")
    }
    largest_mem = max(filled, key=lambda r: r.mem_mb)
    minutes = sum(r.time_minutes for r in filled)
    slurm = SlurmResources(
        mem=largest_mem.mem, cpus=max(r.cpus for r in filled), time=str(minutes)
    )
    return slurm, source


def _source(from_hpc: list[bool]) -> str:
    if all(from_hpc):
        return "hpc.json"
    return "hpc.json, setup.yml" if any(from_hpc) else "setup.yml"


def inputs_file(bundles: list[Bundle], ctx: CheckContext) -> dict[str, Any]:
    """Return the contents of the inputs file for ``bundles``.

    Bundles are keyed by their path relative to the repo root. ``skipped`` gives
    the reason for each bundle that can't run. The top-level ``slurm`` holds the
    resources of one job that runs every bundle in turn: the largest memory and
    CPU count, and the sum of the time limits.
    """
    pipelines: dict[str, Any] = {}
    skipped: dict[str, str] = {}
    for bundle in bundles:
        key = relative_path(bundle.path, ctx.repo_root)
        try:
            pipelines[key] = bundle_inputs(bundle, ctx).to_json()
        except SkipTier as skip:
            skipped[key] = skip.reason
    resources = [entry["slurm"] for entry in pipelines.values()]
    return {
        "schema_version": INPUTS_SCHEMA_VERSION,
        "pipelines": pipelines,
        "skipped": skipped,
        "slurm": {
            "mem_mb": max((r["mem_mb"] for r in resources), default=0),
            "cpus": max((r["cpus"] for r in resources), default=0),
            "time_minutes": sum(r["time_minutes"] for r in resources),
        },
    }
