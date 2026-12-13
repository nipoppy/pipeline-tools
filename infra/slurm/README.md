# End-to-end jobs on a Slurm cluster

With `E2E_BACKEND=slurm` in `/etc/pipeline-tools/host.conf`, the end-to-end runner VM doesn't run pipelines itself. It sends each job to an Alliance cluster, where the job runs as a Slurm job on a compute node. The VM stays the GitHub runner: the workflow, the runners and the hooks are unchanged. The host lock is taken shared, so each runner on the VM can have a job on the cluster at once (see Several runners in [`../README.md`](../README.md#several-runners)).

```text
GitHub ─► runner on the VM ─ssh (restricted key)─► robot node: wrapper.sh ─sbatch─► compute node (offline)
              ▲                                       │ prefetch (internet)
              └──────── report and logs (tar on stdout) ◄┘
```

| File | Where | What |
| --- | --- | --- |
| `wrapper.sh` | cluster | The SSH key's forced command: the only actions the VM can run |
| `prefetch.sh` | cluster | Installs the pinned pipeline-tools and fetches the job's inputs (robot node, internet) |
| `job.sh` | cluster | The Slurm job: runs the tier offline |
| `prune-cache.sh` | cluster | Deletes the least recently used cache entries, after each prefetch |
| `common.sh`, `cluster.conf.example` | cluster | Settings |
| `install.sh` | cluster | Installs or updates all of the above |
| `../scripts/cache-fetch.sh`, `../scripts/lib.sh` | both | The same cache script, defaults, helpers, validators and job environment as on the VM |
| `../scripts/slurm-submit.sh` | VM | Called by `submit.sh`: drives the actions over SSH |

## Wrapper actions

The robot node SSH key runs `wrapper.sh` whatever the VM asks for. The wrapper reads `$SSH_ORIGINAL_COMMAND` and accepts only these actions. Anything else exits 2.

| Action | stdin | stdout | Does |
| --- | --- | --- | --- |
| `stage --pipeline-tools SPEC --timeout-minutes N -- PIPELINE` | tar with `repo/` and optionally `config/` | the job id | Validates the arguments as `submit.sh` does and unpacks the tar (at most `MAX_INPUT_MB`) into a new job directory. Deletes job directories older than `JOB_MAX_AGE_DAYS` |
| `prefetch JOB` | | | Runs `prefetch.sh` (progress on stderr) |
| `submit JOB` | | the Slurm job id | Submits `job.sh` with the resources from the steps' `hpc.json`, else `setup.yml`, capped |
| `status JOB` | | one line | `staged`, `prefetched`, `active <Slurm state>`, `done <exit code>` or `ended <Slurm state>` (the job ended without writing an exit code, e.g. `TIMEOUT`) |
| `status none` | | `none` | Connection check (heartbeat) |
| `log JOB OFFSET` | | the job's output | `out/slurm.log` from byte `OFFSET` on, at most 1 MB per call |
| `cancel JOB` | | | `scancel` if submitted, else deletes the job directory |
| `results JOB` | | tar of the job's `out/` | Keeps the job directory, with the full Nipoppy study under `work/`, for `JOB_MAX_AGE_DAYS` (default 30) |

`JOB` must be a job id as `stage` prints it, `job-<YYYYMMDD_HHMM>-<label>-<10 letters or digits>` (see below), and a directory that `stage` made. The wrapper never runs a command or script that the VM sends. The job script is the wrapper's own `job.sh`, and its arguments are validated values. The Slurm resources come from the `e2e-inputs` output, as whole numbers: exactly the steps' `hpc.json`, with `setup.yml` for what it doesn't set. `prefetch` logs them and where they came from. They are cut to `MAX_MEM_MB`, `MAX_CPUS`, `MAX_TIME_MINUTES` and to the job's `--timeout-minutes`. Each action is logged with the caller's address and exit code in `wrapper.log`, next to the jobs directory.

## Job directory

`JOBS_ROOT/<job id>/` (on `/scratch`). The job id is the start time in the cluster's local time, like every time the scripts write, the pipeline's directory name and a random string, e.g. `job-20261207_1030-mriqc-24.0.2-Gwr7FKdrqZ`; the Slurm job's name is `JOB_NAME_PREFIX` plus the job id.

| Path | Written by | What |
| --- | --- | --- |
| `.staged`, `spec`, `minutes`, `pipeline` | stage | Validated arguments |
| `input/repo`, `input/config` | stage | The checkout and the config directory |
| `venv/` | prefetch | The pinned pipeline-tools |
| `inputs.json` | prefetch | `nipoppy-pipeline-tools e2e-inputs` output: digests, cache-fetch arguments, resources (see `docs/contracts.md`) |
| `pipeline-tools-installed` | prefetch | the installed pipeline-tools: the release, or the full SHA of the commit |
| `resources` | prefetch | `MEM_MB CPUS TIME_MINUTES` from `inputs.json` |
| `prefetched` | wrapper | Prefetch succeeded |
| `slurm-job-id` | submit | |
| `out/` | job | `report.json`, `logs/`, `run-info.txt`, `inputs.json`; Slurm writes `slurm.log` |
| `exit-code` | job | The CLI's exit code, written last (124: timed out, 143: killed) |
| `work/` | job | The tool's work directory: the Nipoppy study in `study/`, the step logs in `logs/`. The step logs and the study's Nipoppy logs (`study/logs/`) are copied to `out/` at the same paths |
| `home/`, `tmp/`, `cache/` | job | Scratch, not sent back |

The directory stays after `results`, so the full study can be inspected on the cluster. The next `stage` deletes job directories older than `JOB_MAX_AGE_DAYS` (default 30).

## Prefetch

`prefetch.sh` runs on the robot node, which has internet access:

1. Installs the pinned pipeline-tools into `venv/` with uv, as `run-e2e.sh` does on the VM. A commit must be on a branch or tag of `nipoppy/pipeline-tools`.
2. Runs `nipoppy-pipeline-tools e2e-inputs` on the staged repo, which resolves each image tag to a digest.
3. Fetches every item into the cache with `cache-fetch.sh`. Images and OpenNeuro file trees are downloaded without the cache lock, so several jobs can fetch at once; the lock is taken to move them into place and for everything written in place (OpenNeuro participants, TemplateFlow). On the first run it also fetches every TemplateFlow template (about 15 GB). Afterwards it doesn't, so refresh it by hand with `cache-fetch.sh templateflow-all`.
4. Prunes the cache (see Cache).

The job then reads the digests from `inputs.json` (`$PIPELINE_TOOLS_E2E_INPUTS`), so it uses the images that were fetched.

## Job

`job.sh` runs on a compute node, without internet. It loads `MODULES`, then runs `nipoppy-pipeline-tools check --tiers end-to-end` as `run-e2e.sh` does on the VM, with:

- the same environment as on the VM (`set_run_env` in `lib.sh`), with its `APPTAINER_*` variables: no host environment, no home, no network;
- `APPTAINERENV_TEMPLATEFLOW_AUTOUPDATE=0`, so TemplateFlow doesn't try to write the cache;
- `PIPELINE_TOOLS_CACHE_FETCH="cache-fetch.sh --lookup-only"`, which prints a cached path or fails, and never downloads;
- `PIPELINE_TOOLS_MOUNT_ROOT=$CACHE_ROOT`, so the `/opt/pipeline-tools/...` variables in `setup.yml` point to the cache;
- a timeout shorter than the Slurm time limit, so the logs and `run-info.txt` are still written: 10 minutes shorter, or half the limit plus one minute for a limit of 20 minutes or less.

## Masked paths

What leaves the cluster is masked, so that the workflow log, the uploaded results and the pull request comment don't show the cluster's paths or account:

- `job.sh` passes its output through a filter, so `slurm.log`, which `log` streams to the workflow log, is masked as it is written. The wrapper masks its own progress messages (stderr) the same way.
- `results` sends a masked copy of the job's `out/`: every file in it, including `report.json` and the copied logs, is masked, also those with a stray null byte.

`JOBS_ROOT` becomes `<jobs_dir>`, `CACHE_ROOT` `<cache_dir>` (both as set in `cluster.conf` and resolved), `$SCRATCH` `<scratch_dir>`, `$HOME` `<home_dir>`, and then the whole words `SLURM_ACCOUNT` `<account>` and the user name `<user>`. `MASK_EXTRA` in `cluster.conf` adds other `VALUE=PLACEHOLDER` pairs. The job directory keeps the real paths, including the study's logs, for debugging on the cluster. Lines that Slurm itself writes to `slurm.log`, such as `slurmstepd` errors, aren't masked.

## Cache

`CACHE_ROOT` (on `/project`) has the same layout as on the VM: `containers/<sha256>.sif`, `data/openneuro/<id>/<version>`, `templateflow/` and `licenses/freesurfer.txt`. After each prefetch, `prune-cache.sh` deletes the least recently used images and datasets until each is under `CONTAINERS_MAX_GB` and `DATA_MAX_GB`, as the VM's nightly prune does:

- It never deletes what the current job just fetched.
- It skips the run while any `JOB_NAME_PREFIX` Slurm job of the account is queued or running.
- TemplateFlow and licenses are never pruned.

Run it by hand to prune now. The limits count bytes, not files: watch the `/project` file-count quota too (`diskusage_report`).

## VM side

`submit.sh` takes the host lock shared, then runs `slurm-submit.sh`, which:

1. pipes the input tar to `stage`;
2. runs `prefetch` and `submit`;
3. polls `status` every `SLURM_POLL_SECONDS`, and prints the job's new output (`log`) to the workflow log;
4. pipes `results` into the output directory.

The exit code is the one in `done`. `ended TIMEOUT` and the workflow's deadlines give 124, and other states give 2. `stage` and `prefetch` have their own deadline, `--prefetch-timeout-minutes` (the workflow's `prefetch-timeout-minutes`). `--timeout-minutes` starts after them and covers `submit`, the Slurm queue and the run. A new image takes hours to build on the robot node (it unpacks onto `/project`), and is built only once, so this keeps it out of the test's time. When a deadline passes or the workflow is cancelled, it runs `cancel` and then `results`.

The key is `/etc/pipeline-tools/ssh/id_ed25519-cc_robot`, owned by root, group `e2e-runners`, mode 0640. The job user can't read it. It isn't in the runner user's home, because the job hook deletes that home before each job. ssh uses only `/etc/pipeline-tools/ssh/known_hosts`, with strict host key checking.

## Setting up

1. **On the cluster** (login node, as the account the jobs run as):

   ```console
   git clone --branch <tag> https://github.com/nipoppy/pipeline-tools.git
   pipeline-tools/infra/slurm/install.sh --dest <install dir> \
     --freesurfer-license /path/to/license.txt --templateflow
   ```

   `<install dir>` must be an absolute path on a file system that both the robot node and the compute nodes see, e.g. under `/home` or `/project`. Don't use `/scratch`, whose files are purged. The SSH key's `command=` names this path, so moving it means registering the key again.

   The first run creates `<install dir>/cluster.conf` and stops: set `CACHE_ROOT`, `JOBS_ROOT` and `SLURM_ACCOUNT` there, which have no default, check the modules and limits, then run `install.sh` again. Check `registry-allowlist` too. Re-run `install.sh` to update. It keeps both files.
2. **On the VM**, as root:

   ```console
   ssh-keygen -t ed25519 -N '' -C e2e-runner -f /etc/pipeline-tools/ssh/id_ed25519-cc_robot
   chgrp e2e-runners /etc/pipeline-tools/ssh/id_ed25519-cc_robot
   chmod 0640 /etc/pipeline-tools/ssh/id_ed25519-cc_robot
   ```

   Find the address the cluster sees: `ssh <user>@<cluster login node> 'echo $SSH_CONNECTION'` (first field).
3. **In the CCDB**, add the public key with:

   ```text
   restrict,from="<that address>",command="<install dir>/wrapper.sh" ssh-ed25519 AAAA... e2e-runner
   ```

4. **On the VM**, as root:
   - add the robot node's host key to `/etc/pipeline-tools/ssh/known_hosts` (`ssh-keyscan <robot node>`, then compare the fingerprints with Alliance's published ones);
   - set `E2E_BACKEND=slurm`, `SLURM_HOST` and `SLURM_USER` in `host.conf`;
   - re-run `setup-host.sh`, without `--volume` (see "Updating and rebuilding" in `infra/README.md`);
   - check the connection with `sudo -u <runner user> /usr/local/lib/pipeline-tools/slurm-submit.sh --check`. The weekly heartbeat runs the same check.

## Isolation compared with the VM

The job runs as the cluster account, not as a dedicated `e2e-job` user. A pipeline that escaped Apptainer's binds could reach everything that account can, including the cache, the scripts and other projects' files. The account owns the cache, so it can't be made truly read-only. What remains:

- only maintainers can start a run (`run-e2e` label or manual dispatch);
- containers run with `--containall --cleanenv --no-home` and no network;
- compute nodes have no internet;
- the key can only run the wrapper's actions, and only from the VM's address.

A dedicated account or group would restore most of the VM's separation.

## Tested on Rorqual

A full run of mriqc-24.0.2 passed, which showed that:

- `module` and `MODULES` load in the key's forced-command session on the robot node;
- `apptainer pull` of the mriqc image works on the robot node;
- uv's managed Python and PyPI's wheels work on compute nodes (Alliance's Python modules refuse PyPI's manylinux wheels, hence the uv-managed Python);
- Apptainer 1.3.5 (StdEnv/2023) and 1.5.4 (StdEnv/2026) both run `--net --network none` unprivileged on compute nodes.

Still to verify: `flock` across hosts on `/project` (the cache lock), if the robot node name points to several hosts.
