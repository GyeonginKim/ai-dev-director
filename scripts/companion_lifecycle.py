"""Start and stop the local companion from the POSIX shell launchers (macOS, Linux)."""

import fcntl
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

try:
    import psutil
except ImportError:
    sys.exit("psutil is missing for " + sys.executable + ".\n"
             "Create the virtual environment first:\n"
             "  python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt\n"
             "(or point PYTHON at an interpreter that has the requirements installed)")


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "companion_server.py"
DATA = ROOT / "data"
PID_FILE = DATA / "companion.pid"
STDOUT = DATA / "companion.log"
STDERR = DATA / "companion.err"
READY_PREFIX = "AI DEV × SOLOMON http://127.0.0.1:"
START_TIMEOUT = 30      # a cold start byte-compiles every module first
STOP_TIMEOUT = 10       # SIGTERM lets the server close its socket; SIGKILL only after this


def recorded_companion():
    """The process in the PID file, only while it is still this checkout's companion_server.py."""
    try:
        pid = int(PID_FILE.read_text(encoding="ascii").strip())
        if pid <= 0:
            return None
        process = psutil.Process(pid)
        args = process.cmdline()
        if len(args) >= 2 and args[1] in (str(SERVER), SERVER.name):
            if args[1] == str(SERVER) or Path(process.cwd()).resolve() == ROOT:
                return process
    except (OSError, ValueError, psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        pass            # missing/garbled PID file, dead process, or a PID reused by another user's process
    return None


def listening_port(process):
    """The port a running companion really listens on (None when the OS will not tell us)."""
    try:
        sockets = getattr(process, "net_connections", None) or process.connections
        for conn in sockets(kind="inet"):
            if conn.status == psutil.CONN_LISTEN:
                return conn.laddr.port
    except (psutil.Error, OSError):
        pass
    return None


def port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def tail(path, lines=8):
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-lines:])
    except OSError:
        return ""


def keep_previous_logs():
    for log in (STDOUT, STDERR):
        if log.exists():
            os.replace(log, log.with_name(log.name + ".1"))


def start():
    command = [sys.executable, str(SERVER)]
    existing = recorded_companion()
    link = subprocess.check_output(command + ["--login-url"], cwd=ROOT, text=True).strip()
    if existing:
        # The environment may name another port than the one this process was started with: link to the real one.
        real = listening_port(existing)
        if real and urlsplit(link).port != real:
            link = urlsplit(link)._replace(netloc=f"127.0.0.1:{real}").geturl()
        print(f"AI DEV companion already running (PID {existing.pid})")
    else:
        PID_FILE.unlink(missing_ok=True)
        port = urlsplit(link).port
        if port and port_in_use(port):
            raise RuntimeError(f"Port {port} is already in use by another program (another checkout's companion?). "
                               f"Stop it, or start with AI_DEV_COMPANION_PORT set to a free port.")
        keep_previous_logs()
        with STDOUT.open("w", encoding="utf-8") as stdout, STDERR.open("w", encoding="utf-8") as stderr:
            # The log is read back as UTF-8 (the ready line and Korean messages), whatever the user's locale is.
            process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                       env={**os.environ, "PYTHONIOENCODING": "utf-8"}, start_new_session=True)
        try:
            deadline = time.monotonic() + START_TIMEOUT
            with STDOUT.open(encoding="utf-8") as log:
                while process.poll() is None and time.monotonic() < deadline:
                    if log.readline().startswith(READY_PREFIX):
                        PID_FILE.write_text(f"{process.pid}\n", encoding="ascii")
                        print(f"AI DEV companion started (PID {process.pid})")
                        break
                    time.sleep(0.05)
                else:
                    reason = tail(STDERR) or "no error output"
                    raise RuntimeError(f"Companion did not start. See {STDERR}\n{reason}")
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise
    print(f"Login link (once per browser): {link}")


def stop():
    process = recorded_companion()
    if not process:
        PID_FILE.unlink(missing_ok=True)
        print("No recorded AI DEV companion is running.")
        return
    try:
        process.terminate()
        try:
            process.wait(timeout=STOP_TIMEOUT)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(timeout=STOP_TIMEOUT)
    except psutil.NoSuchProcess:
        pass
    PID_FILE.unlink(missing_ok=True)
    print("AI DEV companion stopped; records and worktrees preserved.")


if __name__ == "__main__":
    actions = {"start": start, "stop": stop}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        sys.exit("Usage: companion_lifecycle.py start|stop")
    DATA.mkdir(exist_ok=True)
    try:
        with (DATA / "companion.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            actions[sys.argv[1]]()
    except (OSError, psutil.Error, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
