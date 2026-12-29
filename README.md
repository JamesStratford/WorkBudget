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
```

All WorkBudget options go **before the owner**. Arguments after it belong to the child. The launcher preserves standard streams, the working directory and the caller's permissions. Use an executable or invoke your shell explicitly for shell syntax. Keep interactive editors and persistent servers outside the queue.

## What gets scheduled

| Setting | Behaviour |
| --- | --- |
| CPU | By default two slots each get up to four logical CPUs. The launcher reduces these counts to fit its available affinity mask. |
| Memory | Keep a quarter of physical RAM free up to 6,144 MiB. Count new reservations for 30 seconds. Each admission decision refreshes waiting estimates from the last five positive peak measurements for successful jobs of each kind, keeping the requested memory as a minimum. |
| Load | Defer new jobs at 92% CPU utilisation and named background tasks at 80%. After 90 seconds a lone foreground job can use half the usual reserve if CPU is below 80%. |
| Order | Urgent jobs (`--blocking`) precede ordinary jobs, followed by background tasks. Waiting jobs gain priority every two minutes. Smaller jobs can pass a blocked request unless a solo job is waiting for slots to empty. |
| Disk | Jobs declaring overlapping `--drives` wait for one another. For example, `CD` reserves C and D. |
| Runtime | The default limit is 2,700 seconds of execution. Set `--timeout SECONDS` from 1 to 4,294,967. Queue time is separate. |
| Queue | Wait up to 900 seconds for admission. Set `--queue-timeout SECONDS` for one run or `queue_timeout` under `[limits]` for the profile. Both take positive integers. |
| Exit | Child exit code on completion, 1 for an impossible estimate, 125 on queue timeout, 124 on execution timeout, 127 for a missing executable, 130 on a handled interrupt. |

`--memory` is an estimate in MiB. The defaults are 1,536 for builds and tests, 4,096 for Blender and 2,048 for FFmpeg and ShaderCompiler. `--kind` groups similar jobs for peak estimates and exclusivity. The observed contribution is capped at 8,192 MiB. RAM and drive reservations are cooperative. They cannot evict processes or throttle unrelated applications.

The `tests` workload includes `pytest`, `python -m pytest`, `python -m unittest`, `uv run pytest`, `vstest.console`, `dotnet test`, `go test`, `cargo test` and `npm test`. Python options such as `-X utf8` and `-W error` can precede `-m`. For other wrappers or unusual options, set `--kind tests` explicitly.

On a machine with unused logical CPUs, set `spare_threads = 1` or `2` under `[limits]` to allow one extra slot. It defaults to off. Only foreground `build` and `tests` jobs requesting at most 2,048 MiB with no drive reservation can expand the queue. The launcher must observe CPU below 50% for ten seconds. All running jobs must be past their first 30 seconds, and available memory must cover the reserve, the job estimate and another 2,048 MiB. Exclusivity still applies. These checks govern admission. Jobs already running keep their slots if load increases.

Jobs run below normal priority. The launcher sets `OMP_NUM_THREADS` and `DOTNET_PROCESSOR_COUNT` to the slot width and disables .NET compiler sharing and MSBuild node reuse for the child. Nested foreground calls share the outer slot. Each launcher stops its command tree before recording results, including on timeout.

If the queue database remains locked after bounded retries, the launcher warns on stderr and preserves the command's exit code. It saves the result, timing and measurements in a temporary `.workbudget-<ticket>.json` file in the profile. The next admission recovers foreground history. The dispatcher recovers named results, including on restart. WorkBudget deletes the file after the database transaction commits. If the profile also rejects file writes, history may be incomplete.

### When memory is tight

WorkBudget rejects a job if its effective estimate plus the smallest applicable reserve exceeds physical RAM. Foreground jobs use half the configured reserve for this check. Background tasks use the full reserve. A request that could fit later waits up to the queue limit. Check `workbudget status` for elapsed wait and the limit. An expired command never starts.

To let Windows handle memory for one job, add `--solo` before the owner.

```powershell
workbudget run --solo --queue-timeout 1800 --memory 40960 art blender -b scene.blend -f 1
```

When the solo job reaches the front, WorkBudget lets running jobs finish and stops filling slots behind it. It then skips the memory check and runs the command alone in one normal CPU slot. New jobs in that profile wait, including those eligible for a spare slot, unless explicitly overridden. CPU pressure checks, process priority, and execution limits still apply. Use the flag on the outermost command. Upgrade all launchers sharing a profile before using this mode.

Windows may page to disk, slow down, or fail an allocation. Other programs and independent profiles can still use RAM. WorkBudget never switches to solo mode automatically.

### Starting immediately

**Warning** — `--override` can disrupt other agents' work and reduce workstation capacity. Check `workbudget status` and weigh the cost of waiting against CPU, disk and memory contention. The agent decides for each command. WorkBudget never retries automatically with this flag.

```powershell
workbudget run --override urgent dotnet test
```

This starts a foreground job immediately, even alongside a solo job. It skips queue ordering, occupied slots, pressure checks, drive locks and workload exclusivity. It can cause paging or allocation failures. The job keeps its below-normal priority, CPU affinity, execution timeout and process cleanup. It uses the configured spare CPU mask when available, otherwise the last normal slot's CPUs. Other jobs keep running. Status marks the job as `override` and ordinary admissions count its resource use. Use either `--solo` or `--override` on the outer command.

## Configure the shared profile

With default settings the only state is under `%LOCALAPPDATA%\WorkBudgetCLI`. Set `WORKBUDGET_HOME` to an absolute path for an independent profile. Keep it local and writable only by the account using it. Stop jobs before changing settings. All clients sharing a profile should use the same CPU affinity and configuration.

To customise the scheduler, copy [config.example.toml](config.example.toml) to `config.toml` in the profile directory. No configuration is needed for foreground jobs.

```toml
[limits]
slots = 2
threads = 4
reserve_mib = 4096
queue_timeout = 900
exclusive = ["index", "render", "blender"]
```

`workbudget status` shows the active profile, CPU use, available memory, reservations, queue and recent completions. Active slots show execution time and queue wait separately. History keeps the last 500 runs. Peak memory is job commit, and I/O counts include cached files and pipes. Use short, non-sensitive owner labels. The database records labels, timings, process identities, resource estimates and counts. It does not store command lines or captured output.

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

> Run one heavy job per session through `workbudget run OWNER COMMAND [ARGS...]`. Use a branch or session name as OWNER. Wait in a background shell and check the exit code. Keep searches and small checks outside the queue. Inspect `workbudget status` before repeating work.
>
> Use normal scheduling by default. You may decide to add `--override` before OWNER for an immediate start if the cost of waiting outweighs the risk of disrupting other agents' work and reducing workstation capacity. Check status first. Use `--solo` when a large job can wait to run alone.

No agent hooks, model credentials or network services are required. Only wrapped commands participate.

### Optional concurrent verification sharing

When **only a pass/fail result matters**, simultaneous read-only `dotnet test` invocations can share a successful run. Set `WORKBUDGET_CHECK_KEY` for that invocation to a 64-character lowercase SHA-256 digest covering all immutable verification inputs. The launcher also compares the working directory, executable, arguments, timeout and environment by digest. It never reuses a completed historical run. A failed or interrupted predecessor leaves its follower to run independently.

Matching requests compete for admission using their own priority and resource estimates. Once one starts, the others wait for its result. Only requests registered before the command exits can share that result, even if recording it takes longer. If it fails or its launcher disappears, the remaining requests compete for admission again.

Leave this unset for mutable checkouts, separate reports, coverage files or commands with side effects. WorkBudget cannot validate the completeness of a fingerprint.

## Trust and limits

Use your own trusted configuration, executables, working directories and environment. Anyone who can modify that profile can change which commands run when you drain it. Never run an untrusted profile with higher privileges. WorkBudget is a resource scheduler. It provides no security isolation or privilege escalation. It installs no hooks and sends no telemetry.

Affinity selection works within a single Windows processor group. Some restricted hosts prohibit nested Job Objects. In that case admission may succeed but the launcher reports the Windows error before starting the command. Very large reservations can wait indefinitely. Inspect the profile, free capacity or cancel and adjust the estimate.

## Development

```powershell
python -m unittest discover -s tests -v
```

Tests use temporary profiles, simulated pressure and small, real Windows child processes. The [Windows workflow](.github/workflows/windows.yml) builds a wheel and runs tests against the installed package from outside the checkout.

Released under the [MIT licence](LICENSE).
