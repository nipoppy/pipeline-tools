"""Check IDs, tiers and default severities.

Check IDs are ``<tier>/<name>``; static IDs are ``static/<category>/<name>``,
and the category sets the policy: ``static/nipoppy/*`` always blocks,
``static/convention/*`` severities can be changed in ``policy.yml``, and
``static/safety/*`` can only be bypassed by a reviewed exemption. The
``static/nipoppy/*`` checks wrap Nipoppy's own bundle validation rather than
reimplementing it.

Every check registers under an id from ``CHECK_CATALOG`` and reports findings at
the severity given here. Once a tier module sets ``COMPLETE = True``, the tests
require every catalog id of that tier to be registered.
"""

from nipoppy_pipeline_tools.findings import Severity, Tier

E, W, INFO = Severity.ERROR, Severity.WARNING, Severity.INFO
STATIC, SIMULATION, END_TO_END, PUBLICATION, COMPATIBILITY = (
    Tier.STATIC,
    Tier.SIMULATION,
    Tier.END_TO_END,
    Tier.PUBLICATION,
    Tier.COMPATIBILITY,
)

CHECK_CATALOG: dict[str, tuple[Tier, Severity, str]] = {
    # Nipoppy's own bundle validation
    "static/nipoppy/config": (STATIC, E, "config.json is valid; SCHEMA_VERSION is set"),
    "static/nipoppy/descriptor": (
        STATIC,
        E,
        "Descriptors pass bosh validate, no [[...]]",
    ),
    "static/nipoppy/invocation": (
        STATIC,
        E,
        "Invocations are valid for their descriptor",
    ),
    "static/nipoppy/step-files": (
        STATIC,
        E,
        "hpc, tracker and PyBIDS ignore files parse",
    ),
    "static/nipoppy/pipeline-layout": (
        STATIC,
        E,
        "Referenced files in the pipeline directory, no subdirectories",
    ),
    # Conventions
    "static/convention/legacy-placeholders": (
        STATIC,
        W,
        "No legacy container placeholders",
    ),
    "static/convention/command-start": (
        STATIC,
        W,
        "Command line starts with executable",
    ),
    "static/convention/no-default-values": (STATIC, W, "No default-value on inputs"),
    "static/convention/no-custom-nipoppy": (
        STATIC,
        W,
        "No custom.nipoppy in descriptors",
    ),
    "static/convention/no-bind-flag": (STATIC, W, "No --bind in config.json"),
    "static/convention/update-status": (
        STATIC,
        W,
        "Bidsification: one UPDATE_STATUS step",
    ),
    "static/convention/script-exists": (STATIC, W, "Extraction script_path exists"),
    "static/convention/own-paths-exist": (
        STATIC,
        E,
        "Paths into the pipeline directory exist",
    ),
    "static/convention/unreferenced-files": (
        STATIC,
        W,
        "No files config.json doesn't use",
    ),
    # Safety
    "static/safety/image-registry": (
        STATIC,
        E,
        "Images in config/descriptors allowlisted",
    ),
    "static/safety/shell-characters": (
        STATIC,
        E,
        "No shell metacharacters in commands",
    ),
    "static/safety/mount-paths": (
        STATIC,
        E,
        "Binds and env vars use Nipoppy/variable roots",
    ),
    # Simulation
    "simulation/nipoppy-placeholders": (SIMULATION, E, "No [[NIPOPPY_*]] left"),
    "simulation/variables": (SIMULATION, E, "No [[VARIABLE]] left in invocations"),
    "simulation/runs": (SIMULATION, E, "Every step simulates without error"),
    "simulation/image-digest": (SIMULATION, E, "Image tag resolves to a digest"),
    "simulation/command-diff": (SIMULATION, INFO, "Command line and diff to reference"),
    # End-to-end
    "end-to-end/simulate-all": (END_TO_END, E, "Full-dataset --simulate exits 0"),
    "end-to-end/run": (END_TO_END, E, "Single participant/session run exits 0"),
    "end-to-end/tracker": (END_TO_END, E, "Tracker status is SUCCESS"),
    "end-to-end/log-placeholders": (END_TO_END, E, "No unresolved [[...]] in logs"),
    "end-to-end/runtime": (END_TO_END, W, "Runtime within hpc.json TIME"),
    "end-to-end/outputs": (END_TO_END, INFO, "Untracked outputs, tree diff, resources"),
    # Publication
    "publication/unchanged-files": (PUBLICATION, E, "Files match the tested report"),
    "publication/required-tiers": (PUBLICATION, E, "Required tiers passed"),
    "publication/latest-base": (PUBLICATION, E, "Base is the latest Zenodo revision"),
    "publication/clean-tree": (PUBLICATION, E, "Working tree is clean and on main"),
    # Compatibility (report only)
    "compatibility/nipoppy-warnings": (
        COMPATIBILITY,
        INFO,
        "Nipoppy validation errors and warnings",
    ),
    "compatibility/deprecated-fields": (
        COMPATIBILITY,
        INFO,
        "Per-version deprecations",
    ),
}

# Checks whose severity a repo may change in policy.yml.
OVERRIDABLE_CHECK_IDS = frozenset(
    i for i in CHECK_CATALOG if i.startswith("static/convention/")
)

# Safety checks: only a reviewed exemption bypasses them, and a blocking one stops
# the end-to-end tier from running a container.
SAFETY_CHECK_IDS = frozenset(i for i in CHECK_CATALOG if i.startswith("static/safety/"))
