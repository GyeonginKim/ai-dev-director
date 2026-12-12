"""
macOS (Apple Silicon) web part: one folder is one project key whatever the spelling (NFC vs NFD Hangul, letter case),
the "not the Director repository itself" guard judges identity by the file system, the Builder proposal does not take
a composed and a decomposed spelling of one Korean file name for two files, and the Finder hand-off reports failure.
Each test is OS-agnostic or probes the file system and skips where it cannot apply (Linux is normalization-sensitive).
"""
import os
import subprocess
import sys
import unicodedata

import pytest

import dashboard_server as ds
from agents import proposal_builder as pb
from agents.proposal_builder import ProposalBuilder, canonical_rel, portable_rel
from core import result_manager as rm
from schemas.order import OrderSchema

NFC = unicodedata.normalize("NFC", "한글 프로젝트")
NFD = unicodedata.normalize("NFD", "한글 프로젝트")


def _git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    return path


def _fs_is_case_insensitive(tmp_path) -> bool:
    probe = tmp_path / "CaseProbe"
    probe.mkdir()
    return (tmp_path / "caseprobe").exists()


def _fs_ignores_normalization(tmp_path) -> bool:
    probe = tmp_path / ("n" + NFD)
    probe.mkdir()
    return (tmp_path / ("n" + NFC)).exists()


def test_composed_and_decomposed_hangul_are_one_project_key_where_the_fs_says_so(tmp_path):
    if not _fs_ignores_normalization(tmp_path):
        pytest.skip("normalization-sensitive file system: NFC and NFD are two folders")
    (tmp_path / NFD).mkdir()
    for key in (rm.canonical_path_key, rm._project_key, ds._project_key):
        assert key(str(tmp_path / NFC)) == key(str(tmp_path / NFD))
    assert rm.canonical_path_key(str(tmp_path / "Proj")) == rm.canonical_path_key(str(tmp_path / "proj"))


def test_distinct_nfc_and_nfd_folders_keep_distinct_keys(tmp_path):
    if _fs_ignores_normalization(tmp_path):
        pytest.skip("normalization-insensitive file system: one folder, two spellings")
    (tmp_path / NFC).mkdir()
    (tmp_path / NFD).mkdir()
    assert rm.canonical_path_key(str(tmp_path / NFC)) != rm.canonical_path_key(str(tmp_path / NFD))


def test_same_or_inside_follows_identity_not_spelling(tmp_path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    assert rm.is_same_or_inside(root, root) and rm.is_same_or_inside(root / "sub", root)
    assert not rm.is_same_or_inside(other, root) and not rm.is_same_or_inside(tmp_path / "missing", root)
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(root, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert rm.is_same_or_inside(alias, root)


def test_director_repo_cannot_be_selected_by_a_differently_cased_spelling(tmp_path, monkeypatch):
    if not _fs_is_case_insensitive(tmp_path):
        pytest.skip("case-sensitive file system: another case is another folder")
    director = _git_repo(tmp_path / "Director")
    monkeypatch.setattr(ds, "DIRECTOR_ROOT", director)
    ok, reason = ds.validate_project_path(str(tmp_path / "DIRECTOR"))
    assert not ok and "itself" in reason
    ok, reason = ds.validate_project_path(str(tmp_path / "director" / "x" / ".."))
    assert not ok and "itself" in reason


def test_other_projects_are_still_selectable(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "DIRECTOR_ROOT", _git_repo(tmp_path / "Director"))
    mine = _git_repo(tmp_path / "mine")
    ok, info = ds.validate_project_path(str(mine))
    assert ok and info == str(mine.resolve())


def test_portable_rel_spells_the_same_file_in_nfc_where_the_fs_ignores_normalization(tmp_path):
    if not _fs_ignores_normalization(tmp_path):
        pytest.skip("normalization-sensitive file system: NFD and NFC are different files")
    decomposed = tmp_path / "docs" / (unicodedata.normalize("NFD", "기획서") + ".md")
    decomposed.parent.mkdir()
    decomposed.write_text("x", encoding="utf-8")
    assert portable_rel(tmp_path, decomposed) == "docs/" + unicodedata.normalize("NFC", "기획서") + ".md"


def test_portable_rel_keeps_a_distinct_decomposed_file_distinct(tmp_path):
    if _fs_ignores_normalization(tmp_path):
        pytest.skip("normalization-insensitive file system")
    decomposed = tmp_path / (NFD + ".md")
    decomposed.write_text("x", encoding="utf-8")
    assert portable_rel(tmp_path, decomposed) == NFD + ".md"


def _order():
    return OrderSchema(goal="g", allowed_paths=["docs/**"])


def test_proposal_rejects_composed_and_decomposed_duplicates_where_they_are_one_file(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "ignores_normalization", lambda directory: True)
    files = [{"path": "docs/" + NFC + ".md", "content": "a"}, {"path": "docs/" + NFD + ".md", "content": "b"}]
    with pytest.raises(ValueError, match="duplicate"):
        ProposalBuilder.resolve_changes(files, [], tmp_path, _order())


def test_proposal_keeps_composed_and_decomposed_files_apart_where_they_differ(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "ignores_normalization", lambda directory: False)
    files = [{"path": "docs/" + NFC + ".md", "content": "a"}, {"path": "docs/" + NFD + ".md", "content": "b"}]
    assert len(ProposalBuilder.resolve_changes(files, [], tmp_path, _order())) == 2


def test_an_edit_through_the_other_spelling_lands_on_the_same_file(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "ignores_normalization", lambda directory: True)
    files = [{"path": "docs/" + NFC + ".md", "content": "one two"}]
    edits = [{"path": "docs/" + NFD + ".md", "old": "one", "new": "1"}, {"path": "docs/" + NFC + ".md", "old": "two", "new": "2"}]
    out = ProposalBuilder.resolve_changes(files, edits, tmp_path, _order())
    assert out == {"docs/" + NFC + ".md": "1 2"}


def test_probe_matches_the_real_file_system(tmp_path):
    assert pb.ignores_normalization(tmp_path / "work") == _fs_ignores_normalization(tmp_path)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".nfprobe")]


def test_canonical_rel_names_a_required_output_like_the_listed_file(tmp_path):
    if not _fs_ignores_normalization(tmp_path):
        pytest.skip("normalization-sensitive file system")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / (unicodedata.normalize("NFD", "기획서") + ".md")).write_text("x", encoding="utf-8")
    nfd_rel = "docs/" + unicodedata.normalize("NFD", "기획서") + ".md"
    assert canonical_rel(tmp_path, nfd_rel) == "docs/" + unicodedata.normalize("NFC", "기획서") + ".md"
    assert canonical_rel(tmp_path, "docs/missing.md") == "docs/missing.md"


class _Proc:
    def __init__(self, returncode=0, timeout=False):
        self.returncode, self._timeout = returncode, timeout

    def wait(self, timeout=None):
        if self._timeout and timeout is not None:
            raise subprocess.TimeoutExpired("open", timeout)
        return self.returncode


def _as_macos(monkeypatch, proc, stderr_text=b""):
    monkeypatch.setattr(rm.os, "name", "posix")
    monkeypatch.setattr(rm.sys, "platform", "darwin")
    seen = []

    def popen(argv, *a, **k):
        seen.append((argv, k))
        assert k["stderr"] is not subprocess.PIPE, "a pipe nobody drains blocks a chatty opener"
        k["stderr"].write(stderr_text)
        k["stderr"].flush()
        return proc
    monkeypatch.setattr(rm.subprocess, "Popen", popen)
    return seen


def test_finder_failure_is_reported_not_swallowed(monkeypatch, tmp_path):
    seen = _as_macos(monkeypatch, _Proc(1), b"The file does not exist.")
    out = rm.ResultManager._open(str(tmp_path))
    assert seen[0][0] == ["open", str(tmp_path)]
    assert out["status"] == "refused" and "does not exist" in out["reason"]


def test_finder_success_and_slow_finder_are_ok(monkeypatch, tmp_path):
    _as_macos(monkeypatch, _Proc(0))
    assert rm.ResultManager._open(str(tmp_path)) == {"status": "ok", "path": str(tmp_path)}
    _as_macos(monkeypatch, _Proc(timeout=True))
    assert rm.ResultManager._open(str(tmp_path))["status"] == "ok"


def test_a_chatty_opener_cannot_block_the_api(tmp_path):
    """Real child, 1 MiB on stderr: with an undrained pipe it would hang; with a file it ends."""
    chatty = tmp_path / "chatty.py"
    chatty.write_text("import sys; sys.stderr.write('x' * (1 << 20))", encoding="utf-8")
    import tempfile
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen([sys.executable, str(chatty)], stdout=subprocess.DEVNULL, stderr=err)
        assert proc.wait(timeout=20) == 0


def test_windows_explorer_nonzero_exit_is_not_a_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(rm.os, "name", "nt")
    monkeypatch.setattr(rm.sys, "platform", "win32")
    monkeypatch.setattr(rm.subprocess, "Popen", lambda argv, *a, **k: _Proc(1))
    assert rm.ResultManager._open(str(tmp_path))["status"] == "ok"


@pytest.mark.skipif(os.name != "posix", reason="Windows keeps the exclusive bind; TIME_WAIT restart is a POSIX concern")
def test_dashboard_restarts_on_its_port_right_after_stopping(isolate_provider_db):
    """macOS/Linux: a server that served a client leaves TIME_WAIT on its port; restarting must still bind,
    while a live listener on that port is still refused (single instance)."""
    import socket
    import threading
    import time
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    first = ds.DashboardServer(("127.0.0.1", port), ds.DashboardHandler)
    threading.Thread(target=first.serve_forever, daemon=True).start()
    time.sleep(0.2)
    try:
        with pytest.raises(ds.DashboardAlreadyRunning):
            ds.DashboardServer(("127.0.0.1", port), ds.DashboardHandler)
        conn = socket.create_connection(("127.0.0.1", port), timeout=3)
        conn.sendall(b"GET /status HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
        while conn.recv(65536):          # read to EOF: the server closes first, so ITS port enters TIME_WAIT
            pass
        conn.close()
    finally:
        first.shutdown()
        first.server_close()
    again = ds.DashboardServer(("127.0.0.1", port), ds.DashboardHandler)
    again.server_close()


# ------------------------------------------------------------------ tree_manifest: one Hangul file, two git spellings

def _nfd_project(tmp_path):
    from tests.test_v312_delivery import git
    proj = tmp_path / "proj"
    proj.mkdir()
    git(proj, "init", "-q"); git(proj, "config", "user.email", "t@t"); git(proj, "config", "user.name", "t")
    name = unicodedata.normalize("NFD", "기획서") + ".md"
    (proj / name).write_text("original\n", encoding="utf-8")
    git(proj, "-c", "core.precomposeunicode=false", "add", "-A")
    git(proj, "commit", "-qm", "base")
    return proj, name


def test_the_same_file_in_two_git_spellings_is_one_change_not_a_conflict(tmp_path):
    """macOS: git lists the tracked NFD name and the untracked NFC name of one physical file; the user never touched it."""
    if not _fs_ignores_normalization(tmp_path):
        pytest.skip("normalization-sensitive file system: NFC and NFD are different files")
    from core.bootstrap import snapshot
    from tests.test_v312_delivery import RUNS, fake_run
    import shutil
    proj, name = _nfd_project(tmp_path)
    rid = "RUN-TEST-NFD1"
    try:
        wt = fake_run(proj, rid, snapshot(str(proj)))
        (wt / name).write_text("changed by the AIs\n", encoding="utf-8")
        tree = rm.ResultManager().tree_manifest(rid)
        assert tree["conflicts"] == [] and tree["ok"], tree
        assert [(m["type"], m["path"]) for m in tree["manifest"]] == [("M", unicodedata.normalize("NFC", name))]
        assert tree["deleted"] == []
    finally:
        shutil.rmtree(RUNS / rid, ignore_errors=True)


def test_an_opener_that_writes_a_megabyte_does_not_block_the_real_open(tmp_path, monkeypatch):
    """The real ResultManager._open with a chatty fake opener on PATH (an undrained stderr pipe would hang it)."""
    if os.name == "nt":
        pytest.skip("POSIX opener")
    import threading
    opener = tmp_path / "bin" / "xdg-open"
    opener.parent.mkdir()
    opener.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write('x' * (1 << 20))\n", encoding="utf-8")
    opener.chmod(0o755)
    monkeypatch.setenv("PATH", str(opener.parent) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(rm.os, "name", "posix")
    monkeypatch.setattr(rm.sys, "platform", "linux")
    result = {}
    worker = threading.Thread(target=lambda: result.update(rm.ResultManager._open(str(tmp_path))), daemon=True)
    worker.start()
    worker.join(30)
    assert not worker.is_alive() and result["status"] == "ok"


def test_probe_works_when_the_parent_of_the_worktree_is_read_only(tmp_path, monkeypatch):
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("permissions not enforced")
    parent = tmp_path / "wts"
    work = parent / "run"
    work.mkdir(parents=True)
    expected = _fs_ignores_normalization(tmp_path)
    monkeypatch.setattr(pb, "_NORMALIZATION_PROBES", {})
    parent.chmod(0o555)
    try:
        assert pb.ignores_normalization(work) == expected
    finally:
        parent.chmod(0o755)
    assert not [p for p in work.iterdir() if p.name.startswith(".nfprobe")]
