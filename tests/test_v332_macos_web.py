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
from agents.proposal_builder import ProposalBuilder, portable_rel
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


def test_composed_and_decomposed_hangul_are_one_project_key(tmp_path):
    assert NFC != NFD
    for key in (rm.canonical_path_key, rm._project_key, ds._project_key):
        assert key(str(tmp_path / NFC)) == key(str(tmp_path / NFD))
    assert rm.canonical_path_key(str(tmp_path / "Proj")) == rm.canonical_path_key(str(tmp_path / "proj"))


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


def test_proposal_rejects_composed_and_decomposed_duplicates_of_one_file(tmp_path):
    order = OrderSchema(goal="g", allowed_paths=["docs/**"])
    files = [{"path": "docs/" + NFC + ".md", "content": "a"}, {"path": "docs/" + NFD + ".md", "content": "b"}]
    with pytest.raises(ValueError, match="duplicate"):
        ProposalBuilder.resolve_changes(files, [], tmp_path, order)


class _Proc:
    def __init__(self, returncode=0, err=b"", timeout=False):
        self.returncode, self._err, self._timeout, self.waited = returncode, err, timeout, False

    def communicate(self, timeout=None):
        if self._timeout:
            raise subprocess.TimeoutExpired("open", timeout)
        return b"", self._err

    def wait(self):
        self.waited = True


def _as_macos(monkeypatch, proc):
    monkeypatch.setattr(rm.os, "name", "posix")
    monkeypatch.setattr(rm.sys, "platform", "darwin")
    seen = []
    monkeypatch.setattr(rm.subprocess, "Popen", lambda argv, *a, **k: seen.append(argv) or proc)
    return seen


def test_finder_failure_is_reported_not_swallowed(monkeypatch, tmp_path):
    seen = _as_macos(monkeypatch, _Proc(1, b"The file does not exist."))
    out = rm.ResultManager._open(str(tmp_path))
    assert seen == [["open", str(tmp_path)]]
    assert out["status"] == "refused" and "does not exist" in out["reason"]


def test_finder_success_and_slow_finder_are_ok(monkeypatch, tmp_path):
    _as_macos(monkeypatch, _Proc(0))
    assert rm.ResultManager._open(str(tmp_path)) == {"status": "ok", "path": str(tmp_path)}
    slow = _Proc(timeout=True)
    _as_macos(monkeypatch, slow)
    assert rm.ResultManager._open(str(tmp_path))["status"] == "ok"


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
