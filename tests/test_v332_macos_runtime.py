"""macOS (darwin/arm64) runtime branches: process-tree kill, CLI discovery, PATH and verification command parsing.

Every platform branch is exercised on any OS (os.name is patched where the branch is Windows-only); the tests that
need real POSIX sessions, process groups or signals are skipped on Windows. Tests that pin new behaviour fail on the
code before this change; the Windows cases pin behaviour that was already there and must keep passing.
"""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

import core.env_utils as eu
import core.process_runner as pr
import core.verifier as vf
from core import usage

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs POSIX sessions and process groups")


def _wait(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


# ------------------------------------------------------------------ process tree
@posix_only
def test_cli_runs_in_its_own_session_so_it_can_be_killed_as_a_group():
    res = pr.ProcessTreeRunner.run(
        [sys.executable, "-c", "import os; print(os.getpgid(0) == os.getpid(), os.getsid(0) == os.getpid())"],
        timeout=20)
    assert res.stdout.split() == ["True", "True"]


def test_windows_start_keeps_the_parent_session(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def fake_popen(argv, **kw):
        seen.update(kw)
        raise Stop

    monkeypatch.setattr(pr.os, "name", "nt")
    monkeypatch.setattr(pr.subprocess, "Popen", fake_popen)
    with pytest.raises(Stop):
        pr.ProcessTreeRunner._run_process([sys.executable, "-c", "pass"])
    assert seen["start_new_session"] is False and seen["shell"] is False


@posix_only
def test_timeout_kills_a_grandchild_that_was_reparented_to_init():
    """The middle process exits, so psutil.children() can no longer reach the sleeper (parent pid 1 on macOS/Linux);
    only the process-group kill takes it down."""
    middle = ("import subprocess, sys; "
              "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
              "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(p.pid, flush=True)")
    top = ("import subprocess, sys, time; "
           f"out = subprocess.run([sys.executable, '-c', {middle!r}], capture_output=True, text=True).stdout.strip(); "
           "print('ORPHAN', out, flush=True); time.sleep(60)")
    res = pr.ProcessTreeRunner.run([sys.executable, "-c", top], timeout=3.0, heartbeat_interval=1.0)
    assert res.timed_out
    orphan = int(next(ln for ln in res.stdout.splitlines() if ln.startswith("ORPHAN")).split()[1])
    assert _wait(lambda: pr.ProcessTreeRunner._is_gone(orphan)), f"orphaned grandchild {orphan} survived the tree kill"


@posix_only
def test_kill_process_tree_reports_success_for_an_unreaped_zombie():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        assert pr.ProcessTreeRunner.kill_process_tree(proc.pid) is True   # still a zombie: nobody has wait()ed yet
    finally:
        proc.kill()
        proc.wait()


@posix_only
def test_is_gone_treats_a_zombie_as_dead_and_a_live_process_as_alive():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        assert _wait(lambda: psutil.pid_exists(proc.pid) and psutil.Process(proc.pid).status() == psutil.STATUS_ZOMBIE)
        assert psutil.pid_exists(proc.pid)
        assert pr.ProcessTreeRunner._is_gone(proc.pid) is True
    finally:
        proc.wait()
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert pr.ProcessTreeRunner._is_gone(live.pid) is False
    finally:
        live.kill()
        live.wait()
    assert pr.ProcessTreeRunner._is_gone(live.pid) is True       # reaped: no such process


@posix_only
def test_a_grandchild_in_its_own_session_dies_even_if_the_leader_is_reaped_first(monkeypatch):
    """kill_active (dashboard thread) vs the run thread: once the leader is reaped, the psutil snapshot taken before
    the group kill must still be killed; a grandchild with its own session is not reached by killpg."""
    child_code = ("import subprocess, sys, time; "
                  "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True); "
                  "print(p.pid, flush=True); time.sleep(60)")
    leader = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE, text=True,
                              start_new_session=True)
    try:
        grandchild = int(leader.stdout.readline())
        real_group_kill = pr.ProcessTreeRunner._kill_posix_group

        def group_kill_then_reap(pid):
            real_group_kill(pid)
            leader.wait()                                  # the run thread's poll() reaps the leader right here
        monkeypatch.setattr(pr.ProcessTreeRunner, "_kill_posix_group", staticmethod(group_kill_then_reap))
        pr.ProcessTreeRunner.kill_process_tree(leader.pid)
        assert _wait(lambda: pr.ProcessTreeRunner._is_gone(grandchild)), "snapshot grandchild survived"
    finally:
        leader.kill()
        leader.wait()
        leader.stdout.close()


def _director_with_cli(tmp_path, run_kwargs=""):
    """A Director process (own session) that runs a sleeping CLI through ProcessTreeRunner.run; returns
    (director Popen, cli pid) once the CLI is up and the Director is in its wait loop."""
    pid_file = tmp_path / "cli.pid"
    cli_code = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
        "from core.process_runner import ProcessTreeRunner\n"
        f"ProcessTreeRunner.run([sys.executable, '-c', {cli_code!r}], timeout=120{run_kwargs})\n", encoding="utf-8")
    director = subprocess.Popen([sys.executable, str(driver)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    assert _wait(lambda: pid_file.exists() and pid_file.read_text().isdigit(), 20), "CLI never started"
    time.sleep(0.3)
    return director, int(pid_file.read_text())


@posix_only
@pytest.mark.parametrize("sig_name,run_kwargs", [
    ("SIGINT", ""),
    ("SIGTERM", ""),
    ("SIGHUP", ""),
    ("SIGINT", ", stdin_data='x' * 30_000_000"),      # the CLI never reads stdin: the Director is stuck writing it
    ("SIGTERM", ", stdin_data='x' * 30_000_000"),
])
def test_a_signal_to_the_director_takes_the_cli_down_with_it(tmp_path, sig_name, run_kwargs):
    """The CLI has its own session, so neither the terminal's Ctrl-C nor a SIGTERM/SIGHUP to the Director reaches it;
    the Director must take it down itself."""
    director, cli_pid = _director_with_cli(tmp_path, run_kwargs)
    try:
        director.send_signal(getattr(signal, sig_name))
        director.wait(timeout=15)
        assert _wait(lambda: pr.ProcessTreeRunner._is_gone(cli_pid)), f"CLI outlived the {sig_name}'d Director"
    finally:
        director.kill()
        director.wait()
        if psutil.pid_exists(cli_pid):
            try:
                psutil.Process(cli_pid).kill()
            except psutil.Error:
                pass


def test_ctrl_c_while_writing_stdin_kills_the_cli_even_if_the_caller_keeps_running(monkeypatch):
    """The caller handles KeyboardInterrupt and goes on, so neither process exit nor atexit cleans up after it."""
    real_popen = subprocess.Popen
    spawned = []

    class Interrupted:
        def write(self, data):
            raise KeyboardInterrupt

    def popen(*a, **k):
        proc = real_popen(*a, **k)
        proc.stdin = Interrupted()
        spawned.append(proc)
        return proc
    monkeypatch.setattr(pr.subprocess, "Popen", popen)
    with pytest.raises(KeyboardInterrupt):
        pr.ProcessTreeRunner._run_process([sys.executable, "-c", "import time; time.sleep(60)"], stdin_data="prompt")
    try:
        assert _wait(lambda: spawned[0].poll() is not None), "CLI is still running after the interrupted stdin write"
        assert spawned[0].pid not in pr.active_processes()
    finally:
        if spawned[0].poll() is None:
            spawned[0].kill()
            spawned[0].wait()


@posix_only
def test_termination_handlers_leave_an_application_handler_alone(monkeypatch):
    sentinel = lambda signum, frame: None
    monkeypatch.setattr(pr.signal, "getsignal", lambda sig: sentinel)
    installed = []
    monkeypatch.setattr(pr.signal, "signal", lambda sig, h: installed.append(sig))
    assert pr.install_termination_handlers() is False and installed == []
    monkeypatch.setattr(pr.signal, "getsignal", lambda sig: pr.signal.SIG_DFL)
    assert pr.install_termination_handlers() is True
    assert set(installed) == {pr.signal.SIGTERM, pr.signal.SIGHUP}


def test_termination_handlers_are_not_installed_off_windows_main_thread(monkeypatch):
    calls = []
    monkeypatch.setattr(pr.signal, "signal", lambda sig, h: calls.append(sig))
    monkeypatch.setattr(pr.os, "name", "nt")
    assert pr.install_termination_handlers() is False
    monkeypatch.setattr(pr.os, "name", "posix")
    result = []
    t = pr.threading.Thread(target=lambda: result.append(pr.install_termination_handlers()))
    t.start()
    t.join()
    assert result == [False] and calls == []


def test_group_kill_never_signals_the_directors_own_group(monkeypatch):
    sent = []
    monkeypatch.setattr(pr.os, "killpg", lambda pgid, sig: sent.append((pgid, sig)), raising=False)
    monkeypatch.setattr(pr.os, "getpgrp", lambda: 500, raising=False)
    monkeypatch.setattr(pr.os, "getpgid", lambda pid: 500, raising=False)          # same group as the Director
    pr.ProcessTreeRunner._kill_posix_group(500)
    monkeypatch.setattr(pr.os, "getpgid", lambda pid: 77, raising=False)           # pid 321 is not a group leader
    pr.ProcessTreeRunner._kill_posix_group(321)
    assert sent == []
    monkeypatch.setattr(pr.os, "getpgid", lambda pid: pid, raising=False)          # a session leader of its own
    pr.ProcessTreeRunner._kill_posix_group(321)
    assert sent == [(321, getattr(signal, "SIGKILL", 9))]


def test_group_kill_ignores_a_process_that_is_already_gone(monkeypatch):
    def gone(pid):
        raise ProcessLookupError
    monkeypatch.setattr(pr.os, "getpgid", gone, raising=False)
    pr.ProcessTreeRunner._kill_posix_group(321)                    # must not raise


def test_taskkill_branch_does_not_use_the_group_kill(monkeypatch):
    called = []
    monkeypatch.setattr(pr.os, "name", "nt")
    monkeypatch.setattr(pr.subprocess, "run", lambda *a, **k: called.append(a[0]))
    monkeypatch.setattr(pr.ProcessTreeRunner, "_kill_posix_group", staticmethod(lambda pid: called.append("killpg")))
    state = {"n": 0}

    def pid_exists(pid):
        state["n"] += 1
        return state["n"] <= 2
    monkeypatch.setattr(pr.psutil, "pid_exists", pid_exists)
    monkeypatch.setattr(pr.psutil, "Process", lambda pid: (_ for _ in ()).throw(pr.psutil.NoSuchProcess(pid)))
    pr.ProcessTreeRunner.kill_process_tree(424242)
    assert called and called[0][:2] == ["taskkill", "/PID"] and "killpg" not in called


# ------------------------------------------------------------------ CLI discovery
def _record_candidates(monkeypatch):
    seen = []
    monkeypatch.setattr(eu.shutil, "which", lambda name: None)
    monkeypatch.setattr(eu.Path, "exists", lambda self: seen.append(str(self)) and False)
    return seen


@pytest.mark.parametrize("name", ["claude", "codex", "agy"])
def test_unset_windows_variables_add_no_cwd_relative_candidates(monkeypatch, tmp_path, name):
    """Path('') is '.', so an unset APPDATA/LOCALAPPDATA used to make ./npm/claude and ./agy/bin/agy.exe candidates,
    i.e. a binary from whatever directory the Director was started in."""
    monkeypatch.setenv("DIRECTOR_TESTING", "1")
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(eu.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    seen = _record_candidates(monkeypatch)
    assert eu.resolve_cli(name) is None
    assert seen and all(Path(c).parts[0] not in ("npm", "agy", ".", "..") for c in seen), seen
    assert not any("npm" in Path(c).parts or c.endswith(".exe") or c.endswith(".cmd") for c in seen)


def test_windows_install_folders_are_still_candidates_when_their_variables_are_set(monkeypatch, tmp_path):
    monkeypatch.setenv("DIRECTOR_TESTING", "1")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(eu.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    seen = _record_candidates(monkeypatch)
    for name, expected in (("claude", tmp_path / "Roaming" / "npm" / "claude.cmd"),
                           ("codex", tmp_path / "Roaming" / "npm" / "codex.cmd"),
                           ("agy", tmp_path / "Local" / "agy" / "bin" / "agy.exe")):
        seen.clear()
        eu.resolve_cli(name)
        assert str(expected) in seen


@posix_only
def test_resolve_cli_keeps_the_symlink_name_of_a_versioned_native_install(monkeypatch, tmp_path):
    """Claude's native installer: ~/.local/bin/claude -> ~/.local/share/claude/versions/2.1.0. Following the link
    gave the CLI the basename '2.1.0', which provider_of() / per-role model flags / the real-CLI guard cannot map."""
    home = tmp_path / "home"
    target = home / ".local" / "share" / "claude" / "versions" / "2.1.0"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    link = home / ".local" / "bin" / "claude"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    monkeypatch.setenv("DIRECTOR_TESTING", "1")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(eu.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(eu.shutil, "which", lambda name: None)
    found = eu.resolve_cli("claude")
    assert found == str(link)
    assert usage.provider_of(found) == "ANTHROPIC"


@posix_only
def test_a_path_hit_is_returned_unresolved_on_posix(monkeypatch, tmp_path):
    target = tmp_path / "lib" / "codex.js"
    target.parent.mkdir()
    target.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    link = tmp_path / "bin" / "codex"
    link.parent.mkdir()
    link.symlink_to(target)
    monkeypatch.setattr(eu.shutil, "which", lambda name: str(link))
    assert eu.resolve_cli("codex") == str(link)
    assert usage.provider_of(eu.resolve_cli("codex")) == "OPENAI"


@posix_only
def test_a_path_hit_through_a_symlink_and_dotdot_is_not_rewritten(monkeypatch, tmp_path):
    real = tmp_path / "real" / "deep"
    real.mkdir(parents=True)
    (tmp_path / "real" / "codex").write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "real" / "codex").chmod(0o755)
    (tmp_path / "link").symlink_to(real)                 # link/.. is real/, but textually it is tmp_path
    hit = str(tmp_path / "link" / ".." / "codex")
    monkeypatch.setattr(eu.shutil, "which", lambda name: hit)
    assert eu.resolve_cli("codex") == hit
    assert os.path.exists(eu.resolve_cli("codex"))


def test_windows_resolves_the_path_hit(monkeypatch):
    class FakePath:                        # pathlib cannot build a WindowsPath on this OS while os.name is patched
        def __init__(self, p):
            self.p = p

        def resolve(self):
            return "RESOLVED:" + self.p

    monkeypatch.setattr(eu.os, "name", "nt")
    monkeypatch.setenv("DIRECTOR_TESTING", "1")           # skips the Windows desktop-app folders
    monkeypatch.setattr(eu, "Path", FakePath)
    monkeypatch.setattr(eu.shutil, "which", lambda name: "C:\\npm\\codex.CMD")
    assert eu.resolve_cli("codex") == "RESOLVED:C:\\npm\\codex.CMD"


@posix_only
def test_a_discovered_install_folder_is_put_on_path_without_duplicates(monkeypatch, tmp_path):
    home = tmp_path / "home"
    binary = home / ".volta" / "bin" / "codex"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("DIRECTOR_TESTING", "1")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(eu.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(eu.shutil, "which", lambda name: None)
    # earlier candidates must not exist on the developer's machine for this test to pick the volta one
    real_exists = Path.exists
    monkeypatch.setattr(eu.Path, "exists",
                        lambda self: real_exists(self) if str(self).startswith(str(home)) else False)
    assert eu.resolve_cli("codex") == str(binary)
    assert os.environ["PATH"].split(os.pathsep)[0] == str(binary.parent)
    eu.resolve_cli("codex")
    assert os.environ["PATH"].split(os.pathsep).count(str(binary.parent)) == 1


# ------------------------------------------------------------------ environment / PATH
def test_posix_env_gets_the_package_manager_folders_appended(monkeypatch, tmp_path):
    present, absent = tmp_path / "homebrew-bin", tmp_path / "missing-bin"
    present.mkdir()
    monkeypatch.setattr(eu, "_tool_dirs", lambda: [present, absent])
    monkeypatch.setattr(eu.os, "name", "posix")
    monkeypatch.setenv("PATH", os.pathsep.join(["/usr/bin", "/bin"]))
    env = eu.get_sanitized_env()
    assert env["PATH"].split(os.pathsep) == ["/usr/bin", "/bin", str(present)]
    monkeypatch.setenv("PATH", os.pathsep.join([str(present), "/usr/bin"]))      # the user's order wins, no duplicate
    assert eu.get_sanitized_env()["PATH"].split(os.pathsep) == [str(present), "/usr/bin"]


def test_posix_env_without_path_keeps_the_os_default_search_path(monkeypatch, tmp_path):
    """An env var that is absent means execvp falls back to /bin:/usr/bin; setting PATH to the package-manager
    folders alone would have taken those away."""
    (tmp_path / "bin").mkdir()
    monkeypatch.setattr(eu, "_tool_dirs", lambda: [tmp_path / "bin"])
    monkeypatch.setattr(eu.os, "name", "posix")
    monkeypatch.delenv("PATH", raising=False)
    assert "PATH" not in eu.get_sanitized_env()


def test_posix_env_keeps_empty_path_entries(monkeypatch, tmp_path):
    (tmp_path / "bin").mkdir()
    monkeypatch.setattr(eu, "_tool_dirs", lambda: [tmp_path / "bin"])
    monkeypatch.setattr(eu.os, "name", "posix")
    monkeypatch.setenv("PATH", "/usr/bin::/bin")
    assert eu.get_sanitized_env()["PATH"].split(os.pathsep) == ["/usr/bin", "", "/bin", str(tmp_path / "bin")]


def test_windows_env_path_is_left_alone(monkeypatch, tmp_path):
    (tmp_path / "bin").mkdir()
    monkeypatch.setattr(eu, "_tool_dirs", lambda: [tmp_path / "bin"])
    monkeypatch.setattr(eu.os, "name", "nt")
    monkeypatch.setenv("PATH", "C:\\Windows")
    assert eu.get_sanitized_env()["PATH"] == "C:\\Windows"


def test_the_real_tool_folders_cover_homebrew_on_apple_silicon():
    assert Path("/opt/homebrew/bin") in eu._tool_dirs()
    assert Path("/usr/local/bin") in eu._tool_dirs()


# ------------------------------------------------------------------ verification commands
def test_posix_command_strings_use_shell_quoting_rules(monkeypatch):
    monkeypatch.setattr(vf.os, "name", "posix")
    assert vf.Verifier._split_command('"my dir/x" a\\ b \'c d\'') == ["my dir/x", "a b", "c d"]


def test_windows_command_strings_keep_backslashes_and_strip_quotes(monkeypatch):
    monkeypatch.setattr(vf.os, "name", "nt")
    assert vf.Verifier._split_command('python "C:\\Program Files\\x.py" -q C:\\a\\b') == \
        ["python", "C:\\Program Files\\x.py", "-q", "C:\\a\\b"]


@posix_only
def test_a_command_with_an_escaped_space_runs_on_posix(tmp_path):
    folder = tmp_path / "my dir"
    folder.mkdir()
    (folder / "s.py").write_text("print('ran-ok')\n", encoding="utf-8")
    out = vf.Verifier._execute_cmd("python my\\ dir/s.py", tmp_path, timeout=30)
    assert out["passed"] is True and "ran-ok" in out["output"]


def test_verifier_looks_the_command_up_on_the_sanitized_path(monkeypatch, tmp_path):
    tool = tmp_path / "mytool"
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(vf, "get_sanitized_env", lambda: {"PATH": str(tmp_path)})
    argv_seen = []
    monkeypatch.setattr(vf.ProcessTreeRunner, "run",
                        staticmethod(lambda argv, **kw: argv_seen.append(list(argv)) or pr.ProcessResult(0, "", "", False, 0.0, 1)))
    if os.name == "nt":
        pytest.skip("POSIX executable bit")
    assert vf.Verifier._execute_cmd(["mytool", "--x"], tmp_path)["passed"] is True
    assert argv_seen == [[str(tool), "--x"]]
