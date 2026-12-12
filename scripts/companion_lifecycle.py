"""Start and stop the local companion from the POSIX shell launchers."""

import fcntl
import subprocess
import sys
import time
from pathlib import Path

import psutil


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "companion_server.py"
DATA = ROOT / "data"
PID_FILE = DATA / "companion.pid"
STDOUT = DATA / "companion.log"
STDERR = DATA / "companion.err"
READY_PREFIX = "AI DEV × SOLOMON http://127.0.0.1:"


def recorded_companion():
    try:
        pid = int(PID_FILE.read_text(encoding="ascii").strip())
        if pid <= 0:
            return None
        process = psutil.Process(pid)
        args = process.cmdline()
        if len(args) >= 2 and args[1] in (str(SERVER), SERVER.name):
            if args[1] == str(SERVER) or Path(process.cwd()).resolve() == ROOT:
                return process
    except (FileNotFoundError, ValueError, psutil.NoSuchProcess):
        pass
    return None


def start():
    command = [sys.executable, str(SERVER)]
    existing = recorded_companion()
    link = subprocess.check_output(command + ["--login-url"], cwd=ROOT, text=True).strip()
    if existing:
        print(f"AI DEV companion already running (PID {existing.pid})")
    else:
        PID_FILE.unlink(missing_ok=True)
        with STDOUT.open("w") as stdout, STDERR.open("w") as stderr:
            process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL,
                                       stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            deadline = time.monotonic() + 10
            with STDOUT.open(encoding="utf-8") as log:
                while process.poll() is None and time.monotonic() < deadline:
                    if log.readline().startswith(READY_PREFIX):
                        PID_FILE.write_text(f"{process.pid}\n", encoding="ascii")
                        print(f"AI DEV companion started (PID {process.pid})")
                        break
                    time.sleep(0.05)
                else:
                    raise RuntimeError(f"Companion did not start. See {STDERR}")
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
        process.wait(timeout=5)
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
