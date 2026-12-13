# pipeline-tools

Tools for repos of [Nipoppy](https://nipoppy.readthedocs.io) pipeline configs.

## Installation

```console
pip install nipoppy-pipeline-tools
```

This installs the `nipoppy-pipeline-tools` command.

## Commands

Run each with `--help` for every option.

### `check`: validate a pipeline

```console
nipoppy-pipeline-tools check                       # every pipeline in the repo
nipoppy-pipeline-tools check pipelines/processing/mriqc-24.0.2 --report report.json
nipoppy-pipeline-tools check --changed-since origin/main
```

The checks are grouped in tiers, which always run in this order:

| Tier | Description | Where it runs |
| --- | --- | --- |
| `static` | Checks the pipeline configuration files | Anywhere |
| `simulation` | Simulates components of a pipeline run, without actually launching it | Anywhere, with network access |
| `end-to-end` | Runs the pipeline on one participant of an OpenNeuro dataset and checks the tracker result | A self-hosted GitHub Actions runner (see [`infra/`](infra/README.md)) |
| `publication` | Runs sanity checks before a Zenodo upload | Run by `publish` |
| `compatibility` | Informs if checks will fail on another (e.g. dev) version of Nipoppy | Anywhere |

The default is `--tiers static,simulation`.
`--report` writes a JSON report and `--markdown` a Markdown summary.

| Exit code | Meaning |
| --- | --- |
| 0 | All checks passed. The report may still list warnings |
| 1 | At least one check failed |
| 2 | The checks couldn't run: invalid options or configuration, or an internal error |

### `publish`: upload a pipeline to Zenodo

```console
nipoppy-pipeline-tools publish pipelines/processing/mriqc-24.0.2 --zenodo-token-file <ZENODO_TOKEN_FILE>
nipoppy-pipeline-tools publish pipelines/processing/mriqc-24.0.2 --zenodo-token-file <ZENODO_TOKEN_FILE> --zenodo-id <ZENODO_ID>
```

Runs the static, simulation and publication tiers, asks for confirmation, then uploads with `nipoppy pipeline upload`.
Nothing is uploaded if any check fails.
If the pipeline is listed in `zenodo_ids.json`, a new version of its record will be created.
Otherwise, `--zenodo-id` gives the record to create a new version of; without it, a new record will be created.
A `--zenodo-id` that doesn't match the pipeline's entry in `zenodo_ids.json` is refused.
Without a Zenodo id, publishing is refused if the [mirror](#pull-update-pipelines-from-zenodo) shows that Zenodo already has this pipeline version; `--new-record` creates a separate record anyway.
If `--community` is passed, or the pipeline's entry in `setup.yml` has `nipoppy_community: true`, Nipoppy also asks the Nipoppy Zenodo community to include the upload (`nipoppy pipeline upload --community`), for new records and new versions alike.
For a new record, an inclusion request is also made for each community listed under `communities` in `setup.yml`, by community id: the repo-wide list, plus the list under the pipeline's own entry.
For a pipeline that is already published, `nipoppy-pipeline-tools request-inclusion <PIPELINE> --zenodo-token-file <ZENODO_TOKEN_FILE>` makes the same requests for its record in `zenodo_ids.json`, plus the Nipoppy community's with `nipoppy_community`; `--community <ID>` asks other communities instead.

```console
nipoppy-pipeline-tools publish --changed-since <GIT_REF> --zenodo-token-file <ZENODO_TOKEN_FILE>
```

With `--changed-since`, every pipeline with files changed since the git ref is checked and uploaded in turn, as a new version of its record in `zenodo_ids.json`.
Changed pipelines that aren't in `zenodo_ids.json` are listed and skipped, since they need a new record.
`publish.yml` uses this to publish what a merged pull request changed.

### `pull`: update pipelines from Zenodo

```console
nipoppy-pipeline-tools pull --dry-run
```

Synchronizes a pipeline's files with the version on [pipeline-store-mirror](https://github.com/nipoppy/pipeline-store-mirror).
This uses the `zenodo_ids.json` file at the repo root, which records which Zenodo concept ID and record ID is associated with each pipeline.
The Zenodo concept ID is the ID shared by all versions of a record.

If a pipeline's record has been updated on Zenodo (e.g. by a community admin), its files are updated and its `record_id` field in `zenodo_ids.json` is updated.

```json
{
  "schema_version": "1.0",
  "concepts": {
    "<concept id>": {"path": "pipelines/processing/mriqc-24.0.2", "record_id": "<record id>"}
  }
}
```

A pipeline missing from `zenodo_ids.json` is added if its files match a Zenodo record of the same pipeline version.
Otherwise, the summary lists it with the reason, e.g. the concept IDs whose files differ.

### `detect-versions` and `draft-config`: draft new pipeline versions

```console
nipoppy-pipeline-tools detect-versions --pr-branch-prefix bot/draft-
nipoppy-pipeline-tools draft-config fmriprep 25.2.6 --descriptor descriptor.json=new-descriptor.json --pipeline-repo ../fmriprep
```

`detect-versions` lists the new upstream versions of the pipelines that have `updates` settings in `setup.yml`.
A new version is a GitHub release or tag, not a pre-release, that is newer than the pipeline's latest version in `update_history.json`.
It needs the `gh` command, logged in.

`draft-config` writes the config files of one new version next to the latest one, which is its reference.
Nipoppy generates starting files from the new version's Boutiques descriptors, arranged in the steps of the reference.
An LLM then curates them, following the reference files and a summary of the changes to the pipeline's source code.
Other files of the reference, such as its README, are copied unchanged.
The curated files are checked with the static and simulation tiers, and the LLM is asked to fix what fails.
`--pr-description` writes a Markdown summary of the run for a pull request.
The LLM is any OpenAI-compatible chat completions API, set with the `LLM_API_KEY`, `LLM_MODEL` and `LLM_BASE_URL` environment variables.

Once curation has started, `draft-config` adds the version to `update_history.json`, even if curation fails.
The next run then starts from it, and the draft pull request can be fixed by hand.

`update_history.json` is in `.nipoppy-pipeline-tools/` and is only written by `draft-config`:

```json
{
  "schema_version": "1.0",
  "pipelines": {
    "fmriprep": ["20.2.7", "23.1.3", "24.1.1", "25.2.5"]
  }
}
```

A pipeline needs at least one version in it, with a pipeline directory in the repo, before new versions can be drafted.

## Configuration

Configuration is possible via two optional configuration files.
They are expected in `.nipoppy-pipeline-tools/` at the repo root.
See example files in [`examples/.nipoppy-pipeline-tools/`](examples/.nipoppy-pipeline-tools/).

- **`policy.yml`** decides what passes: allowed image registries, severity changes for convention checks, safety exemptions, and the tiers required before publishing.
- **`setup.yml`** holds what the checks need to run: where the pipelines are, pipeline variable values, the end-to-end test data per pipeline, and `mirror_path`, a checkout of the pipeline store mirror where the simulation tier finds the processing pipelines that extraction pipelines depend on.
  A pipeline's `updates` entry says where `detect-versions` and `draft-config` find its new versions, and which command-line parser each descriptor is generated from.
  If the pipeline's steps use different descriptors, give each step's parser under `steps`.

`update_history.json`, next to them, lists the pipeline versions that `draft-config` has drafted (see above).

### Check IDs

Each ID starts with its tier.
Static IDs also name a category: `static/nipoppy/*` for Nipoppy's own validation, `static/convention/*` for style rules and `static/safety/*` for safety rules.
Use these IDs in `policy.yml`.
The severity of `static/convention/*` checks can be changed in `severity_overrides`.
A `static/safety/*` error can only be bypassed by an `exemptions` entry for one pipeline and one exact value.
`static/nipoppy/*` errors always fail.

| Tier | Check ID | Default severity | Reports |
| --- | --- | --- | --- |
| static | `static/nipoppy/config` | error | `config.json` is invalid or has no `SCHEMA_VERSION` |
| static | `static/nipoppy/descriptor` | error | A descriptor fails `bosh validate` or contains `[[...]]` |
| static | `static/nipoppy/invocation` | error | An invocation doesn't match its descriptor |
| static | `static/nipoppy/step-files` | error | An hpc, tracker or PyBIDS ignore file doesn't parse |
| static | `static/nipoppy/pipeline-layout` | error | A referenced file is missing, or the pipeline directory has subdirectories |
| static | `static/convention/legacy-placeholders` | warning | Old `[[NIPOPPY_CONTAINER_COMMAND]]` or `[[NIPOPPY_FPATH_CONTAINER]]` placeholders |
| static | `static/convention/command-start` | warning | A command line that starts with `[` instead of the executable; pipelines in `script_pipelines` must start with `python [SCRIPT_PATH]` |
| static | `static/convention/no-default-values` | warning | `default-value` on a descriptor input |
| static | `static/convention/no-custom-nipoppy` | warning | `custom.nipoppy` in a descriptor |
| static | `static/convention/no-bind-flag` | warning | `--bind` in `config.json` instead of `BIND_PATHS` |
| static | `static/convention/update-status` | warning | A bidsification pipeline without exactly one `UPDATE_STATUS` step |
| static | `static/convention/script-exists` | warning | An extraction pipeline whose `script_path` doesn't exist |
| static | `static/convention/own-paths-exist` | error | A `[[NIPOPPY_DPATH_PIPELINES]]` path to a file of the pipeline that isn't in its directory, e.g. a BIDS filter in an invocation |
| static | `static/convention/unreferenced-files` | warning | Files in the pipeline directory that `config.json` doesn't use |
| static | `static/safety/image-registry` | error | A container image outside `registry_allowlist` |
| static | `static/safety/shell-characters` | error | Shell characters such as `;`, `\|` or `$(` in a command line or invocation |
| static | `static/safety/mount-paths` | error | A bind path or environment variable outside the study's `[[NIPOPPY_*]]` directories and the pipeline's declared variables |
| simulation | `simulation/nipoppy-placeholders` | error | `[[NIPOPPY_*]]` left in a rendered command |
| simulation | `simulation/variables` | error | A pipeline `[[VARIABLE]]` without a value in `setup.yml` |
| simulation | `simulation/runs` | error | A step fails to simulate |
| simulation | `simulation/image-digest` | error | The image tag doesn't exist in its registry |
| simulation | `simulation/command-diff` | info | The rendered command lines and their differences from the reference version |
| end-to-end | `end-to-end/simulate-all` | error | `--simulate` on the whole dataset fails |
| end-to-end | `end-to-end/run` | error | The run on one participant fails |
| end-to-end | `end-to-end/tracker` | error | The tracker doesn't report SUCCESS |
| end-to-end | `end-to-end/log-placeholders` | error | `[[...]]` left in the logs |
| end-to-end | `end-to-end/runtime` | warning | The run took longer than the TIME in `hpc.json` |
| end-to-end | `end-to-end/outputs` | info | Outputs the tracker doesn't cover, differences from the reference version's outputs, runtime and memory |
| publication | `publication/unchanged-files` | error | Files changed since the validation report |
| publication | `publication/required-tiers` | error | A tier in `required_tiers` didn't pass |
| publication | `publication/latest-base` | error | The pipeline's record in `zenodo_ids.json` isn't the latest version on Zenodo |
| publication | `publication/clean-tree` | error | Not on the default branch, or uncommitted changes in the pipeline directory |
| compatibility | `compatibility/nipoppy-warnings` | info | Nipoppy validation errors and warnings with the installed Nipoppy |
| compatibility | `compatibility/deprecated-fields` | info | Fields deprecated in a Nipoppy version |

## GitHub

Each workflow file starts with a comment that shows how to call it.

| File | What it does |
| --- | --- |
| [`action.yml`](action.yml) | Composite action: installs the tools and runs `check` |
| [`validate.yml`](.github/workflows/validate.yml) | Reusable workflow: when triggered by pull requests, checks changed pipelines and comments the result on the pull request. Otherwise, checks all pipelines. |
| [`e2e.yml`](.github/workflows/e2e.yml) | Reusable workflow: runs the end-to-end tier on the self-hosted runner and posts the results to the job summary and, optionally, a PR comment |
| [`publish.yml`](.github/workflows/publish.yml) | Reusable workflow: publishes new versions of the existing records that a push changed, or the given pipelines, as new records if needed |
| [`pull.yml`](.github/workflows/pull.yml) | Reusable workflow: runs `pull` and opens a pull request that merges itself once the repo's checks pass |
| [`add_new_versions.yml`](.github/workflows/add_new_versions.yml) | Reusable workflow: runs `detect-versions`, then generates each descriptor of each new version (installing the pipeline in the newest Python that works), runs `draft-config` per version, runs the repo's pre-commit hooks on the drafted files and opens a draft pull request; its output `pull-requests` lists them |
| [`runner-heartbeat.yml`](.github/workflows/runner-heartbeat.yml) | Weekly check that the self-hosted runner is online |

## Development

```console
uv sync --group dev
prek install
uv run pytest
```

`src/nipoppy_pipeline_tools/data/substitutions_reference.json` describes Nipoppy's `[[...]]` substitutions for the LLM.
To update it from Nipoppy's documentation, run `uv run python scripts/generate_substitutions_reference.py`.

[`docs/contracts.md`](docs/contracts.md) describes the interfaces and file formats the code is built on.
