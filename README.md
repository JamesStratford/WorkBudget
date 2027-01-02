# WorkBudget

[![Windows tests](https://github.com/JamesStratford/WorkBudget/actions/workflows/windows.yml/badge.svg)](https://github.com/JamesStratford/WorkBudget/actions/workflows/windows.yml)

WorkBudget is a per-user job queue for **Windows terminals and coding agents**. It lets several checkouts share a workstation without every build, test suite and indexer trying to use the whole machine at once.

Wrap a command with `workbudget run`. The launcher waits for capacity, runs the command in its original directory and returns its exit code. Other terminals can see who is running and who is waiting. It uses Windows Job Objects, SQLite and the Python standard library. There is no service to install or account to create.

## Quick start

Use 64-bit CPython 3.11 or newer on Windows 10 or later, or Windows Server 2016 or later. WorkBudget uses the [Windows job list attribute](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute) to put each command in its Job Object at creation. From PowerShell, with Git installed, run

```powershell
git clone https://github.com/JamesStratford/WorkBudget.git
cd WorkBudget
python -m pip install .
workbudget run --memory 64 smoke python -c "print('hello')"
workbudget status
```

If your Python Scripts directory is outside PATH, use `python -m workbudget` in place of `workbudget`. Use the same account and settings directory in each terminal.

For example, start these jobs from separate project directories. The label before the command identifies the owner in the queue.

```powershell
workbudget run api dotnet test
workbudget run --blocking hotfix dotnet build -c Release
workbudget run --kind render --memory 4096 --drives D art blender -b scene.blend -f 1
workbudget status --watch
workbudget dashboard
```

All WorkBudget options go **before the owner**. Arguments after it belong to the child. The launcher preserves standard streams, the working directory and the caller's permissions. Use an executable or invoke your shell explicitly for shell syntax. Keep interactive editors and persistent servers outside the queue.

## What gets scheduled

| Setting | Behaviour |
| --- | --- |
| CPU | Two slots share all but two logical CPUs, which stay free for the desktop. Each job is told to use half the machine's logical CPUs and can use idle ones up to the shared pool. Set `cpu = "pinned"` for separate four-thread slots. |
| Memory | Keep a quarter of physical RAM free up to 6,144 MiB, or half that for a lone foreground job. Hold each running job's unused reservation until it ends. |
| Load | Defer new jobs at 92% CPU utilisation and named background tasks at 80%. |
| Order | Urgent jobs (`--blocking`) precede ordinary jobs, followed by background tasks. Waiting jobs gain priority every two minutes. Smaller jobs can pass a job that is short of memory twice. After that WorkBudget holds room for it, provided that running jobs will free enough. Change the count with `max_bypass`. |
| Disk | Jobs declaring overlapping `--drives` wait for one another. For example, `CD` reserves C and D. |
| GPU | One GPU job runs at a time. WorkBudget recognises Blender, Unreal Editor without `-nullrhi`, and FFmpeg with NVENC. Pass `--gpu` for others. It does not measure video memory. |
| Background | Named tasks have a separate lane at idle priority. They run one at a time and never take a foreground slot. |
| Runtime | The default limit is 2,700 seconds of execution. Set `--timeout SECONDS` from 1 to 4,294,967. Queue time is separate. |
| Queue | Return exit code 75 with advice if the forecast wait exceeds 120 seconds (`patience`). With `--wait`, `--queue-timeout SECONDS` or `--solo`, stay queued for up to 900 seconds (`queue_timeout`). |
| Exit | Child exit code on completion, 75 if deferred, 1 for an impossible estimate, 125 on queue timeout, 124 on execution timeout, 127 for a missing executable, 130 on a handled interrupt or a stop from the dashboard. |

WorkBudget samples the physical memory each job uses. It reserves the highest peak from the last ten runs of the same command in the same repository, including its worktrees. Folder paths in arguments are ignored, so a new output folder does not lose that history. For a new command it uses the typical peak of commands with the same label, and at least 1,536 MiB for builds and tests, 4,096 for Blender or 2,048 for FFmpeg and ShaderCompiler. An explicit `--memory` replaces any of these, for example after one unusually large run. `--kind` groups jobs for exclusivity. Named tasks learn from their kind. RAM and drive reservations are cooperative. They cannot evict processes or throttle unrelated applications.

The `tests` workload includes `pytest`, `python -m pytest`, `python -m unittest`, `uv run pytest`, `vstest.console`, `dotnet test`, `go test`, `cargo test` and `npm test`. Python options such as `-X utf8` and `-W error` can precede `-m`. For other wrappers or unusual options, set `--kind tests` explicitly.

To run a third small job when the machine is quiet, set `spare_threads = 1` or `2` under `[limits]` to allow one extra slot. It defaults to off. Only foreground `build` and `tests` jobs requesting at most 2,048 MiB with no drive reservation can expand the queue. The launcher must observe CPU below 50% for ten seconds. All running jobs must be past their first 30 seconds, and available memory must cover the reserve, the job estimate and another 2,048 MiB. Exclusivity still applies. These checks govern admission. Jobs already running keep their slots if load increases.

Jobs run below normal priority. The launcher sets `OMP_NUM_THREADS` and `DOTNET_PROCESSOR_COUNT` to the thread count and disables .NET compiler sharing and MSBuild node reuse for the child. Nested foreground calls share the outer slot. Each launcher stops its command tree before recording results, including on timeout.

If the queue database remains locked after bounded retries, the launcher warns on stderr and preserves the command's exit code. It saves the result, timing and measurements in a temporary `.workbudget-<ticket>.json` file in the profile. The next admission recovers foreground history. The dispatcher recovers named results, including on restart. WorkBudget deletes the file after the database transaction commits. If the profile also rejects file writes, history may be incomplete.

### When a job cannot start yet

A blocked job forecasts its start from how long the running commands usually take. A short wait stays in the queue. For a longer one, `run` exits with code 75 within a few seconds. The command did not run, and stderr says why and what to do next:

```text
[workbudget] NOT STARTED (exit 75). Your command did not run and changed nothing.
[workbudget] Blocked by: all slots occupied.
[workbudget] Memory: needs 2100 MiB (measured on earlier runs) and leaves 6144 MiB for Windows. 15200 MiB is free, 900 MiB of it held for running jobs.
[workbudget] Running: api, dotnet test Api.Tests, for 2 min, about 6 min left.
[workbudget] Running: web, npm run build, for 40s, about 5 min left.
[workbudget] Expected start: in about 5 min.
[workbudget] Option 1: Do lighter work (reading, editing, git) and run the same command again in 5 min. Your place is kept for 10 min.
[workbudget] Option 2: If nothing else is left to do, run it as a background task with --wait.
[workbudget] Option 3: Run something smaller now, such as one project or one test class.
```

Running the same command again with the same owner resumes its original place in the queue. If programs outside the queue hold the memory, WorkBudget says that waiting will not help.

Use `workbudget check OWNER COMMAND [ARGS...]` for the same answer without queueing or running anything. It exits 0 if the command could start now and 75 otherwise. Set `patience` under `[limits]` to change how long a forecast wait is acceptable.

### When memory is tight

WorkBudget rejects a job if its effective estimate plus the smallest applicable reserve exceeds physical RAM. Foreground jobs use half the configured reserve for this check. Background tasks use the full reserve. Check `workbudget status` for elapsed wait and the limit. An expired command never starts.

To let Windows handle memory for one job, add `--solo` before the owner.

```powershell
workbudget run --solo --queue-timeout 1800 --memory 40960 art blender -b scene.blend -f 1
```

When the solo job reaches the front, WorkBudget lets running jobs finish and stops filling slots behind it. It then skips the memory check and runs the command alone. New jobs in that profile wait, including those eligible for a spare slot, unless explicitly overridden. CPU pressure checks, process priority, and execution limits still apply. Use the flag on the outermost command. Upgrade all launchers sharing a profile before using this mode.

Windows may page to disk, slow down, or fail an allocation. Other programs and independent profiles can still use RAM. WorkBudget never switches to solo mode automatically.

### Starting immediately

**Warning** — `--override` can disrupt other agents' work and reduce workstation capacity. Check `workbudget status` and weigh the cost of waiting against CPU, disk and memory contention. The agent decides for each command. WorkBudget never retries automatically with this flag.

```powershell
workbudget run --override urgent dotnet test
```

This starts a foreground job immediately, even alongside a solo job. It skips queue ordering, occupied slots, pressure checks, drive locks and workload exclusivity. It can cause paging or allocation failures. The job keeps its below-normal priority, CPU affinity, execution timeout and process cleanup. Other jobs keep running. It does not skip a pause set in the dashboard, which returns exit code 75. Status marks the job as `override` and ordinary admissions count its resource use. Use either `--solo` or `--override` on the outer command.

## See the impact and take control

```powershell
workbudget dashboard
```

This opens a page at `http://127.0.0.1:8765` that reads the same queue. Close it with Ctrl+C. Scheduling does not depend on it. Pass `--port` to use another port or `--no-browser` to only print the address.

**Impact** compares what the queue costs with what it prevents, for the last 6 hours to 30 days. Waiting is measured. Slowdown is an estimate. WorkBudget takes each command's run time with nothing beside it as normal and finds how much longer the same command takes with one, two or more jobs alongside. It applies that to the overlap that happened, and to the overlap there would have been if every job had started when it was requested. The estimate cannot see avoided paging or a responsive desktop, and the same command can also slow down because its code changed. It needs repeated successful runs, and says so until it has them.

**Controls** reach every launcher through the shared database, so they act within about two seconds.

| Control | Effect |
| --- | --- |
| Pause | No new job starts until the pause ends, including jobs with `--override`. Running jobs continue. Waiting commands keep their own queue timeout. Named tasks get a fresh one. |
| Start now | Starts a waiting job at once, even during a pause or when slots and memory are full. History counts it as `manual`. |
| Move to front | Starts a waiting job before the others, once it fits. |
| Stop or Cancel | Ends a job and its process tree. The launcher exits with code 130 and tells the agent not to run it again. |
| Settings | Replace `slots`, `reserve_mib`, `patience` or `packing` until you reset them. `config.toml` is not edited. `slots` and `packing` need `cpu = "shared"`. |

Named tasks can be paused, but not started or stopped one at a time. Launchers from before version 0.4 ignore the controls until they finish.

The server accepts connections from this computer only and refuses changes from other websites. Any account signed in to this computer can open it while it runs. It shows owner and command labels, never full command lines.

## Configure the shared profile

With default settings the only state is under `%LOCALAPPDATA%\WorkBudgetCLI`. Set `WORKBUDGET_HOME` to an absolute path for an independent profile. Keep it local and writable only by the account using it. Stop jobs before changing settings. All clients sharing a profile should use the same CPU affinity and configuration.

To customise the scheduler, copy [config.example.toml](config.example.toml) to `config.toml` in the profile directory. No configuration is needed for foreground jobs.

```toml
[limits]
slots = 2
threads = 8           # Thread count each job is told to use.
desktop_threads = 2   # Logical CPUs that foreground jobs never use.
reserve_mib = 4096
patience = 120
queue_timeout = 900
exclusive = ["index", "render", "blender"]
```

`workbudget status` shows the active profile, CPU use, available memory, reservations, queue and recent completions. Active slots show execution time and queue wait separately. History keeps the last 50,000 runs, deferrals and timeouts, with the last reason each job waited. The peak shown is job commit, which can exceed the physical memory used for estimates. I/O counts include cached files and pipes. Use short, non-sensitive owner labels. The database records labels, timings, process identities, resource estimates and counts. It stores a short command label, such as `dotnet test Api.Tests`, and a hash of the full command. The label is the program and, where recognised, its subcommand, module, script or build target. It does not store option values, full command lines or captured output.

### Fit more jobs together

WorkBudget samples each job's threads, disk traffic and memory every two seconds. It keeps the rate that a job stays under 80% of the time, and predicts the next run from the last ten runs of the same command. With no such runs it uses commands that have the same label, once there are three. A running job counts for whichever is higher, its prediction or its real use after the first 20 seconds.

| `packing` | Behaviour |
| --- | --- |
| `"shadow"` | The default. Admission does not change. `workbudget status` estimates the waiting that packing would have avoided, and counts the jobs it would have held for a disk. |
| `"on"` | Measured jobs can start beyond `slots`, up to one less than `max_jobs`, while their predicted threads fit the shared CPUs and the CPU has that much idle capacity. The memory rules still apply. Jobs moving 10 MiB/s or more share a drive only up to `disk_mib_s` together. |
| `"off"` | Neither act nor estimate. Required with `cpu = "pinned"`. |

At most `slots` jobs with no usable history run at once. Measured jobs cannot take those places, or the last of `max_jobs`, so a new command gets its turn. A run that failed within 20 seconds is not used for prediction. A job alone on its drive is never held for the disk, and foreground jobs never wait for the disk use of background tasks. The drive is the one holding the working folder. Disk rates include cached files and pipes, so they can overstate the load on the drive. History also stores how busy the drive was during each job, including use by other programs.

## Coalesce background work

A repeated request such as refreshing a project index can be represented by a single task name. Put a fixed command in your trusted profile. Use an absolute path to an executable and an absolute working directory. Adjust both paths for your machine.

```toml
[tasks.refresh]
command = ['C:\Tools\Python\python.exe', '-I', 'D:\Project\refresh.py']
cwd = 'D:\Project'
kind = "index"
memory_mib = 1024
drives = "D"
delay = 10
cooldown = 60
```

```powershell
workbudget enqueue refresh
workbudget enqueue refresh
workbudget drain
```

- `enqueue` records a known name and returns. It never starts a process from a command stored in SQLite.
- `drain` runs one dispatcher in the calling terminal until the inbox is empty. Run it from a separate terminal or a trusted hook after submitting work. A second dispatcher exits if one already owns the queue.
- If you remove a task from the configuration, `drain` processes the remaining configured work and leaves the unknown request pending. It exits with code 1 and lists the missing names. Restore the configuration or use `workbudget forget NAME` for each obsolete request.
- If a task is waiting for memory, a drive or an exclusive workload, the dispatcher can run another eligible task first.
- Set `solo = true` in an individual task table for exclusive execution with Windows managing memory. The queue clock starts when the dispatcher first considers a ready task, after its initial delay and prerequisites. If a queued task times out or becomes impossible, `drain` leaves it and its dependents pending, processes independent work, and exits with an error. Run `drain` again to retry with a fresh wait.
- Requests before admission share a run. A new request during execution schedules another pass. Delay and cooldown are in seconds. `after = ["refresh"]` waits for pending refresh work without submitting it.
- If you request both `refresh` and a dependent task again during a refresh, the dependent task waits for the second refresh. Later refresh requests alone do not keep postponing the dependent task.
- Tasks run at idle priority with stdin closed. Failures retry after 30 seconds with exponential backoff up to 30 minutes. Stop with Ctrl+C. Resume pending requests with `drain`, or use `workbudget forget refresh` with the worker stopped.
- If the dispatcher exits while a task is still running, you can restart `drain`. The running task records its own result, and the replacement dispatcher skips that task until it finishes. `forget` rejects requests while the dispatcher or the named task is running.
- Use repeatable tasks. A crash between execution and acknowledgement can cause a repeat. If the dispatcher has no recorded or saved result, even a zero launcher exit triggers a retry with backoff and leaves dependents blocked. WorkBudget records the nonzero launcher exit code if available, otherwise 1. Foreground commands have no automatic retries.
- In `status`, a `~` before the runtime marks an estimate. WorkBudget uses the first recorded time that a launcher detected the dead process. If the first detection happens during recovery, the estimate can include time spent offline.

## Use with Claude Code, Codex or other agents

Add a rule like this to your project's agent instructions and use the same profile for every tool.

> Run one heavy job per session through `workbudget run OWNER COMMAND [ARGS...]`. Use a branch or session name as OWNER. Run it in a background shell and check the exit code. Keep searches and small checks outside the queue.
>
> Exit code 75 means the command did not run. Read the advice on stderr and choose: do lighter work and run the same command again at the suggested time, run something smaller, or use `--wait` if nothing else is left to do. Do not retry in a loop.
>
> Use normal scheduling by default. You may decide to add `--override` before OWNER for an immediate start if the cost of waiting outweighs the risk of disrupting other agents' work and reducing workstation capacity. Check status first. Use `--solo` when a large job can wait to run alone.

No agent hooks, model credentials or external services are required. Only wrapped commands participate.

### Optional concurrent verification sharing

When **only a pass/fail result matters**, simultaneous read-only `dotnet test` invocations can share a successful run. Set `WORKBUDGET_CHECK_KEY` for that invocation to a 64-character lowercase SHA-256 digest covering all immutable verification inputs. The launcher also compares the working directory, executable, arguments, timeout and environment by digest. It never reuses a completed historical run. A failed or interrupted predecessor leaves its follower to run independently.

Matching requests compete for admission using their own priority and resource estimates. Once one starts, the others wait for its result. Only requests registered before the command exits can share that result, even if recording it takes longer. If it fails or its launcher disappears, the remaining requests compete for admission again.

Leave this unset for mutable checkouts, separate reports, coverage files or commands with side effects. WorkBudget cannot validate the completeness of a fingerprint.

## Run scripts on rented machines

`workbudget cloud` sends a command to a rented Linux machine, waits for it and brings its results back. Each job gets its own machine, so nothing queues for this computer. A monthly cap limits what all of your terminals and agents can spend together.

It uses [Hugging Face Jobs](https://huggingface.co/docs/hub/jobs), which needs an account with prepaid credit.

```powershell
python -m pip install ".[cloud]"
hf auth login
workbudget cloud prices
workbudget cloud run my-branch --send src tests --minutes 10 -- bash tests/run.sh
workbudget cloud run my-branch --machine gpu24 --send tools --each jug chest lamp -- python tools/make.py "{each}"
```

- `--send` names the files and folders the command needs. In a Git checkout, ignored files stay behind unless you name them or their folder. The command starts in a folder with the same layout.
- The command writes what it wants to keep to the folder in `$RESULTS`. Everything there comes back to `cloud-results/<batch>`, with the machine's log. Files that were closed before a job was stopped or ran out of time come back too.
- `--each` runs the command once per value, all at the same time. `{each}` in the command becomes the value, as does `$EACH` in a script.
- `--machine` takes `cpu`, `gpu24`, `gpu48` or `gpu80`, named after the graphics memory in GB, or an exact name from `workbudget cloud prices`. If no machine of the cheapest kind is free within three minutes, the job tries the next kind.
- `--minutes` is a hard limit per job, including downloading the image and installing packages. It also decides how much of the cap is held, so keep it close to what the job needs.
- `--image` picks another container image. The default has Python 3.12 and `uv`.

The exit code is 0 when every job succeeded, 1 when one did not, 2 when something was wrong with the request and 75 when the cap left no room. If the sending terminal closes, the machines carry on: `workbudget cloud fetch <batch>` picks the batch up again, `workbudget cloud stop <batch>` ends it and `workbudget cloud status` shows what is running and spent.

### The spending cap

The cap is `monthly_cap_dollars` in `.workbudget/cloud/cloud.toml` in your home folder. It starts at $5 per calendar month (UTC), and no `workbudget cloud` command changes it.

Before anything is rented, the most each job could cost is held: the price of the dearest machine it may use, for every minute it may run plus one. If that does not fit in what is left, nothing is sent. When a job ends, the hold is replaced by the cost of the minutes it used. That rule is [proved](verification/spending) to keep the total within the cap for any sequence of jobs, and the tests compare the real ledger with the proved one.

What the cap cannot do:

- It cannot stop jobs that were started without this command. They count against the cap as they run, so they leave less for everything else.
- Costs are worked out from list prices and recorded times, not read from your bill. Taxes and storage are not included.
- It is a guard against mistakes, not against someone who edits the file or uses your account directly. Keep only as much prepaid credit as you are willing to lose.

### What is sent, and where

Files go to a private storage bucket called `workbudget-cloud` in your own account, and nothing is sent if that bucket is public. They are deleted once the results are back. Files whose names suggest secrets, such as `.env` and private keys, are left out and listed. Their contents are not checked, so look at what you send.

## Trust and limits

Use your own trusted configuration, executables, working directories and environment. Anyone who can modify that profile can change which commands run when you drain it. Never run an untrusted profile with higher privileges. WorkBudget is a resource scheduler. It provides no security isolation or privilege escalation. It installs no hooks and sends no telemetry.

Affinity selection works within a single Windows processor group. Some restricted hosts prohibit nested Job Objects. In that case admission may succeed but the launcher reports the Windows error before starting the command. Very large reservations can wait indefinitely. Inspect the profile, free capacity or cancel and adjust the estimate.

## Development

```powershell
python -m unittest discover -s tests -v
```

Changes to the spending rule in `verification/spending` need [Bend 2](https://github.com/HigherOrderCO/Bend2) and `lawcheck`. Run `verification/spending/check.sh` there.

Tests use temporary profiles, simulated pressure and small, real Windows child processes. The [Windows workflow](.github/workflows/windows.yml) builds a wheel and runs tests against the installed package from outside the checkout.

Released under the [MIT licence](LICENSE).
