"""macOS (darwin/arm64) runtime branches: process-tree kill, CLI discovery, PATH and verification command parsing.

Every platform branch is exercised on any OS (os.name is patched where the branch is Windows-only); the tests that
need real POSIX process groups are skipped on Windows. Each test fails on the code before this change.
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
    assert _wait(lambda: not psutil.pid_exists(orphan)), f"orphaned grandchild {orphan} survived the tree kill"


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


def test_group_kill_never_signals_the_directors_own_group(monkeypatch):
    sent = []
    monkeypatch.setattr(pr.os, "killpg", lambda pgid, sig: sent.append((pgid, sig)))
    monkeypatch.setattr(pr.os, "getpgrp", lambda: 500)
    monkeypatch.setattr(pr.os, "getpgid", lambda pid: 500)          # same group as the Director
    pr.ProcessTreeRunner._kill_posix_group(500)
    monkeypatch.setattr(pr.os, "getpgid", lambda pid: 77)           # pid 321 is not a group leader
    pr.ProcessTreeRunner._kill_posix_group(321)
    assert sent == []
    monkeypatch.setattr(pr.os, "getpgid", lambda pid: pid)          # a session leader of its own
    pr.ProcessTreeRunner._kill_posix_group(321)
    assert sent == [(321, signal.SIGKILL)]


def test_group_kill_ignores_a_process_that_is_already_gone(monkeypatch):
    def gone(pid):
        raise ProcessLookupError
    monkeypatch.setattr(pr.os, "getpgid", gone)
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
    assert seen and all(os.path.isabs(c) for c in seen), seen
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


def test_posix_env_gets_a_path_when_none_was_inherited(monkeypatch, tmp_path):
    present = tmp_path / "bin"
    present.mkdir()
    monkeypatch.setattr(eu, "_tool_dirs", lambda: [present])
    monkeypatch.setattr(eu.os, "name", "posix")
    monkeypatch.delenv("PATH", raising=False)
    assert eu.get_sanitized_env()["PATH"] == str(present)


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
