# macOS (Apple Silicon) runtime notes

Scope: how the Director starts, finds and stops the AI CLIs and verification commands on macOS (darwin/arm64).
Windows behaviour is unchanged; Linux shares the macOS (POSIX) branches. Code: `core/process_runner.py`,
`core/env_utils.py`, `core/verifier.py`. Tests: `tests/test_v332_macos_runtime.py` (every branch runs on any OS;
only the tests that need real process groups are skipped on Windows).

## Process tree

| | Windows | macOS / Linux |
| --- | --- | --- |
| start | `Popen` in the Director's session | `Popen(start_new_session=True)`: the CLI leads its own session and process group |
| kill (timeout, 작업 정지) | `taskkill /PID <pid> /T /F`, then psutil | snapshot of descendants (psutil), `killpg(SIGKILL)` on the CLI's group, then psutil on the snapshot |
| "is it dead" | `not pid_exists` | zombie counts as dead (a killed child stays a zombie until its parent reaps it) |

Why the group kill: a grandchild whose parent already exited is re-parented to launchd/init, so a
`psutil.children(recursive=True)` walk cannot reach it. It stays in the CLI's process group, so `killpg` does.
`_kill_posix_group` only signals a group that the pid itself leads and never the Director's own group.
Side effect of the new session: a Ctrl-C in the terminal no longer reaches a running CLI directly, so the Director
does it: `_run_process` kills the CLI's tree when its wait loop is left by any exception (KeyboardInterrupt,
SystemExit), the same cleanup runs when Ctrl-C hits while a large prompt is still being written to stdin, an `atexit` hook runs
`kill_active` for runs on other threads (dashboard), and SIGTERM/SIGHUP handlers (installed once, main thread only,
only where the signal still has its default action; an application's own handler is never replaced) kill the active
CLIs and then die by the same signal. Windows installs none of this. `kill_active` and the run
thread may race; the descendant snapshot is therefore killed even when the leader was already reaped, which also
covers a grandchild that started its own session (`killpg` does not reach it).

## Finding the CLIs

- `PATH` first (`shutil.which`), then the standard install folders: `~/.local/bin` (native installers),
  `/opt/homebrew/bin` (Homebrew, Apple Silicon), `/usr/local/bin` (npm -g, Intel Homebrew), `~/.volta/bin`,
  `~/.bun/bin`, `~/.npm-global/bin`, plus `~/.claude/local/claude` and `~/.agy/bin/agy`.
- The Windows-only folders (`%APPDATA%\npm`, `%LOCALAPPDATA%\agy`) are candidates only when the variable is set.
  An unset variable used to become `Path("")` = the current directory.
- On macOS/Linux the result is **not** symlink-resolved and not `..`-folded (`abspath` would break a path that goes
  through a symlink; only a relative hit is anchored to the cwd): Claude's native installer links
  `~/.local/bin/claude` to `.../versions/<x.y.z>`, and the provider mapping, per-role model flags and the unit-test
  real-CLI guard all key on the file name `claude`/`codex`/`agy`. Windows still resolves.

## Environment

`get_sanitized_env()` (used for every CLI and verification call) appends the folders above to `PATH` when they exist
and are missing (empty entries stay; an absent `PATH` stays absent, so `execvp` keeps its `/bin:/usr/bin` default). A Director started from Finder, launchd or an IDE has only `/usr/bin:/bin:/usr/sbin:/sbin`, where
`#!/usr/bin/env node` CLIs (codex) and Homebrew's `git`/`python` are not found. The user's own PATH order always wins
(folders are appended). Billing variables are stripped as before.

## Verification commands

Command strings are split with POSIX shell rules on macOS/Linux (`"my dir/x"`, `my\ dir/x`); Windows keeps the
non-POSIX split so backslashes in paths are not escapes. The executable is looked up on the sanitized `PATH`, and
`python`/`python3` map to the Director's own interpreter.
