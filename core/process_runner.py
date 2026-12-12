import atexit
import ntpath
import os
import signal
import sys
import time
import logging
import threading
import subprocess
from typing import List, Optional, Dict, Tuple, Callable
import psutil

logger = logging.getLogger("director.process_runner")

_ACTIVE: Dict[int, str] = {}          # pid -> executable, for every CLI the runner currently has alive
_ACTIVE_LOCK = threading.RLock()      # re-entrant: the SIGTERM handler runs on the main thread, maybe inside a `with`


def active_processes() -> Dict[int, str]:
    with _ACTIVE_LOCK:
        return dict(_ACTIVE)

class ProcessKillFailedError(Exception):
    """Raised when taskkill fails to terminate the process tree and process.poll() remains None."""
    pass

class ProcessResult:
    def __init__(
        self,
        exit_code: Optional[int],
        stdout: str,
        stderr: str,
        timed_out: bool,
        duration_sec: float,
        pid: int,
        timeout_reason: Optional[str] = None
    ):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out
        self.duration_sec = duration_sec
        self.pid = pid
        self.timeout_reason = timeout_reason

REAL_CLI_BASENAMES = {
    "codex", "codex.cmd", "codex.exe", "codex.ps1",
    "claude", "claude.cmd", "claude.exe", "claude.ps1",
    "agy", "agy.cmd", "agy.exe",
}


class RealCliCallDuringUnitTest(RuntimeError):
    """Raised when a real AI CLI would be launched while DIRECTOR_TESTING=1 without the integration opt-in."""


class ProcessTreeRunner:
    """
    Orchestrator-owned process manager.
    - Spawns subprocesses with shell=False
    - Tracks process tree and monitors timeouts (hard timeout + no-output timeout)
    - Records heartbeats every 30s
    - Terminates entire process tree (Windows: taskkill /PID <pid> /T /F; macOS/Linux: process-group SIGKILL + psutil)
    - Verifies process.poll() confirms termination
    """
    blocked_real_cli_calls: List[List[str]] = []   # real-CLI launches refused under DIRECTOR_TESTING=1

    @classmethod
    def kill_active(cls) -> List[int]:
        """작업 정지: kill every CLI process the runner has alive (builder/reviewer/head). Returns the pids killed."""
        killed = []
        for pid in list(active_processes()):
            try:
                if cls.kill_process_tree(pid):
                    killed.append(pid)
            except Exception as exc:
                logger.warning(f"kill_active: pid {pid}: {exc}")
            with _ACTIVE_LOCK:
                _ACTIVE.pop(pid, None)
        return killed

    @staticmethod
    def _is_gone(pid: int) -> bool:
        """True when the pid no longer exists or is only a zombie. On macOS/Linux a killed child stays a zombie
        until its parent reaps it, and psutil.pid_exists() keeps reporting True for it."""
        try:
            return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return True
        except psutil.Error:
            return not psutil.pid_exists(pid)

    @staticmethod
    def _kill_posix_group(pid: int) -> None:
        """SIGKILL the whole process group of `pid` when it leads its own group (every CLI started by _run_process
        does: start_new_session=True). Catches grandchildren that were re-parented to launchd/init and that a
        psutil children() walk can no longer see. Never touches the Director's own group."""
        try:
            pgid = os.getpgid(pid)
            if pgid != pid or pgid == os.getpgrp():
                return
            os.killpg(pgid, getattr(signal, "SIGKILL", 9))
        except (ProcessLookupError, PermissionError, OSError) as e:
            logger.debug(f"killpg on PID {pid} skipped: {e}")

    @staticmethod
    def kill_process_tree(pid: int) -> bool:
        """
        Kills process and all its children.
        Windows: taskkill /PID <pid> /T /F first, psutil cleanup after.
        macOS/Linux: snapshot the descendants with psutil, SIGKILL the process group, then SIGKILL the snapshot
        (taskkill does not exist there).
        """
        if not psutil.pid_exists(pid):
            return True

        # 1. Primary on Windows: taskkill takes the whole tree down in one call
        snapshot: List[psutil.Process] = []
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    shell=False,
                    timeout=5
                )
            except Exception as e:
                logger.warning(f"taskkill failed on PID {pid}: {e}")
        else:
            try:
                snapshot = psutil.Process(pid).children(recursive=True)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                snapshot = []
            ProcessTreeRunner._kill_posix_group(pid)

        # 2. Safety cleanup with psutil. The snapshot is killed even when the leader is already gone (the run thread
        #    may have reaped it right after the group kill): a grandchild that started its own session survives killpg.
        for child in snapshot:
            try:
                child.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        try:
            if psutil.pid_exists(pid):
                p = psutil.Process(pid)
                for child in p.children(recursive=True):
                    try:
                        child.kill()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                p.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

        time.sleep(0.1)
        if os.name == "nt":
            return not psutil.pid_exists(pid)
        return ProcessTreeRunner._is_gone(pid)

    @classmethod
    def _abort_run(cls, process, pid: int) -> None:
        """The Director is leaving this run (exception / signal): untrack the CLI and take its whole tree down."""
        with _ACTIVE_LOCK:
            _ACTIVE.pop(pid, None)
        cls.kill_process_tree(pid)
        try:
            process.wait(timeout=2.0)
        except Exception:
            pass

    @classmethod
    def run(
        cls,
        argv: List[str],
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: float = 300.0,
        no_output_timeout: Optional[float] = None,
        heartbeat_interval: float = 30.0,
        on_heartbeat: Optional[Callable[[int, float], None]] = None,
        stdin_data: Optional[str] = None
    ) -> ProcessResult:
        """Every AI CLI call is written to the work ledger (core.usage) around the real execution; ledger problems
        never affect the call itself."""
        from core.env_utils import claude_enabled
        if argv and ntpath.basename(str(argv[0])).lower().split(".")[0] == "claude" and not claude_enabled():
            raise RuntimeError("Claude is disabled in config.yaml (claude.enabled: false)")
        row_id = None
        try:
            from core import cli_prefs
            argv = cli_prefs.apply(argv)             # per-role model / reasoning effort (config.yaml `models:`)
        except Exception:
            pass
        try:
            from core import usage
            if usage.provider_of(argv[0] if argv else "") and not cls._guarded(argv):
                row_id = usage.call_started(argv, stdin_data)
        except Exception:
            row_id = None
        try:
            result = cls._run_process(argv, cwd=cwd, env=env, timeout=timeout, no_output_timeout=no_output_timeout,
                                      heartbeat_interval=heartbeat_interval, on_heartbeat=on_heartbeat,
                                      stdin_data=stdin_data)
        except BaseException as exc:
            try:
                from core import usage
                usage.call_failed(row_id, exc)
            except Exception:
                pass
            raise
        try:
            from core import usage
            usage.call_finished(row_id, argv, stdin_data, result)
        except Exception:
            pass
        try:
            from core import cli_prefs
            cli_prefs.note_result(argv, result.exit_code, result.stdout, result.stderr)
        except Exception:
            pass
        return result

    @staticmethod
    def _guarded(argv: List[str]) -> bool:
        """A real AI CLI that the unit-test guard is about to refuse: nothing ran, nothing to record."""
        return os.environ.get("DIRECTOR_TESTING") == "1" and os.environ.get("DIRECTOR_ALLOW_REAL_CLI") != "1"

    @classmethod
    def _run_process(
        cls,
        argv: List[str],
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: float = 300.0,
        no_output_timeout: Optional[float] = None,
        heartbeat_interval: float = 30.0,
        on_heartbeat: Optional[Callable[[int, float], None]] = None,
        stdin_data: Optional[str] = None
    ) -> ProcessResult:
        """
        Executes a CLI command via Popen (shell=False).
        Orchestrator tracks the PID and ensures hard timeout and hang protection.
        """
        # Unit-test guard: under DIRECTOR_TESTING=1 a real Codex/Claude/Antigravity CLI is never launched unless the
        # test explicitly opted in (integration_cli marker sets DIRECTOR_ALLOW_REAL_CLI=1). This prevents mock tests
        # from consuming real quota or hanging for the full CLI timeout.
        if os.environ.get("DIRECTOR_TESTING") == "1" and os.environ.get("DIRECTOR_ALLOW_REAL_CLI") != "1":
            base = ntpath.basename(str(argv[0])).lower() if argv else ""
            if base in REAL_CLI_BASENAMES:
                cls.blocked_real_cli_calls.append(list(argv))
                raise RealCliCallDuringUnitTest(
                    f"REAL_CLI_CALL_DURING_UNIT_TEST: refusing to launch {base} while DIRECTOR_TESTING=1 "
                    f"(use @pytest.mark.integration_cli for real-CLI tests)"
                )

        install_termination_handlers()            # no-op when already installed / off the main thread / on Windows
        start_time = time.time()
        last_output_time = [start_time]
        last_heartbeat_time = [start_time]
        stdout_chunks: List[str] = []
        stderr_chunks: List[str] = []

        logger.info(f"[ProcessTreeRunner] Starting: {argv} (cwd={cwd}, timeout={timeout}s)")

        # Start process with shell=False
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            shell=False,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            # own session/process group on macOS/Linux so the whole tree can be killed by group (Windows: taskkill /T)
            start_new_session=(os.name != "nt"),
        )
        pid = process.pid
        with _ACTIVE_LOCK:
            _ACTIVE[pid] = str(argv[0])

        if stdin_data is not None:
            try:
                process.stdin.write(stdin_data)
                process.stdin.flush()
                process.stdin.close()
            except Exception as e:
                logger.warning(f"[ProcessTreeRunner] Failed to write to stdin: {e}")
            except BaseException:
                cls._abort_run(process, pid)       # Ctrl-C while a large prompt is still being written
                raise

        def _reader(pipe, chunk_list):
            try:
                for line in iter(pipe.readline, ""):
                    chunk_list.append(line)
                    last_output_time[0] = time.time()
                pipe.close()
            except Exception:
                pass

        out_thread = threading.Thread(target=_reader, args=(process.stdout, stdout_chunks), daemon=True)
        err_thread = threading.Thread(target=_reader, args=(process.stderr, stderr_chunks), daemon=True)
        out_thread.start()
        err_thread.start()

        timed_out = False
        timeout_reason = None

        try:
            while True:
                # Check if process naturally finished
                ret = process.poll()
                if ret is not None:
                    break

                now = time.time()
                elapsed = now - start_time

                # 1. Heartbeat check (every 30s)
                if (now - last_heartbeat_time[0]) >= heartbeat_interval:
                    last_heartbeat_time[0] = now
                    logger.info(f"[Heartbeat] PID {pid} running for {elapsed:.1f}s")
                    if on_heartbeat:
                        try:
                            on_heartbeat(pid, elapsed)
                        except Exception:
                            pass

                # 2. Hard timeout check
                if elapsed >= timeout:
                    timed_out = True
                    timeout_reason = f"HARD_TIMEOUT: Exceeded {timeout}s"
                    logger.error(f"[ProcessTreeRunner] PID {pid} exceeded hard timeout ({timeout}s). Terminating process tree...")
                    break

                # 3. No-output timeout check
                if no_output_timeout and (now - last_output_time[0]) >= no_output_timeout:
                    timed_out = True
                    timeout_reason = f"NO_OUTPUT_TIMEOUT: No output for {no_output_timeout}s"
                    logger.error(f"[ProcessTreeRunner] PID {pid} produced no output for {no_output_timeout}s. Terminating process tree...")
                    break

                time.sleep(0.05)
        except BaseException:
            # Ctrl-C / SystemExit in the Director: the CLI has its own session on macOS/Linux, so the terminal's
            # SIGINT no longer reaches it. Take its tree down before propagating.
            cls._abort_run(process, pid)
            raise

        duration_sec = round(time.time() - start_time, 3)
        with _ACTIVE_LOCK:
            _ACTIVE.pop(pid, None)

        if timed_out:
            # Terminate the entire process tree (see kill_process_tree)
            cls.kill_process_tree(pid)

            # Confirm process.poll() is not None
            poll_deadline = time.time() + 2.0
            while time.time() < poll_deadline:
                if process.poll() is not None:
                    break
                time.sleep(0.05)

            if process.poll() is None:
                # Force kill if still somehow running
                try:
                    process.kill()
                except Exception:
                    pass
                if process.poll() is None:
                    raise ProcessKillFailedError(f"PROCESS_KILL_FAILED: Failed to terminate PID {pid}")

            out_thread.join(timeout=0.5)
            err_thread.join(timeout=0.5)

            return ProcessResult(
                exit_code=process.poll(),
                stdout="".join(stdout_chunks),
                stderr="".join(stderr_chunks),
                timed_out=True,
                duration_sec=duration_sec,
                pid=pid,
                timeout_reason=timeout_reason
            )

        out_thread.join(timeout=1.0)
        err_thread.join(timeout=1.0)

        return ProcessResult(
            exit_code=process.poll(),
            stdout="".join(stdout_chunks),
            stderr="".join(stderr_chunks),
            timed_out=False,
            duration_sec=duration_sec,
            pid=pid,
            timeout_reason=None
        )


def _terminate_handler(signum, frame):
    """SIGTERM/SIGHUP to the Director (kill, launchd stop, closed terminal): the CLIs are in their own sessions and
    would survive the default action, so take them down first, then die by the same signal."""
    try:
        ProcessTreeRunner.kill_active()
    finally:
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)


def install_termination_handlers() -> bool:
    """POSIX only, main thread only, and only for signals that still have the default action (an application's own
    handler is never replaced). Returns True when at least one handler was installed."""
    if os.name == "nt" or threading.current_thread() is not threading.main_thread():
        return False
    installed = False
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        try:
            if sig is not None and signal.getsignal(sig) == signal.SIG_DFL:
                signal.signal(sig, _terminate_handler)
                installed = True
        except (ValueError, OSError):
            continue
    return installed


if os.name != "nt":
    # POSIX CLIs live in their own session, so nothing else stops them when the Director exits normally or by signal.
    atexit.register(ProcessTreeRunner.kill_active)
    install_termination_handlers()
