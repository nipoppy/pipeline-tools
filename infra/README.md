# End-to-end runner VM

The `end-to-end` tier runs pipelines on real test data on one Alliance cloud VM, through a persistent GitHub self-hosted runner. This directory holds everything needed to build that VM. Nothing here holds a secret, a token or a hostname.

With `E2E_BACKEND=slurm` in `host.conf`, the VM sends each job to a Slurm cluster instead of running it; see [`slurm/README.md`](slurm/README.md). Jobs then run in parallel, one per runner registered on the VM (see [Several runners](#several-runners)). The rest of this page describes the VM, which is the same with either backend.

Assumptions: Ubuntu 26.04 LTS, x86-64, 16 vCPU / 24–32 GB RAM (each runner and its jobs are capped at RAM minus `JOB_MEMORY_RESERVE_GB`), a 250 GB volume attached as `/dev/vdb`, no GPU, root access, outbound internet. Inbound, only SSH from admin addresses: the runner only makes outbound HTTPS connections.

| Path | What |
| --- | --- |
| `cloud-init/user-data.yaml` | First boot: clones this repo at a release tag and runs `setup-host.sh` |
| `provision/setup-host.sh` | Idempotent host setup (packages, users, caches, mounts, sudo rules, cron). Re-run to update |
| `provision/install-runner.sh` | Registers one runner and installs it as a systemd service |
| `hooks/job-started.sh`, `hooks/job-completed.sh` | Runner job hooks: refuse forks and workflows not in `ALLOWED_WORKFLOWS`, wipe workspaces and job directories |
| `scripts/submit.sh` | Called by `e2e.yml`: takes the host lock, exclusively to hand the job to the job user, or shared to hand it to `slurm-submit.sh` |
| `scripts/slurm-submit.sh` | Runs the job on the Slurm cluster over SSH (`E2E_BACKEND=slurm`) |
| `scripts/run-e2e.sh` | Runs the CLI in a fresh job directory as the job user |
| `scripts/job-cleanup.sh` | Kills the job user's leftover processes and wipes the job directories; run by the hooks |
| `scripts/cache-fetch.sh` | The only way into the caches (images by digest, OpenNeuro, TemplateFlow) |
| `scripts/common.sh`, `scripts/lib.sh` | Settings of the VM; defaults, logging, helpers, validators and the job's environment, shared with the cluster |
| `scripts/prune-caches.sh` | Nightly cron: prunes caches by size, least recently used first |
| `scripts/self-test.sh` | Host health check, run by the weekly heartbeat |
| `config/` | Examples for `/etc/pipeline-tools/host.conf` and `registry-allowlist` |
| `slurm/` | The cluster side of `E2E_BACKEND=slurm` |

Shell scripts rather than Ansible: there is one VM, the scripts can be re-run on the live VM to update it, and they are checked with `shellcheck`. cloud-init only bootstraps them.

## Job isolation

**Decision: no Docker. Jobs run directly on the host, split across three Unix users, with Apptainer for the pipeline container.** Each job gets a fresh directory, and the hooks plus `run-e2e.sh` wipe it before and after.

| User | Runs | Can read | Can write |
| --- | --- | --- | --- |
| `e2e`, `e2e-<org>` (group `e2e-runners`), one per registration | The runner service and the workflow steps (`actions/checkout`, `upload-artifact`, `submit.sh`) | Its own runner directory and credentials | Its own runner directory and `_work/` |
| `e2e-job` | `nipoppy-pipeline-tools`, Nipoppy, the Apptainer containers | The caches and license, read-only, under `/opt/pipeline-tools` | Only `/srv/nipoppy-pipelines-e2e-runner/jobs` |
| `e2e-cache` | `cache-fetch.sh` (via sudo, arguments validated) | | The caches |

How a job flows: `e2e.yml` checks out the repo as data, then `submit.sh` (runner user) takes the host-wide `flock` exclusively and pipes a tar of the checkout to `sudo -u e2e-job run-e2e.sh`. That script installs the pinned CLI into a fresh venv, from PyPI for a release or from this repo's git for a commit SHA, and runs `check --tiers end-to-end`, then sends the report and logs back as a tar on stdout. The runner user and the job user share no files.

Apptainer is the Ubuntu PPA's non-setuid build. Containers run in unprivileged user namespaces, with no `--fakeroot` (the job user has no subuid range). The job's environment (`set_run_env` in `lib.sh`) sets `APPTAINER_CONTAINALL`, `APPTAINER_CLEANENV`, `APPTAINER_NO_HOME`, `APPTAINER_NET=1` and `APPTAINER_NETWORK=none`. Apptainer reads these as flags on every call Nipoppy makes, so the pipeline gets no host environment, no home, no host `/tmp` and no network. The job user itself still has network access, for PyPI.

`/opt/pipeline-tools/{licenses,templateflow,data,containers}` are read-only bind mounts (`/etc/fstab`) of directories on the volume. The job and the pipeline see the same paths as the host, so the `setup.yml` variables (e.g. `/opt/pipeline-tools/licenses/freesurfer.txt`) are valid for Nipoppy, which passes them to Apptainer as binds.

Why not the alternatives:

- **Docker job container (`container:` in the workflow).** Apptainer inside Docker needs `--privileged`, or `CAP_SYS_ADMIN` with seccomp/AppArmor unconfined and `/dev/fuse`. That removes most of the container's isolation. The runner user would also have to be in the `docker` group, which is root-equivalent on the host. So the "fresh container" would cost more isolation than it adds.
- **One Apptainer instance per job, with the CLI inside it.** The pipeline then needs nested Apptainer, which brings back the same user-namespace and FUSE problems. It would also need the CLI's own image built and maintained.

**Security trade-off.** We give up a fresh root filesystem per job. Instead we get process and file isolation from Unix users, fresh per-job directories, and cleanup hooks. What this protects against:

- A job, a pipeline or a malicious pipeline config can't read any runner's GitHub credentials, because runner directories are `0700` and owned by another user.
- It can't write the caches, because they are read-only mounts owned by `e2e-cache`.
- It can't hold the host lock, because only `e2e-runners` can open it.
- It can't affect another org's runner, because each runner has its own user.

What remains:

- The job user has outbound network access.
- A pipeline sees world-readable host files, through Nipoppy's bind mounts.
- Every job shares the host kernel.
- Leftover processes of a hard-killed job live until the next job, hook or nightly prune kills them.

The trusted code on the runner is restricted twice. The runner group allows only the pinned `e2e.yml` and `runner-heartbeat.yml` (below), where GitHub allows it. The job hook refuses jobs from workflows not in `ALLOWED_WORKFLOWS` in `/etc/pipeline-tools/host.conf`. Fork PRs are refused twice, in `e2e.yml` and in the hook, unless the caller passes `allow-forks` and the repo is in `ALLOWED_FORK_PR_REPOS` in `host.conf`. Allow them only for a caller that runs a commit after a maintainer has reviewed it, e.g. on a label that only maintainers can add and that the run removes. The pipelines then run the fork's code on the runner.

## Provisioning

1. Alliance cloud dashboard (OpenStack):
   - Create an Ubuntu 26.04 instance of the agreed flavour.
   - Create a 250 GB volume and attach it (usually `/dev/vdb`). Budget: TemplateFlow ~15 GB (all templates), container images 100 GB, OpenNeuro data 40 GB (single participants only), job scratch ~60 GB (one job at a time), 25 GB kept free; see `infra/config/host.conf.example`.
   - Use a security group that allows only SSH from admin addresses.
2. Put `cloud-init/user-data.yaml` in the instance's user data, with `REPLACE_WITH_RELEASE_TAG` set to a pipeline-tools release tag. Or, on an existing VM, run as root:

   ```console
   git clone --branch <tag> https://github.com/nipoppy/pipeline-tools.git /usr/local/src/pipeline-tools
   /usr/local/src/pipeline-tools/infra/provision/setup-host.sh --volume <device> --freesurfer-license /path/to/license.txt
   ```

   `<device>` is the attached volume: check it with `lsblk`, where it is the 250 GB disk with no mount point (often `/dev/vdb`). A device without a filesystem is formatted, so a wrong device loses its data. It never reformats a volume that already has a filesystem. Without `--freesurfer-license`, install the license later (see below).
3. Edit `/etc/pipeline-tools/host.conf` and `registry-allowlist` if needed.
4. Check the host: `sudo -u e2e-job /usr/local/lib/pipeline-tools/self-test.sh`.

## Runner registration

Do this once per org that runs the tier, starting with `nipoppy`. No GitHub admin credential is stored on the VM.

1. In the org's settings (Actions → Runner groups), create a runner group `e2e`:
   - **Allow public repositories**, since the repos are public.
   - **Selected repositories:** only the repos that run the tier.
   - **Selected workflows:** only `nipoppy/pipeline-tools/.github/workflows/e2e.yml@refs/tags/<tag>` and `nipoppy/pipeline-tools/.github/workflows/runner-heartbeat.yml@refs/tags/<tag>`. Update the list when the pinned tag changes. An org other than `nipoppy` can't list workflows from another org, so it allows all workflows here and relies on `ALLOWED_WORKFLOWS` (step 5).
2. In the org's Actions settings, require approval for workflows from all outside collaborators' forks.
3. Get a registration token: org → Runners → New runner, or `gh api -X POST orgs/<org>/actions/runners/registration-token`. It expires after an hour.
4. Look up the latest runner version and the linux-x64 SHA-256 on <https://github.com/actions/runner/releases>. Then, as root:

   ```console
   /usr/local/src/pipeline-tools/infra/provision/install-runner.sh \
     --url https://github.com/nipoppy --name e2e-nipoppy --user e2e \
     --runner-version <X.Y.Z> --runner-sha256 <sha256>
   # paste the token at the prompt
   ```

   For another org, use `--url https://github.com/<org> --name e2e-<org> --user e2e-<org>`.
5. Add the org's workflows that call `e2e.yml` or `runner-heartbeat.yml` to `ALLOWED_WORKFLOWS` in `/etc/pipeline-tools/host.conf`, as `<org>/<repo>/.github/workflows/<file>@refs/heads/main`. The hook refuses every other job. Callers on `main` only run code that was reviewed, if `main` is protected.

The runner gets the labels `self-hosted, Linux, X64, e2e`, plus any given with `--labels`, and the job hooks. It runs as `actions.runner.<org>.<name>.service`, restarts on failure and updates itself. To remove a runner, run `./config.sh remove --token <removal token>` as its user, in `/srv/nipoppy-pipelines-e2e-runner/runners/<name>`, and `./svc.sh uninstall` as root.

## Several runners

With `E2E_BACKEND=slurm`, the VM only stages jobs and follows them on the cluster, so it can run several at once: `submit.sh` takes the host lock shared, and each runner runs one job at a time. Register one runner per job that should run at the same time, each with its own name, user and label, e.g. for a second one:

```console
/usr/local/src/pipeline-tools/infra/provision/install-runner.sh \
  --url https://github.com/<org> --name <name> --user <user> --labels e2e,<label> \
  --runner-version <X.Y.Z> --runner-sha256 <sha256>
```

Each runner needs its own user, because the job hooks wipe the runner user's home before and after every job. The `e2e.yml` jobs run on any free runner with the `e2e` label. To have the heartbeat ping each one, pass the labels as `runner-labels` (see [Heartbeat](#heartbeat)).

The cleanup in the job hooks (leftover job-user processes and job directories) needs the lock exclusively, so it is skipped while other runners' jobs run on the cluster; those jobs don't use the job user. The nightly prune is skipped too. With `E2E_BACKEND=local`, jobs still run one at a time, whatever the number of runners: they share the job user, the jobs directory and the VM's memory.

## Caches

| Job path (read-only) | Host path | Filled by | Pruned |
| --- | --- | --- | --- |
| `/opt/pipeline-tools/containers/<sha256>.sif` | `/srv/nipoppy-pipelines-e2e-runner/cache/containers` | `cache-fetch.sh image docker://…@sha256:…` | to `CONTAINERS_MAX_GB` |
| `/opt/pipeline-tools/data/openneuro/<id>/<version>` | `/srv/nipoppy-pipelines-e2e-runner/cache/data` | `cache-fetch.sh openneuro <id> <version> <participant> [<session>]` | to `DATA_MAX_GB` |
| `/opt/pipeline-tools/templateflow` | `/srv/nipoppy-pipelines-e2e-runner/cache/templateflow` | `cache-fetch.sh templateflow <name>`, plus `TEMPLATEFLOW_PREFETCH` at setup | never |
| `/opt/pipeline-tools/licenses/freesurfer.txt` | `/srv/nipoppy-pipelines-e2e-runner/licenses` | an admin, by hand | never |

The CLI calls `$PIPELINE_TOOLS_CACHE_FETCH <kind> <args>`, which runs `cache-fetch.sh` as `e2e-cache`, and reads the printed path. Images must be pinned by digest and come from a registry in `/etc/pipeline-tools/registry-allowlist`. Every call refreshes the entry's "last used" time. The nightly prune (03:30, `journalctl -t pipeline-tools-prune`) works like this:

- It deletes the least recently used entries until each cache is under its limit.
- It skips the night if a job is running.
- It also kills leftover `e2e-job` processes.

To clear a cache by hand, wait until no job runs and `rm -rf` the entries under `/srv/nipoppy-pipelines-e2e-runner/cache/...`.

## Rotating the FreeSurfer license

It is the only secret, and it is never in GitHub. Only `e2e-job` and root can read it.

```console
/usr/local/src/pipeline-tools/infra/provision/setup-host.sh --freesurfer-license /path/to/new/license.txt
shred -u /path/to/new/license.txt
```

`setup-host.sh` ends with the self-test.

## Updating and rebuilding

- **Update the host scripts:**

  ```console
  git -C /usr/local/src/pipeline-tools fetch --tags
  git -C /usr/local/src/pipeline-tools checkout <tag>
  ```

  Then re-run `setup-host.sh` as root, without `--volume`: the volume is already mounted and in `/etc/fstab`. Check that first with `findmnt /srv/nipoppy-pipelines-e2e-runner`. It reinstalls the scripts and hooks and restarts the runner services.
- **Rebuild the VM:** create a new instance from the same user data and attach the existing volume. The caches, license and runner registrations (`/srv/nipoppy-pipelines-e2e-runner/runners`) are on the volume. Re-run `install-runner.sh` with the same arguments: it only reinstalls the services. If the volume is lost, register again with new tokens and delete the old offline runners in the org settings.

## Heartbeat

`.github/workflows/runner-heartbeat.yml` runs every Monday. A `ping` job runs the self-test on the runner, or one per label in its `runner-labels` input (a JSON list, default `["e2e"]`: any one runner). A GitHub-hosted `watch` job waits for them (by default up to 120 minutes, because the runners may be busy).

- If a ping fails or never starts, watch opens an issue titled "End-to-end runner offline or unhealthy" (or comments on the open one) and fails the run.
- The next healthy ping closes the issue.

This uses only the job's `GITHUB_TOKEN`, because listing org runners would need an admin token. Other orgs call the same workflow from a scheduled workflow in one of their repos.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Runner offline | `systemctl status 'actions.runner.*'`, `journalctl -u 'actions.runner.*'`, runner logs in `/srv/nipoppy-pipelines-e2e-runner/runners/<name>/_diag/` |
| Job waits a long time | Another end-to-end job holds the lock, or with `E2E_BACKEND=slurm` all runners are busy: `lslocks \| grep pipeline-tools`. The wait counts towards the GitHub job's timeout (`timeout-minutes` plus `prefetch-timeout-minutes`) |
| `apptainer` fails with user-namespace errors | `sysctl kernel.apparmor_restrict_unprivileged_userns` and `/etc/apparmor.d/apptainer`, then re-run `setup-host.sh` |
| `--network none` refused | The Apptainer version must allow it for unprivileged users. Run the self-test |
| Image not allowed | Add the registry prefix to `/etc/pipeline-tools/registry-allowlist` once `policy.yml` allows it |
| Disk full | `df -h /srv/nipoppy-pipelines-e2e-runner`, lower `*_MAX_GB` in `host.conf`, run `prune-caches.sh` as root |
| A job left files or processes behind | The next job, hook or nightly prune removes them. By hand: run `sudo -u e2e-job /usr/local/lib/pipeline-tools/job-cleanup.sh` while holding the lock exclusively (`flock /run/lock/pipeline-tools/e2e.lock …` as root, which waits for running jobs) |
| Hook logs | In the job log ("Set up runner" / "Complete runner" steps) |

## To verify on the real VM

- Unprivileged `--net --network none` with the installed Apptainer version (the self-test checks this).
- That the runner reads the registration token from `ACTIONS_RUNNER_INPUT_TOKEN`. If not, pass `--token` once by hand.
- The `openneuro-py download --dataset/--tag/--target-dir` options of the installed version.
- Alliance flavour, quota type (Rapid Access or RAC), the volume's device name, and whether a persistent flavour is needed.
- That job processes stay in the runner service's cgroup under `sudo` (`systemd-cgls`), so its `MemoryMax` caps them, and that an out-of-memory pipeline fails only its job (`OOMPolicy=continue`).
- That `cache-fetch.sh openneuro` works as described: the GitHub mirror keeps text files in git and imaging files as git-annex links, and `openneuro-py --include` replaces an empty placeholder.
- That `templateflow.api.get(<template>)` with no filters downloads every file of a template.
