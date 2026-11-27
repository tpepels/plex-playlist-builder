"""Deterministic offline tests for transactional updater behavior."""
import json
from pathlib import Path

import pytest
import tool_updates as updates


@pytest.fixture
def updater(tmp_path, monkeypatch):
    monkeypatch.setattr(updates.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(updates.importlib.metadata, "version",
        lambda name: {"yt-dlp":"2026.11.23", "spotdl":"4.6.0",
                      "bgutil-ytdlp-pot-provider":"2.0.2"}[name])
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")
    monkeypatch.delenv("YTDLP_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("YTDLP_RUNTIME_ABI", raising=False)
    monkeypatch.setattr(updates, "latest_version", lambda channel: "2026.11.24")
    item = updates.RuntimeUpdater(tmp_path / "runtime", enabled=True, clock=lambda: 100)

    def install(record):
        root = item.root / record["directory"] / "bin"
        root.mkdir(parents=True)
        for tool in updates.TOOLS:
            path = root / tool
            path.write_text("test")
            path.chmod(0o700)
    monkeypatch.setattr(item, "install", install)
    monkeypatch.setattr(item, "validate", lambda record: None)
    return item


def test_activate_and_rollback_to_image(updater):
    updater.check_if_due()
    assert updater.status()["status"] == "updated"
    assert updater.status()["version"] == "2026.11.24"
    record = updates.manifest(updater.root)["active"]
    assert updates.executable(updater.root, record, "spotdl", updater.abi).is_file()
    updater.note_job(success=False, solver_failed=True)
    assert updater.status()["version"] == "2026.11.23"
    assert updater.status()["status"] == "rolled_back"
    updater.next_check = 0
    updater.check_if_due()
    assert updates.manifest(updater.root)["active"] is None
    assert "Rejected" in updater.status()["detail"]


def test_failed_install_retains_active(updater, monkeypatch):
    updater.check_if_due()
    first = updates.manifest(updater.root)["active"]
    updater.next_check = 0
    monkeypatch.setattr(updates, "latest_version", lambda _: "2026.11.25")
    def broken(record):
        (updater.root / record["directory"]).mkdir()
        raise RuntimeError("broken")
    monkeypatch.setattr(updater, "install", broken)
    updater.check_if_due()
    assert updater.status()["status"] == "error"
    assert updates.manifest(updater.root)["active"] == first
    assert len(list(updater.root.glob("release-*"))) == 1


def test_active_lease_prevents_switch(updater):
    with (updater.root / "runtime.lock").open("a+b") as lock:
        updates.fcntl.flock(lock, updates.fcntl.LOCK_SH)
        updater.check_if_due()
        assert updater.status()["status"] == "waiting"
        assert not updates.manifest(updater.root)
    updater.next_check = 0
    updater.check_if_due()
    assert updater.status()["status"] == "updated"


def test_previous_release_retained_and_probation_cleared(updater, monkeypatch):
    updater.check_if_due()
    first = updates.manifest(updater.root)["active"]
    updater.note_job(success=True, solver_failed=False)
    assert not updates.manifest(updater.root)["probation"]
    updater.next_check = 0
    monkeypatch.setattr(updates, "latest_version", lambda _: "2026.11.25")
    updater.check_if_due()
    assert updates.manifest(updater.root)["previous"] == first
    updater.note_job(success=False, solver_failed=True)
    assert updates.manifest(updater.root)["active"] == first


def test_not_due_does_not_contact_index(updater, monkeypatch):
    updater.check_if_due()
    monkeypatch.setattr(updates, "latest_version", lambda _: pytest.fail("unexpected check"))
    updater.check_if_due()


def test_release_selection_respects_channel_and_yanked(monkeypatch):
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, _):
            return json.dumps({"releases":{
                "2026.11.23":[{"requires_python":">=3.10"}],
                "2026.11.24.dev0":[{"requires_python":">=3.10"}],
                "2026.11.25":[{"yanked":True}],
                "2026.11.26":[{"requires_python":">=99"}]}}).encode()
    monkeypatch.setattr(updates, "urlopen", lambda *a, **k: Response())
    assert updates.latest_version("stable") == "2026.11.23"
    assert updates.latest_version("nightly") == "2026.11.24.dev0"


def test_manifest_rejects_path_traversal(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"active":{
        "directory":"../outside", "version":"1", "abi":"test"}}))
    assert updates.manifest(tmp_path) == {}


def test_rollback_waits_for_probe_then_retries_at_next_safe_boundary(updater):
    updater.check_if_due()
    with (updater.root / "runtime.lock").open("a+b") as lock:
        updates.fcntl.flock(lock, updates.fcntl.LOCK_SH)
        updater.note_job(success=False, solver_failed=True)
        assert updater.pending_rollback
        assert updater.status()["version"] == "2026.11.24"
        updater.note_job(success=True, solver_failed=False)
        assert updates.manifest(updater.root)["probation"]
    updater.check_if_due()
    assert not updater.pending_rollback
    assert updater.status()["version"] == "2026.11.23"
