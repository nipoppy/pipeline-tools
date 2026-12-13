# Contracts

These are the interfaces and file formats the package is built on. Change them here first, then in the code.

| Contract | File | Used by |
| --- | --- | --- |
| Tiers, findings, tier results, JSON report, tier output keys | `src/nipoppy_pipeline_tools/findings.py` | every tier, the publication gate, CI summaries |
| Check IDs, tiers, default severities, policy sets | `src/nipoppy_pipeline_tools/catalog.py` | all checks, reviewers |
| `.nipoppy-pipeline-tools/policy.yml` and `setup.yml` | `src/nipoppy_pipeline_tools/config.py`, `examples/.nipoppy-pipeline-tools/` | every repo |
| Check registry, policy, tier runner | `src/nipoppy_pipeline_tools/tiers/base.py`, `src/nipoppy_pipeline_tools/tiers/runner.py` | all checks |
| Image normalization and allowlist matching | `src/nipoppy_pipeline_tools/images.py` | `static/safety/image-registry`, `simulation/image-digest` |
| Pipeline discovery, paths, hash, reference resolution | `src/nipoppy_pipeline_tools/bundle.py` | CLI, gates, sync |
| Mirror layout (`zenodo-record.json` next to an untouched `files/`), `index.json` | `src/nipoppy_pipeline_tools/schemas/mirror.py` | mirror, sync |
| `zenodo_ids.json` in authoring repos | `src/nipoppy_pipeline_tools/schemas/zenodo_ids.py` | sync, publish helper |
| Markdown summary | `src/nipoppy_pipeline_tools/markdown.py` | PR comments, job summaries |
| CLI | `src/nipoppy_pipeline_tools/cli.py` | users, CI, VM runner, LLM loops |
| GitHub action and reusable workflow | `action.yml`, `.github/workflows/validate.yml` | pipeline repos |

## Tiers

They run in this order, whatever order `--tiers` gives:

| Tier | What it does |
| --- | --- |
| `static` | Reads the pipeline's files; nothing runs |
| `simulation` | Installs the pipeline in a temporary study and renders each step's command with Nipoppy's `--simulate`; no container runs |
| `end-to-end` | Runs the pipeline on test data on the VM |
| `publication` | Checks right before `nipoppy pipeline upload` |
| `compatibility` | Nipoppy validation warnings (e.g. deprecations) and deprecation rules, with whichever Nipoppy is installed; CI also runs it against upcoming Nipoppy. Report only |

A tier is SKIPPED, never PASSED, when it has no registered checks or a check raises `SkipTier` (a precondition of the whole tier isn't met); the result's `not_applicable` is true if the pipeline has nothing for the tier to check, e.g. the simulation tier for a pipeline whose steps have no descriptor or invocation. A check that can't run on one pipeline raises `SkipCheck`; the other checks still run and the result lists it under `skipped_checks`. Only PASSED counts as passing. The `compatibility` tier is report only: its result never changes the exit code.

The end-to-end tier runs a container only if every `static/safety/*` check ran in the static tier and none failed. The static tier runs first if it wasn't requested, and its result is included in the report.

## Check IDs

Check IDs are `<tier>/<name>`, listed in `catalog.py`, e.g. `simulation/command-diff`. Static IDs add a category, `static/<category>/<name>`, and each category has its own rule:

| Category | Rule |
| --- | --- |
| `static/nipoppy/*` | Nipoppy's own pipeline validation. Errors always fail. |
| `static/convention/*` | Style rules. Warnings; `policy.yml` can change their severity. |
| `static/safety/*` | Errors fail. Only a reviewed exemption in `policy.yml` bypasses them. A failing safety check stops the end-to-end tier from running a container. |

Safety check scope:

- `static/safety/image-registry` checks `CONTAINER_INFO.URI` and each descriptor's `container-image`.
- `static/safety/mount-paths` checks `BIND_PATHS` and bind flags in `CONTAINER_CONFIG.ARGS` (`--bind`, `-B`, `-v`, `--volume`, `--mount`), at config and step level. The host side must start with a `[[NIPOPPY_*]]` path or a pipeline variable declared in `VARIABLES` (its value is set by the study, not the pipeline).

## Configuration

Two files in `<repo root>/.nipoppy-pipeline-tools/`. A missing file means default settings, and the report says so.

| File | Contents | Who edits it |
| --- | --- | --- |
| `policy.yml` | `registry_allowlist`, `fail_on_warning`, `severity_overrides`, `script_pipelines`, `exemptions`, `required_tiers` | Maintainers only; protect with CODEOWNERS |
| `setup.yml` | `pipeline_globs`, `mirror_path`, `e2e_defaults`, `communities`, `pipelines` | Maintainers and bots |

Per-pipeline setup is keyed by pipeline name. An entry under `versions:` replaces the pipeline-level setup for that version. Names and versions are never parsed from strings.

Pipeline `variables` are one set for both the simulation and end-to-end tiers. Values are paths as seen by Nipoppy in the end-to-end job container, which mounts the VM's caches under `/opt/pipeline-tools`: `licenses/` (e.g. `licenses/freesurfer.txt`), `templateflow/` and `data/` (constants `E2E_*` in `config.py`). The simulation tier only renders them into commands, so they don't need to exist there. Where the caches are somewhere else, e.g. on a Slurm cluster, the end-to-end tier replaces the `/opt/pipeline-tools` prefix of every variable value that starts with it (the whole value, or up to a `/`) with `$PIPELINE_TOOLS_MOUNT_ROOT`. Other values are left as they are.

A pipeline entry applies to every pipeline type with that name. Use `versions:` to give same-named pipelines of different types different setups.

`pipeline_globs` and `reference` must be relative to the repo root, without `..`. Pipelines must be inside the repo root. In a git repo, discovery skips pipelines whose `config.json` isn't tracked by git.

End-to-end test data is set in `e2e.data`, with a `type`. The only type so far is `openneuro` (`dataset_id`, `dataset_version`); new types are added to the same field. `e2e.participant_id` and `e2e.session_id` choose what to run; `e2e.steps` the steps (default: every step with a descriptor or invocation file, in pipeline order). `e2e.invocation_overrides` maps a step name to Boutiques input ids and values that are merged (top-level keys replace) over that step's invocation in the study's installed copy of the pipeline, for the real run only; the file is restored afterwards. Bidsification and extraction pipelines aren't supported by the end-to-end tier yet. When the tier runs on a Slurm cluster, the job requests exactly what the HPC configs (`HPC_CONFIG_FILE`) of the steps it runs give: the largest `MEMORY` and `CORES` and the sum of `TIME`s, since the steps run one after the other. A value that is missing, a placeholder or not in Slurm's syntax comes from `e2e.slurm` (`mem` in Slurm's `--mem` syntax, e.g. `32G`; `cpus`; `time` in Slurm's `--time` syntax), then from `e2e_defaults.slurm` (default `64G`, 8 CPUs, `12:00:00`). Only HPC configs inside the bundle directory are read. The cluster caps the request at its own limits.

## Policy

- The runner sets each finding's severity from the catalog; a check can't choose it.
- `severity_overrides` apply to `static/convention/*` only. Other ids are rejected when the file loads.
- A finding is exempted if an exemption matches its check ID, pipeline path and `subject` exactly. Only `static/safety/*` can be exempted.
- An error makes its check fail unless exempted. A warning does so only with `fail_on_warning: true`. Info never does. In the code, such a finding has `blocking` set.
- A check that crashes (including `SystemExit`), returns something other than a list of findings, or reports another check's id produces a `crash` finding. It always fails and can't be overridden or exempted.

## Report

The JSON report records the tool and Nipoppy versions, the tiers requested, the git commit and whether the working tree had uncommitted changes, and the sha256 of `policy.yml` and `setup.yml`. Pipeline paths are relative to the repo root. Each tier result lists the checks that ran (`checks_run`) and those that skipped themselves (`skipped_checks`). Tier outputs go in `extras`, with the keys defined by `SimulationExtras` and `EndToEndExtras`; end-to-end outputs are per step. In simulation outputs, `rendered_commands` holds each step's full command line and `container_command` only its container part; `command_diff` holds, per step, a unified diff (as `git diff` gives) of the reference's and the bundle's container and pipeline commands, written one shell-quoted token per line, or `no changes`. `Report.to_markdown()` (see `markdown.py`) returns a summary for PR comments and job summaries: provenance (tool and Nipoppy versions, commit, uncommitted-changes flag), a table of pipelines by tier (passed, failed with its number of failing findings, skipped with the reason; above 10 pipelines, only those with failures or warnings, with a count of the others), failures (check ID, file, message), other warnings (exempted findings left out), then a "Report summary" section with a subheading per pipeline for its `command_diff` (headed with the `reference_path` it was compared against) and end-to-end step results. Message lines after the first are collapsed in a `<details>` block. It stays under 60,000 characters, below GitHub's 65,536 limit: at most 100 table rows, messages cut at 500 characters, and later sections get only what earlier ones leave, each cut with a "more not shown" note. Readers ignore unknown fields and refuse a different major `schema_version`. A new tier, status or severity value needs a new major version, because older readers reject unknown values.

## Images

Names are lowercased, `docker://` is removed, Docker Hub and its alias hosts (`index.docker.io`, `registry-1.docker.io`) become `docker.io` and official images get `library/` before comparison, e.g. `docker://nipreps/fmriprep:24.1.1` → `docker.io/nipreps/fmriprep`. Allowlist entries end with `/`, so `docker.io/nipreps/` doesn't allow `docker.io/nipreps-evil/`.

## Zenodo access

All Zenodo calls go through Nipoppy's `nipoppy.zenodo_api.ZenodoAPI`. Until Nipoppy has the missing pieces below, `nipoppy_pipeline_tools.zenodo` holds a small subclass of `ZenodoAPI` that adds only those methods, reusing its HTTP client and errors; it is meant to be moved into Nipoppy.

| Need | `ZenodoAPI` |
| --- | --- |
| Download a record's files with MD5 check | `download_record_files` |
| Latest version of a record | `get_latest_version_id` |
| Record metadata (keywords, title) | `get_record_metadata` |
| Records with the Nipoppy keyword / in the community | `search_records(keywords=..., community_id=...)` |
| Every version of every record, all pages | Missing: `search_records` returns one page and latest versions only |
| A record's file list and checksums, DOI, concept id | Missing: only private `_get_record` / `_get_files_checksum`; the subclass's searches return whole records |
| Request community inclusion (for `publish --community`) | `request_community_inclusion` |
| Open community inclusion requests | Missing |

Missing pieces live in the subclass until they are added to `ZenodoAPI` in Nipoppy. Nothing `ZenodoAPI` already does is reimplemented.

## CLI

```console
nipoppy-pipeline-tools check [PIPELINE ...] --tiers static,simulation \
  --repo-root . --config-dir .nipoppy-pipeline-tools --reference <dir> \
  --work-dir <dir> --report report.json
nipoppy-pipeline-tools publish <pipeline> --zenodo-token-file <token file> \
  [--zenodo-id <id> | --new-record] [--mirror <dir or URL>] [--community] [--yes] \
  [--end-to-end-report <report.json>]
nipoppy-pipeline-tools publish --changed-since <ref> --zenodo-token-file <token file> \
  [--community] [--yes] [--summary <path>]
nipoppy-pipeline-tools e2e-inputs PIPELINE [--repo-root .] \
  [--config-dir .nipoppy-pipeline-tools] [--output inputs.json]
nipoppy-pipeline-tools render-report [REPORT ...] [--title TEXT] \
  [--missing PIPELINE ...] [--link URL] [--hide-tiers] [--output summary.md]
nipoppy-pipeline-tools detect-versions [--repo-root .] [--config-dir <dir>] \
  [--pr-branch-prefix <prefix>] [--github-output <path>]
nipoppy-pipeline-tools draft-config NAME VERSION --descriptor <descriptor.json> \
  --pipeline-repo <dir> [--repo-root .] [--config-dir <dir>] \
  [--pr-description <path>] [--max-retries 3] [--substitutions-reference <path>]
```

`e2e-inputs` writes, as JSON, what the end-to-end tier needs for one pipeline, so that a Slurm cluster can fetch it before the offline job runs. It resolves image tags to digests, so it needs network access. The file has `schema_version` (1), `pipelines` (keyed by pipeline path relative to the repo root: `image_digest`, `image` and `dataset` as cache-fetch arguments, `slurm` with `mem_mb`, `cpus` and `time_minutes`, and `slurm_source` with, for `mem`, `cpus` and `time`, where the value came from: `hpc.json`, `setup.yml` or both)) and `skipped` (pipeline path to the reason the tier would skip it). The pipeline is in one of the two. It exits 0, or 2 on invalid input. The tier and this command share one function, so the two give the same items.

`render-report` merges JSON reports into one (provenance from the first, pipelines, tiers and warnings from all) and writes its Markdown summary, as `check --markdown` does, with `--title` instead of "Pipeline checks" in the heading, `--link` under it and, with `--hide-tiers`, no tiers in the provenance line. Each `--missing` pipeline gets a "no report" row and makes the verdict "checks failed". It exits 0 whatever the results, or 2 if given nothing or a report can't be read.

`check` also takes `--markdown <path>` (the Markdown summary above) and `--changed-since <ref>`. It always ends by printing the number of pipelines checked and failed, then each failure and each non-exempted warning as `<pipeline>/<file>: <check id>: <message>`. `--github-annotations` also prints each of them as a GitHub Actions `::error` or `::warning` command for the finding's file (the pipeline's `config.json` when the finding has none); the composite action passes it.

`check` and `publish` both take `--zenodo-ids <path>` (default `<repo root>/zenodo_ids.json`; like every path option, a given path is relative to the current directory, not `--repo-root`), `--default-branch` (default `main`) and `--no-clean-tree-check`, which configure the publication tier. `check` also takes `--validated-report <report.json>`, the report of the validation being published.

`publish` runs the static and simulation tiers on the pipeline in process, then the publication tier with that report as the validated report. If any check fails, it prints the failures and exits 1 without uploading. Otherwise it shows a summary and asks for confirmation (`--yes` skips it), then runs `nipoppy pipeline upload --yes` with the token from `--zenodo-token-file`, `--zenodo-id`, and `--community` if it was given or the pipeline's `setup.yml` entry has `nipoppy_community: true`; Nipoppy prints the DOI. If the pipeline has an entry in `zenodo_ids.json`, `--zenodo-id` defaults to its concept id, and any other value than that concept id or the entry's `record_id` is refused (exit 2) before the checks run. Without a Zenodo id, `publish` reads the mirror's `index.json` (`--mirror`, default as for `pull`) and refuses (exit 2) if a concept's latest, non-removed version has the same pipeline type, name and version; `--new-record` skips this, e.g. for a record owned by someone else. An unreadable mirror is also refused (exit 2). Nipoppy's own checks (record match, duplicates, unchanged files) still apply. `--end-to-end-report` supplies the end-to-end result when `required_tiers` includes `end-to-end`; its file checksums must equal the pipeline's. `--report` writes the combined report. `zenodo_ids.json` is not written unless `--update-zenodo-ids` is given: then, after each upload of a new version, the `record_id` of the pipeline's entry is set to the new version's id, read from Nipoppy's output. If there's no id (e.g. Nipoppy skipped an unchanged upload) or no entry, it says so and leaves the file. Otherwise the sync workflow updates it. After creating a new record, `publish` asks each community in `setup.yml`'s `communities`, then each in the pipeline's own `communities` (pipeline or `versions` entry), to include it, with `ZenodoAPI.request_community_inclusion`; new versions stay in their record's communities, so they aren't requested. Community ids are UUIDs (the `id` in `https://zenodo.org/api/communities/<name>`); a name is refused when `setup.yml` is read. The new record's id is read from Nipoppy's "successfully uploaded at …zenodo.`<id>`" message. If it can't be read or a request fails, `publish` exits 2 after the upload, and the outcome is "uploaded, but a community inclusion request failed". `nipoppy-pipeline-tools request-inclusion <pipeline | record id> --zenodo-token-file <file> [--community <id>]...` makes the same requests for an existing record. For a pipeline directory it uses the `record_id` of its entry in `zenodo_ids.json` (`--zenodo-ids`) and its communities as above; for a record id, the repo-wide communities. `--community` replaces the communities from `setup.yml`. It exits 2 on an unknown pipeline, an invalid community id, no communities, or a failed request. With `--changed-since <ref>` instead of a pipeline, `publish` takes every pipeline matched by `pipeline_globs` with files changed since the merge base with `<ref>` (as `check --changed-since`, but changes to the config directory don't select every pipeline). A pipeline with an entry in `zenodo_ids.json` is checked and uploaded as a new version of that concept; one without is skipped and listed as needing a new record. One pipeline failing (checks, upload or an error such as an invalid setup), or declining its upload at the prompt, doesn't stop the others. `--summary <path>` writes a Markdown list of each pipeline's outcome. The exit code is 2 if an upload or a pipeline failed with an error, else 1 if a pipeline's checks failed, else 0. `--zenodo-id`, `--new-record`, `--end-to-end-report` and `--report` need a single pipeline.

Exit codes: 0 all checks passed, 1 a check failed, 2 the checks couldn't run: usage, setup or internal error (missing pipeline or config directory, invalid config or YAML, pipeline outside the repo, no pipelines found, missing output directory, unsupported input, unexpected exception).

`--repo-root` sets where pipeline globs and the default config directory are resolved. PIPELINES, `--config-dir` and `--reference` given on the command line are resolved from the current directory.

`--changed-since REF` keeps only the selected pipelines with a file changed since the merge base of `REF` and the working tree (`git diff --merge-base REF`, so uncommitted changes count), with paths taken relative to `--repo-root`. Changes in the config directory (when it is inside the repo) are compared with the merge base as parsed YAML, so comments and formatting don't count. A changed entry under `pipelines` in `setup.yml` also keeps every pipeline of that name. Any other change to `setup.yml` except `communities`, a change to `policy.yml`, or to any other file there except `update_history.json`, keeps every pipeline. An unknown ref, a ref starting with `-` or a directory that isn't a git repo is a setup error (exit 2). If no pipeline changed, the command prints a note, still writes the report and Markdown (with no pipelines) and exits 0. `--reference` is checked before the filter.

The reference pipeline for the command-line diff is, in order: `--reference`, the `reference` in `setup.yml`, then the highest earlier version of the same pipeline among the repo's pipelines.

## Publication tier

The tier checks right before the upload, against `CheckContext.validated_report`, the report of the validation being published (`check --validated-report`; `publish` passes its own). Every check fails on missing or unreadable input; none is skipped, because the upload can't be undone.

| Check | Passes when |
| --- | --- |
| `publication/unchanged-files` | `bundle_files` of the pipeline equals the `files` map of the validated report for the same pipeline path |
| `publication/required-tiers` | every tier in `required_tiers` of `policy.yml` (default `static`, `simulation`; `end-to-end` is also allowed) has status PASSED in the validated report, or SKIPPED with `not_applicable`; any other skip, or a missing tier, doesn't count |
| `publication/latest-base` | the record id for the pipeline in `zenodo_ids.json` is the latest Zenodo version (`get_latest_version_id`); no entry means a new record; an unreachable Zenodo fails it |
| `publication/clean-tree` | the pipeline has no uncommitted or untracked files and HEAD is on the default branch; off with `--no-clean-tree-check` |

`CheckContext` has these fields for the tier: `validated_report`, `zenodo_ids_path`, `default_branch`, `require_clean_tree` and `zenodo` (client; default: an unauthenticated `ZenodoClient`).

### Publishing from a community repo

The reusable workflows (`validate.yml`, `e2e.yml`, `publish.yml`, `pull.yml`) install nipoppy-pipeline-tools from the commit they were called at (`job.workflow_sha`, with `job.workflow_repository` for the git URL; `e2e.yml` installs from `nipoppy/pipeline-tools`). Callers only pin the ref in `uses:`. The optional `pipeline-tools-version` input overrides it with a PyPI release or a full commit SHA. These `job` properties don't exist on GitHub Enterprise Server, where the input is needed.

`.github/workflows/publish.yml` (`workflow_call`) publishes pipelines to Zenodo. Without the `pipelines` input it must be called on `push` and runs `publish --changed-since` with the push's `before` commit (or `HEAD~1` for a new branch), writing the summary to the job summary, so only new versions of existing records are published. A first job, `select`, checks the inputs and, on push, lists the changed pipelines with an entry in `zenodo_ids.json`, the same way; the job that uploads, which runs in the environment and so waits for its approval, only runs if there are some, or if `pipelines` is given. With `pipelines` (separated by spaces or newlines), it runs `publish` on each one in turn, as a new version of its record in `zenodo_ids.json` or else as a new record, and fails if any of them failed; `zenodo-id` gives the record for a single pipeline. New records reach `zenodo_ids.json` through `pull.yml`. Inputs: `pipelines`, `zenodo-id`, `pipeline-tools-version`, `app-client-id` (optional); secret `zenodo-token` (read from the environment named by `environment`, default `zenodo-admin`), and optionally `token` or `app-private-key`. It calls `publish` with `--update-zenodo-ids`. With a GitHub token (`token`, or a GitHub App's `app-client-id` and `app-private-key`, as for `pull.yml`), it then commits a changed `zenodo_ids.json` to the branch `pipeline-tools-publish-<run id>-<attempt>` and opens a pull request with auto-merge (squash); this also runs after failed uploads, since other pipelines may have been uploaded. Without a token it leaves `zenodo_ids.json` to `pull.yml`. It runs only on the default branch, one run at a time per repo (never cancelled), with `contents: read`, and calls `publish --yes --no-clean-tree-check`. The report is uploaded as an artifact. It doesn't take an end-to-end report, so if `required_tiers` in `policy.yml` includes `end-to-end`, the publication tier fails there; such pipelines are published locally with `publish --end-to-end-report`.

## GitHub integration

- `action.yml` (composite action) installs `nipoppy-pipeline-tools` into its own virtual environment with the runner's `python3` (3.11 or later; a PyPI version, or a full commit SHA of the `repository` input, default `nipoppy/pipeline-tools`, plus an optional Nipoppy version), runs `check` with `--report` and `--markdown`, appends the Markdown to `$GITHUB_STEP_SUMMARY` and sets the outputs `exit-code`, `report-path` and `markdown-path`. Inputs reach the shell only through `env:`. The step fails when the CLI exits non-zero.
- `.github/workflows/validate.yml` (`workflow_call`) checks out the calling repo with full history and the action at the commit the workflow was called at, runs it with `--changed-since <PR base sha>` on pull requests (every pipeline on other events), uploads the JSON report and Markdown as an artifact, and posts or updates one PR comment (marked with `<!-- nipoppy-pipeline-tools -->`) only if the PR's head repo is the same repo. Fork PRs get the job summary only. The workflow needs `contents: read` and `pull-requests: write`; the caller must grant both.
- `.github/workflows/e2e.yml` (`workflow_call`; inputs `pipelines`, `ref`, `pipeline-tools-version`, `timeout-minutes`, `prefetch-timeout-minutes`, `pr-number`, `allow-forks`) refuses pull requests from forks unless `allow-forks` is true, then runs the end-to-end tier on the self-hosted runner, one job per pipeline (each with a timeout of `timeout-minutes` plus `prefetch-timeout-minutes`, see `infra/slurm/README.md`), and uploads each job's report and logs as an artifact. A `summary` job then downloads the reports and runs `render-report --title End-to-end --hide-tiers` with a link to the run (pipelines without a report are `--missing`), writes the result to the job summary and, with `pr-number`, posts or updates one PR comment (marked with `<!-- nipoppy-pipeline-tools-e2e -->`). The workflow needs `contents: read` and `pull-requests: write`; the caller must grant both.
- A second job in `validate.yml`, `upcoming-nipoppy-version` (input of the same name, default `main`; empty skips it), installs that Nipoppy and runs only the `compatibility` tier. It is report-only (`continue-on-error`), writes to the job summary and its own artifact, and doesn't post a PR comment. The action's `nipoppy-version` input accepts a release, `main` or a full commit SHA.

## Pulling from the mirror

`nipoppy-pipeline-tools pull` brings an authoring repo up to date with Zenodo through the mirror, without calling Zenodo. Options: `--repo-root`, `--mirror` (a local checkout or the base URL of its raw files; default: `main` of `nipoppy/pipeline-store-mirror` on GitHub), `--zenodo-ids` (default `<repo root>/zenodo_ids.json`), `--dry-run`, `--summary <path>` (Markdown for a PR body). Pipeline globs come from `setup.yml`. It exits 0 after the summary and 2 on errors.

- **Newer version on Zenodo** (later in the concept's `record_ids`): the pipeline's files are replaced with the mirror's `files/` of the latest version exactly (MD5-checked, extra files removed) and `record_id` is updated. Local edits to that pipeline are overwritten.
- **Newer version is a different pipeline:** each pipeline version is its own concept, so if the latest version's type, name or version differs from the pipeline's `config.json`, it is reported and nothing changes.
- **Removed or missing concept:** reported; files are untouched.
- **Local changes not published:** the pipeline's files differ from its recorded version and there is no newer one; reported, nothing changes.
- **Pipeline not in `zenodo_ids.json`:** added only if exactly one unclaimed concept has the same type, name and version and a version (not removed) with the same file MD5 map. The newest such version is recorded, and the pipeline is then updated like any other. Older versions' MD5s come from their mirrored `zenodo-record.json`.
- **Pipeline not linked:** a pipeline that isn't in `zenodo_ids.json` and isn't added is reported with the reason: no concept with its type, name and version; files that differ from every such concept (their ids are listed); several matching concepts; or files that can't be read. Nothing changes.

`.github/workflows/pull.yml` (`workflow_call`; inputs `pipeline-tools-version` (optional), `mirror`, `zenodo-ids`, `branch`, `app-client-id`; secrets `token` or `app-private-key`) runs the command and, if anything changed, force-pushes the branch (default `pipeline-tools-pull`), opens or updates one PR with the summary and enables auto-merge (`gh pr merge --auto --squash`). It authenticates with either `token`, a personal access token, or the caller's own GitHub App (`app-client-id` and `app-private-key`), whose token the workflow creates and which then also authors the commit. Either needs `contents: write` and `pull-requests: write`: a PR opened with `GITHUB_TOKEN` doesn't trigger the required checks, so it would never merge. The repo needs "Allow auto-merge" and required status checks on the default branch.

## Pipeline files

A pipeline is identified by the MD5 checksum of each of its files, by file name (`bundle_files`). This is what `nipoppy pipeline upload` compares and what Zenodo stores for every record file, so a pipeline can be matched against a record from its metadata alone, without downloading files. It covers every file, because upload sends every file. A pipeline with a subdirectory has no file map; `static/nipoppy/pipeline-layout` reports the subdirectory.

## Mirror layout

```text
records/<concept_id>/<record_id>/
    zenodo-record.json   # Zenodo's record JSON, without volatile fields (stats, links)
    files/               # the record's files, exactly as downloaded
index.json               # our own index of concepts and their latest versions
```

`zenodo-record.json` is the record as Zenodo's search API returns it (its default JSON format: `metadata.keywords`, `metadata.communities`, a flat `files` list with `md5:` checksums, `conceptrecid`, `doi`). `files/` is never modified, so its files match the record's MD5 checksums and it can be installed as-is. The record JSON is stored whole (creators, license, description and all), apart from fields that change without a new version, so the mirror is a complete backup and a sync only commits when a record changes.

## Zenodo ids in authoring repos

`zenodo_ids.json` maps concept ids to `{path, record_id}` and has a `schema_version`. It is written with sorted concept ids and the indentation the existing file uses (2 spaces for a new file), so a repo's JSON formatter can keep its own style. Reading refuses another major version. `index.json` in the mirror uses the same version check; its entries call the pipeline's `SCHEMA_VERSION` `config_schema_version`.

## End-to-end runtime on the VM

These are the interfaces between the VM setup (`infra/`) and the end-to-end tier. On a Slurm cluster (`infra/slurm/README.md`), the caches are read-write directories of the cluster account, `$PIPELINE_TOOLS_MOUNT_ROOT` points to them, and `$PIPELINE_TOOLS_CACHE_FETCH` only looks items up (`cache-fetch.sh --lookup-only`), because they were fetched before the job:

- **Read-only caches** under `/opt/pipeline-tools`: `licenses/`, `templateflow/`, `data/` (OpenNeuro datasets at `data/openneuro/<dataset_id>/<dataset_version>`) and `containers/` (`<sha256>.sif`, one per image digest). Constants `E2E_*` in `config.py`.
- **Filling the caches.** The job can't write the caches. The end-to-end tier asks for each item with the command in `$PIPELINE_TOOLS_CACHE_FETCH` and uses the path it prints: `… image docker://<repo>@sha256:<digest>`, `… openneuro <dataset_id> <dataset_version> <participant_id> [<session_id>]`, `… templateflow <template>`. It calls it even when the item is already cached, because the call also marks the item as recently used for cache pruning.
- **Work directory.** With one pipeline, `check --work-dir <dir>` uses `<dir>` itself; the end-to-end runs always have one. With several, each gets its own directory, named after its path in the repo with `/` replaced by `_`, e.g. `<dir>/pipelines_processing_mriqc-24.0.2/`. `<work-dir>` below means that directory.
- **Logs** go under `<work-dir>/logs/`; the VM collects them and the study's Nipoppy logs (`study/logs/`) as artifacts, at the same paths; the pipelines' own logs in the derivatives aren't collected. `StepRun.log_path` is relative to the work directory.
- Pipeline containers run without network, like on most HPC compute nodes, so everything a pipeline downloads at runtime must come from the caches. The VM keeps a copy of every TemplateFlow template (about 12 GB), refreshed weekly.
- OpenNeuro datasets keep their full file tree, so the full-dataset simulation sees every participant and session. Imaging files are real only for the participant (and session) being tested; for everyone else they are empty placeholders. Text files (JSON sidecars, TSVs, top-level files) are real everywhere, so metadata can be parsed. Participants fetched for earlier runs keep their real files.

## End-to-end tier

Preconditions, each a `SkipTier`: `$PIPELINE_TOOLS_CACHE_FETCH` is set; the pipeline has an `e2e` setup; it is a processing pipeline; `--work-dir` is given; the image digest is known. The digest comes from the `e2e-inputs` file in `$PIPELINE_TOOLS_E2E_INPUTS` if that is set (the tier skips a pipeline that isn't in it, with the file's reason). Otherwise it is the simulation tier's `image_digest`, else it is resolved from the image tag with the simulation tier's registry helper. The runner has already refused the tier unless the static safety checks ran and none failed.

The tier fetches the image (`image docker://<repo>@sha256:<digest>`) and the dataset (`openneuro ...`), builds a study, then runs everything once, on the first check; each check reads the outcome. While it runs, it prints one progress line per stage to stderr, starting with `[end-to-end] <name> <version>:`: the image digest, fetching, creating the study, each step's simulation and real run (with exit code, runtime and peak memory) and tracker status, and why it stopped, if it did. The workflow log shows these lines as they come, also from a Slurm job.

- **Study** at `<work-dir>/study/`, made with Nipoppy's `InitWorkflow` and `PipelineInstallWorkflow` (pipeline from its local directory, pipeline variables from `setup.yml`). The study's `bids` directory is a symlink to the read-only dataset root (`InitWorkflow(bids_source=..., mode="symlink")`), so nothing is copied and Nipoppy never writes to it; the manifest is built from the dataset's participants and sessions. The study's `containers` directory is its own: `nipoppy init` runs with `NIPOPPY_CONTAINER_STORE` set to empty, so neither that variable nor a `.env` file links it to a shared store. The cached SIF is symlinked where the pipeline's `CONTAINER_INFO.FILE` points once `[[NIPOPPY_DPATH_CONTAINERS]]`, `[[PIPELINE_NAME]]` and `[[PIPELINE_VERSION]]` are filled in, e.g. `containers/mriqc_24.0.2.sif`, and the installed `config.json` is left as written. If `CONTAINER_INFO.FILE` isn't set, uses other placeholders, or points outside the study's `containers` directory, it is replaced by the cached SIF's path in the study's installed `config.json` instead, and a progress line says so (the local pipeline is untouched either way).
- **Phase 1, `end-to-end/simulate-all`:** `nipoppy process --simulate` for each step, no participant filter and no overrides; every step must exit 0. If one fails, nothing runs for real and the other checks are skipped.
- **Phase 2, `end-to-end/run`:** `nipoppy process` for the configured participant and session, one subprocess per step, in order, with that step's overrides merged. Each runs with the step's `timeout_minutes` (else `e2e_defaults.timeout_minutes`); on timeout the process group gets SIGTERM, then SIGKILL after 30 s, and the step is recorded with `exit_code` 124 and `timed_out`. Output goes to `<work-dir>/logs/<step>.log` (`simulate-<step>.log` and `tracker-<step>.log` for the others). Trailing whitespace is removed from each line. The log files that Nipoppy itself wrote or changed during the command, under the study's `logs/`, are copied next to it, into `nipoppy-<step>/` and `nipoppy-simulate-<step>/`, with the folders they all share left out. The tracker writes no log file of its own. `StepRun.peak_memory_mb` is the child's `ru_maxrss` from `wait4`.
- **`end-to-end/tracker`:** `nipoppy track-processing` for each step that has a tracker config, for the same participant and session; the status in the processing status table must be `SUCCESS`.
- **Log excerpts:** for each simulation or run that fails, the tier result's `log_excerpts` maps the log's path to its last 60 lines (each cut at 500 characters). The log is Nipoppy's own log of the step, or the captured output if Nipoppy wrote none. The Markdown summary shows each one in a collapsed block.
- **`end-to-end/log-placeholders`:** no `[[NAME]]` (identifier between double brackets) in any log under the pipeline's log directory. Nipoppy runs with a very wide console so that lines aren't wrapped, and without its "Unable to replace" warning, which quotes the whole config before substitution (`PYTHONWARNINGS`); a placeholder left in a command still shows in the logs.
- **`end-to-end/runtime`** (warning): each step's runtime against `TIME` (Slurm syntax) of that step's `HPC_CONFIG_FILE`, since an HPC job is one step. Skipped if no step has one.
- **`end-to-end/outputs`** (info): files in the pipeline's output directory that no tracker path (templated for the participant and session) covers; listed in `untracked_outputs`.
- **Output files:** after the real run, `output_dir` is the pipeline's output directory relative to the study (`derivatives/<name>/<version>/output`), and `output_files` lists every file and symlink in it, relative to it. The Markdown summary shows them as a collapsed tree, cut at 300 lines.

`StepRun` has `exit_code`, `runtime_seconds`, `peak_memory_mb`, `log_path`, `timed_out` and `invocation_overrides`.

## Reuse of Nipoppy

- Pipelines are read with Nipoppy's `load_json`, `DatasetLayout.fname_pipeline_config` and `PipelineTypeEnum`.
- The `static/nipoppy/*` checks wrap Nipoppy's own validation (`nipoppy.pipeline_validation.check_pipeline_bundle` and the functions it calls). They must not reimplement it. If reporting the five checks separately needs Nipoppy's validation split into public functions, that change is made in Nipoppy.
- All Zenodo access goes through `ZenodoAPI` (see above).

## New pipeline versions

`update_history.json` in the config directory lists, per pipeline name, the versions that `draft-config` has drafted, without the `v` prefix their tags may have. It has a `schema_version` (1.0), is written with sorted pipelines and versions, and reading refuses another major version or a string that isn't a version. Its newest version of a pipeline is the reference: the one pipeline directory of that name whose `VERSION` equals it (compared as versions, so `v1.0` matches `1.0`). The new version's directory is a sibling of the reference's, named `<name>-<version>`.

`detect-versions` reads the `updates` entry of each pipeline in `setup.yml` (`github_repo`, `version_source` of `releases` or `tags`, `docker_image` without a tag, `source_code_directory`, and either `parser_type` and `parser_location` as `MODULE:ATTRIBUTE`, or `steps`, which maps step names to their own `parser_type` and `parser_location`) and lists the repo's releases or tags with `gh api`. Names that aren't versions and pre-releases are ignored. It prints, or appends to `--github-output` as `matrix=<JSON>`, one entry per new version with `name`, `tag` (the release or tag name), `version` (the tag without a `v` prefix, as used for the directory, the image tag and the history), `reference_version`, `pipeline_type`, `reference_dir` and `output_dir` (relative to the repo root), `descriptors` and the other `updates` fields. `descriptors` has one entry per descriptor file of the reference config's steps: `descriptor_file`, `prog_name` (the reference descriptor's `name`), `parser_type` and `parser_location`. Steps that share a descriptor file must share a parser, top-level parser settings only fit a reference with one descriptor file, and `steps` must give a parser for every step with a descriptor and name no other step. With `--github-output`, `descriptor-matrix=<JSON>` has one entry per descriptor of each version, with the version's `name`, `tag`, `version`, `github_repo` and `docker_image`. A version whose output directory exists, or with an open pull request from `<--pr-branch-prefix><name>-<version>`, is left out with a warning. A pipeline with `updates` but no usable history or invalid parser settings, and a failing `gh`, exit 2.

`draft-config NAME VERSION` takes one `--descriptor FILE=PATH` per descriptor file of the reference config (`FILE=` can be left out if there is one). It converts each from schema `0.5+styx` to 0.5 if needed, validates it with `bosh` and runs `nipoppy pipeline create` with it. The starting config has the steps of the reference config: each is the step created from its own descriptor, with the reference step's `NAME` and the base names of its files, keeping the created files' extensions; the rest of `config.json` comes from the descriptor whose `name` is the pipeline's. It diffs `source_code_directory` of `--pipeline-repo` between the tags of the reference version and VERSION, leaving out test files. A tag named exactly as the version comes first, then any tag of the same version, such as `v1.0` for 1.0. It copies the starting files to the output directory and curates them there with the LLM, then runs the static and simulation tiers on them in process, against the reference, with the repo's settings; the LLM gets up to `--max-retries` rounds to fix the files those tiers report. VERSION is added to `update_history.json` if the output directory exists when it stops, whatever the outcome. The PR description lists, under "Changes to check", one line per curated file (`config.json` and the curated step files) with the reference entries it leaves out, naming a new key with the same value if there is exactly one, the number of entries removed from lists of plain values, and the values whose JSON type changed. These don't fail the run. The diffs of those files are expanded; the other diffs are collapsed. It exits 0 if the curated files pass, 1 if curation failed or the files still have issues (the files and the PR description are kept), and 2 on invalid input.

`pipeline_updates/probe_parser.py` is run by the workflow with the pipeline's own Python, so it only uses the standard library. It exits 0 if `MODULE:ATTRIBUTE` imports, 1 if the import fails in a dependency, 2 on usage errors and 3 if the module (or a parent package) or the attribute doesn't exist.

## Package layout

Each tier is a subpackage of `tiers/`; its `__init__.py` registers the tier's checks (by importing the package's other modules) and sets `COMPLETE`.

All five tiers, `Report.to_markdown` and the `publish` command are implemented.

## Compatibility tier

Report only: findings are INFO and the tier never changes the exit code.

- `compatibility/nipoppy-warnings` runs the installed Nipoppy's pipeline validation in-process: a strict pass with Python warnings turned into errors (during validation only, not while importing packages), plus a non-strict pass that collects Python and log warnings. Every error and warning is reported, prefixed with the Nipoppy version. With the released Nipoppy it shows current deprecations; to check against an upcoming Nipoppy, run the tier in an environment where that Nipoppy is installed. `validate.yml` does this as a separate, report-only job (see GitHub integration).
- `compatibility/deprecated-fields` reads `deprecations.yml` in `tiers/compatibility/`: a list of rules `{kind: config_field | file | schema_version, name, removed_in, message}`. `config_field` matches a key of `config.json` (top level or in a step), `file` a file name in the pipeline, `schema_version` the `SCHEMA_VERSION` value. One finding per hit; the subject is `name`. The file has no rules yet: Nipoppy's only deprecated fields (`DATASET_NAME`, `VISIT_IDS`, `SESSION_IDS`) are in the study config, not in pipelines.
