"""macOS/POSIX companion lifecycle: launcher scripts, PID/port/log handling, SIGTERM stop, folder picker,
case-insensitive project paths and Finder metadata. Nothing here touches the real data/ directory or port 8081."""
import importlib.util
import os
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import companion_server
from core import bootstrap
from core.greenfield import PROJECT_TYPE_EXISTING, PROJECT_TYPE_GREENFIELD, assess_project_type

REPO = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX launchers (macOS/Linux)")

FAKE_SERVER = textwrap.dedent('''
    import os, signal, sys, time
    port = int(os.environ["FAKE_PORT"])
    if "--login-url" in sys.argv:
        print("http://127.0.0.1:%d/?token=t" % port)
        sys.exit(0)
    mode = os.environ.get("FAKE_MODE", "ok")
    if mode == "fail":
        sys.stderr.write("boom: cannot bind\\n")
        sys.exit(1)
    if mode == "ignore-term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    import socket
    listener = socket.socket()
    listener.bind(("127.0.0.1", port))
    listener.listen()
    print("AI DEV × SOLOMON http://127.0.0.1:%d" % port, flush=True)
    while True:
        time.sleep(0.1)
''')


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def lifecycle(tmp_path, monkeypatch):
    """scripts/companion_lifecycle.py pointed at a throw-away root whose companion_server.py is a stub."""
    pytest.importorskip("psutil")
    pytest.importorskip("fcntl")
    spec = importlib.util.spec_from_file_location("companion_lifecycle_under_test", REPO / "scripts" / "companion_lifecycle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "checkout"
    (root / "data").mkdir(parents=True)
    (root / "companion_server.py").write_text(FAKE_SERVER, encoding="utf-8")
    for name, value in dict(ROOT=root, SERVER=root / "companion_server.py", DATA=root / "data",
                            PID_FILE=root / "data" / "companion.pid", STDOUT=root / "data" / "companion.log",
                            STDERR=root / "data" / "companion.err", START_TIMEOUT=10, STOP_TIMEOUT=5).items():
        monkeypatch.setattr(module, name, value)
    monkeypatch.setenv("FAKE_PORT", str(free_port()))
    monkeypatch.setenv("FAKE_MODE", "ok")
    yield module
    leftover = module.recorded_companion()
    if leftover:
        leftover.kill()


@posix_only
def test_start_then_stop_cleans_up_pid_and_process(lifecycle, capsys):
    import psutil
    lifecycle.start()
    pid = int(lifecycle.PID_FILE.read_text())
    assert psutil.pid_exists(pid) and lifecycle.recorded_companion().pid == pid
    assert "http://127.0.0.1:" in capsys.readouterr().out
    lifecycle.start()                                   # idempotent: no second server
    assert int(lifecycle.PID_FILE.read_text()) == pid and "already running" in capsys.readouterr().out
    lifecycle.stop()
    assert not psutil.pid_exists(pid) and not lifecycle.PID_FILE.exists()


@posix_only
def test_second_start_links_to_the_port_the_running_server_really_uses(lifecycle, monkeypatch, capsys):
    started_on = os.environ["FAKE_PORT"]
    lifecycle.start()
    capsys.readouterr()
    monkeypatch.setenv("FAKE_PORT", str(free_port()))   # e.g. AI_DEV_COMPANION_PORT differs from the first start
    lifecycle.start()
    out = capsys.readouterr().out
    assert "already running" in out and f"http://127.0.0.1:{started_on}/?token=" in out


@posix_only
def test_start_failure_shows_server_error_and_leaves_no_pid(lifecycle):
    os.environ["FAKE_MODE"] = "fail"
    with pytest.raises(RuntimeError, match="boom: cannot bind"):
        lifecycle.start()
    assert not lifecycle.PID_FILE.exists()


@posix_only
def test_start_refuses_a_port_another_program_holds(lifecycle):
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", int(os.environ["FAKE_PORT"])))
        holder.listen()
        with pytest.raises(RuntimeError, match="already in use.*AI_DEV_COMPANION_PORT"):
            lifecycle.start()
    assert not lifecycle.PID_FILE.exists() and not lifecycle.STDOUT.exists()


@posix_only
def test_start_keeps_previous_logs_for_post_mortem(lifecycle):
    lifecycle.STDERR.write_text("previous failure", encoding="utf-8")
    lifecycle.start()
    assert lifecycle.STDERR.with_name("companion.err.1").read_text(encoding="utf-8") == "previous failure"


@posix_only
def test_stop_never_touches_a_reused_pid(lifecycle, capsys):
    import psutil
    lifecycle.PID_FILE.write_text(f"{os.getpid()}\n")   # the pid now belongs to an unrelated program (this test)
    lifecycle.stop()
    assert "No recorded" in capsys.readouterr().out
    assert psutil.pid_exists(os.getpid()) and not lifecycle.PID_FILE.exists()


@posix_only
def test_stop_escalates_to_kill_when_sigterm_is_ignored(lifecycle, monkeypatch):
    import psutil
    os.environ["FAKE_MODE"] = "ignore-term"
    monkeypatch.setattr(lifecycle, "STOP_TIMEOUT", 1)
    lifecycle.start()
    pid = int(lifecycle.PID_FILE.read_text())
    lifecycle.stop()
    assert not psutil.pid_exists(pid) and not lifecycle.PID_FILE.exists()


@posix_only
def test_recorded_companion_survives_access_denied(lifecycle, monkeypatch):
    import psutil
    lifecycle.PID_FILE.write_text("12345\n")
    def denied(pid):
        raise psutil.AccessDenied(pid)
    monkeypatch.setattr(lifecycle.psutil, "Process", denied)
    assert lifecycle.recorded_companion() is None


@posix_only
def test_missing_psutil_gives_install_hint_not_a_traceback():
    # -S drops site-packages, so psutil cannot be imported - what a bare system python3 looks like.
    out = subprocess.run([sys.executable, "-S", str(REPO / "scripts" / "companion_lifecycle.py"), "start"],
                         capture_output=True, text=True)
    assert out.returncode != 0 and "Traceback" not in out.stderr
    assert "psutil is missing" in out.stderr and "requirements.txt" in out.stderr


@posix_only
@pytest.mark.parametrize("shell", ["sh", "bash", "zsh"])
@pytest.mark.parametrize("script,action", [("start-companion.sh", "start"), ("stop-companion.sh", "stop")])
def test_launchers_run_the_lifecycle_from_the_repo_root_even_when_symlinked(tmp_path, shell, script, action):
    if not shutil.which(shell):
        pytest.skip(shell + " not installed")
    stub = tmp_path / "py"
    stub.write_text('#!/bin/sh\necho "cwd=$(pwd -P) args=$*"\n')
    stub.chmod(0o755)
    link = tmp_path / "bin dir" / "linked"
    link.parent.mkdir()
    link.symlink_to(REPO / script)
    out = subprocess.run([shell, str(link)], capture_output=True, text=True, cwd=tmp_path,
                         env={**os.environ, "PYTHON": str(stub)})
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"cwd={REPO.resolve()} args=scripts/companion_lifecycle.py {action}"


@posix_only
def test_companion_port_env_override(monkeypatch):
    monkeypatch.delenv("AI_DEV_COMPANION_PORT", raising=False)
    assert companion_server.companion_port({"port": 9123}) == 9123
    assert companion_server.companion_port({}) == 8081
    monkeypatch.setenv("AI_DEV_COMPANION_PORT", "18081")
    assert companion_server.companion_port({"port": 9123}) == 18081
    assert companion_server.login_url().startswith("http://127.0.0.1:18081/?token=")
    for bad in ("http", "0", "65536", "\u00b2", "-1"):          # never a traceback, never port 0 in a login link
        monkeypatch.setenv("AI_DEV_COMPANION_PORT", bad)
        with pytest.raises(SystemExit, match="AI_DEV_COMPANION_PORT"):
            companion_server.companion_port({})


def test_companion_port_env_is_ignored_on_windows(monkeypatch):
    monkeypatch.setenv("AI_DEV_COMPANION_PORT", "18081")
    monkeypatch.setattr(companion_server.os, "name", "nt")
    assert companion_server.companion_port({"port": 9123}) == 9123      # the .ps1 launchers only know companion.json


@posix_only
def test_sigterm_closes_the_real_server_gracefully(tmp_path, monkeypatch):
    """stop-companion sends SIGTERM; the server must leave serve_forever() and print its stop line (exit 0)."""
    token = tmp_path / "token"
    token.write_text("t")
    code = ("import companion_server as c, pathlib\n"
            f"c.token_file = lambda: pathlib.Path({str(token)!r})\n"
            "c.run()\n")
    monkeypatch.setenv("AI_DEV_COMPANION_PORT", str(free_port()))
    child = subprocess.Popen([sys.executable, "-c", code], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    try:
        assert child.stdout.readline().startswith("AI DEV × SOLOMON http://127.0.0.1:")
        child.send_signal(signal.SIGTERM)
        out, err = child.communicate(timeout=20)
    finally:
        if child.poll() is None:
            child.kill()
    assert child.returncode == 0, err
    assert "stopped (system stop)" in out


@pytest.fixture
def macos(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []
    def fake_run(command, **kwargs):
        calls.append(command)
        return fake_run.result(command)
    monkeypatch.setattr(companion_server.subprocess, "run", fake_run)
    fake_run.calls = calls
    return fake_run


def test_pick_folder_uses_osascript_on_macos_and_strips_the_newline(macos):
    macos.result = lambda c: SimpleNamespace(returncode=0, stdout="/Users/me/한글 프로젝트/\n".encode("utf-8"), stderr=b"")
    assert companion_server.pick_folder("/Users/me") == {"path": "/Users/me/한글 프로젝트/"}
    command = macos.calls[0]
    assert command[0] == "/usr/bin/osascript" and command[1].endswith("pick_folder.applescript") and command[2] == "/Users/me"


def test_pick_folder_cancel_is_an_empty_path_not_an_error(macos):
    macos.result = lambda c: SimpleNamespace(returncode=0, stdout=b"\n", stderr=b"")
    assert companion_server.pick_folder() == {"path": ""}


def test_pick_folder_reports_dialog_failures(macos, caplog):
    macos.result = lambda c: SimpleNamespace(returncode=1, stdout=b"", stderr="execution error: no user interaction (-1713)".encode())
    with caplog.at_level("WARNING", logger="director.companion"):
        assert "error" in companion_server.pick_folder()
    assert "-1713" in caplog.text                       # the reason reaches the log, not only a generic message

    def missing(command):
        raise FileNotFoundError(command[0])
    macos.result = missing
    assert "error" in companion_server.pick_folder()    # no osascript (e.g. stripped-down environment)
    macos.result = lambda c: SimpleNamespace(returncode=0, stdout=b"\xff\xfe", stderr=b"")
    assert "error" in companion_server.pick_folder()    # undecodable output must not become a 500


def test_pick_folder_uses_tk_helper_elsewhere(monkeypatch, macos):
    monkeypatch.setattr(sys, "platform", "linux")
    macos.result = lambda c: SimpleNamespace(returncode=0, stdout=b'{"path": "/srv/p"}', stderr=b"")
    assert companion_server.pick_folder("/srv") == {"path": "/srv/p"}
    assert macos.calls[0][1].endswith("pick_folder.py")


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("osacompile"), reason="needs macOS osacompile")
def test_applescript_compiles(tmp_path):
    out = subprocess.run(["osacompile", "-o", str(tmp_path / "pick.scpt"), str(REPO / "scripts" / "pick_folder.applescript")],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


def _other_case(path: Path) -> Path:
    return Path(str(path).swapcase())


@pytest.mark.skipif(not _other_case(bootstrap.SOURCE_ROOT).exists(), reason="case-sensitive filesystem")
def test_control_root_and_home_are_protected_even_when_typed_in_another_case(monkeypatch):
    """APFS (the macOS default) is case-insensitive: '/USERS/me/ai-dev-director' is the control root."""
    with pytest.raises(ValueError, match="ai-dev-director"):
        bootstrap.prepare_project(_other_case(bootstrap.SOURCE_ROOT))
    with pytest.raises(ValueError, match="ai-dev-director"):
        bootstrap.prepare_project(_other_case(bootstrap.SOURCE_ROOT / "core"))
    with pytest.raises(ValueError, match="상위 폴더"):
        bootstrap.prepare_project(_other_case(bootstrap.SOURCE_ROOT.parent))
    with pytest.raises(ValueError, match="상위 폴더"):
        bootstrap.prepare_project(_other_case(Path.home()))


def test_tilde_path_expands_to_home_instead_of_creating_a_tilde_folder(tmp_path, monkeypatch):
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir(); cwd.mkdir()
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.chdir(cwd)
    assert Path(bootstrap.prepare_project("~/proj")) == (home / "proj").resolve()
    assert not (cwd / "~").exists()


def test_missing_git_is_a_readable_error(tmp_path, monkeypatch):
    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")
    monkeypatch.setattr(bootstrap.subprocess, "run", no_git)
    with pytest.raises(ValueError, match="git을 찾을 수 없습니다"):
        bootstrap.git(tmp_path, "status")


def _empty_repo(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    for args in (["init"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"],
                 ["commit", "--allow-empty", "-m", "initial"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo


def _kind(repo):
    return assess_project_type(str(repo), user_explicit_new_project=True)["project_type"]


def test_finder_metadata_does_not_make_a_new_project_existing(tmp_path):
    repo = _empty_repo(tmp_path)
    assert _kind(repo) == PROJECT_TYPE_GREENFIELD
    (repo / ".DS_Store").write_bytes(b"\0")
    (repo / ".Spotlight-V100").mkdir()
    (repo / ".Spotlight-V100" / "Store-V2").write_bytes(b"\0")
    (repo / "notes.txt").write_text("x")                 # real content is still classified
    assert _kind(repo) == PROJECT_TYPE_EXISTING
    (repo / "notes.txt").unlink()
    assert _kind(repo) == PROJECT_TYPE_GREENFIELD


def test_real_files_that_only_share_a_metadata_name_stay_classified(tmp_path):
    repo = _empty_repo(tmp_path)
    (repo / ".Trashes").write_text("not a directory")            # a regular file, not Finder's folder
    assert _kind(repo) == PROJECT_TYPE_EXISTING
    (repo / ".Trashes").unlink()
    nested = repo / "examples" / ".AppleDouble"
    nested.mkdir(parents=True)
    (nested / "app.py").write_text("print('real source')")      # no sibling examples/app.py: not AppleDouble
    assessed = assess_project_type(str(repo), user_explicit_new_project=True)
    assert assessed["project_type"] == PROJECT_TYPE_EXISTING
    assert "examples/.AppleDouble/app.py" in assessed["meaningful_source_files"]
    (repo / "examples" / "app.py").write_text("x = 1")           # now it is the header of a real sibling
    (nested / "app.py").write_bytes(b"\0")
    assessed = assess_project_type(str(repo), user_explicit_new_project=True)
    assert "examples/.AppleDouble/app.py" not in assessed["meaningful_source_files"]
    (repo / "docs").mkdir()
    (repo / "docs" / ".Spotlight-V100").mkdir()                  # only a top-level volume folder is metadata
    (repo / "docs" / ".Spotlight-V100" / "real.txt").write_text("x")
    assert "docs/.Spotlight-V100/real.txt" in assess_project_type(str(repo), user_explicit_new_project=True)["other_files"]


def test_appledouble_counts_only_next_to_its_real_file(tmp_path):
    repo = _empty_repo(tmp_path)
    (repo / "._stray").write_bytes(b"\0")
    assert _kind(repo) == PROJECT_TYPE_EXISTING          # unexplained file: fail closed
    (repo / "._stray").unlink()
    (repo / "README.md").write_text("x")
    (repo / "._README.md").write_bytes(b"\0")
    assert _kind(repo) == PROJECT_TYPE_GREENFIELD


@pytest.mark.skipif(os.name == "nt", reason="symlink privileges")
def test_a_symlink_named_ds_store_is_not_waved_through(tmp_path):
    repo = _empty_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.write_text("secret")
    (repo / ".DS_Store").symlink_to(outside)
    assessed = assess_project_type(str(repo), user_explicit_new_project=True)
    assert assessed["project_type"] == PROJECT_TYPE_EXISTING and ".DS_Store" in assessed["unsafe_entries"]
