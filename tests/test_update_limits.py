import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from manuscript_desk.automation_runtime import AutomationRuntime
from manuscript_desk.repository import Repository
from manuscript_desk.schema import connect, migrate_database
from manuscript_desk.tracking_service import TenantRunContext, TrackingService
from test_app_integration import add_user, build, html_login, session_csrf
from test_mixed_engines import rules
from test_tracking_automation import FakeProvider, config, enqueue_update, setup, wait_until


def configure(repo, admin):
    policies = rules(parallel=3)
    policies["editorial_manager"]["parallel"] = 3
    repo.set_browser_settings(admin, "playwright", policies)


def test_migrate_limits_preserves_existing_global_rules_and_queue(tmp_path):
    repo, store, owner, _ = setup(tmp_path)
    configure(repo, add_user(repo, "admin@example.test", admin=True))
    config(repo, store, owner, "Example")
    enqueue_update(repo, owner)
    before = repo.active_update_request(owner)
    with connect(repo.db_path) as conn:
        conn.execute("ALTER TABLE users DROP COLUMN update_limits_json")
        conn.execute("UPDATE app_schema SET version=11,application_compatibility='manuscript-desk-multitenant-v11'")
    migrate_database(repo.db_path)
    migrate_database(repo.db_path)
    upgraded = Repository(repo.db_path)
    assert upgraded.active_update_request(owner) == before
    assert upgraded.update_policy(owner, 6)["preferences"] == {}
    assert upgraded.update_policy(owner, 6)["max_workers"] == 6
    with upgraded.connection() as conn:
        assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("pragma foreign_key_check").fetchall()


def test_update_limits_api(tmp_path, monkeypatch):
    monkeypatch.setenv("MANUSCRIPT_DESK_MAX_BROWSER_WORKERS", "6")
    monkeypatch.setenv("MANUSCRIPT_DESK_BROWSER_ENGINE", "playwright")
    repo, store, _, app = build(tmp_path)
    admin = add_user(repo, "admin@example.test", admin=True)
    owner = add_user(repo, "demo@example.test")
    other = add_user(repo, "other@example.test")
    configure(repo, admin)
    config(repo, store, owner, "Example")
    path = "/api/update/limits"
    client = TestClient(app)
    assert client.put(path, json={}).status_code == 401
    html_login(client, "demo@example.test")
    assert client.put(path, json={}).status_code == 403
    client.headers["X-CSRF-Token"] = session_csrf(client)
    assert "我的总并发" in client.get("/updates").text
    for bad in [
        [],
        None,
        {"total": 0},
        {"total": 7},
        {"scholarone": 4},
        {"editorial_manager": -1},
        {"total": True},
        {"total": 1.5},
        {"total": "1"},
        {"owner_user_id": other},
        {"gap": 0},
    ]:
        assert client.put(path, json=bad).status_code == 400
    limits = {"total": 4, "scholarone": 1, "editorial_manager": 2}
    saved = client.put(path, json=limits).json()
    assert saved["max_workers"] == 3 and saved["preferences"] == limits
    assert saved["provider_limits"] == {"scholarone": 1, "editorial_manager": 2}
    assert not repo.active_update_request(owner)
    assert Repository(repo.db_path).update_policy(owner, 6)["preferences"] == limits
    assert repo.update_policy(other, 6)["max_workers"] == 6
    assert client.post("/api/update", json={"update_scope": "all"}).json()["max_workers"] == 3
    assert client.put(path, json={"total": 1}).json()["provider_limits"] == {"scholarone": 1, "editorial_manager": 1}
    assert client.put(path, json={}).json()["max_workers"] == 6
    assert repo.update_policy(owner, 2)["ceilings"] == {"total": 2, "scholarone": 2, "editorial_manager": 2}
    repo.set_update_limits(owner, {"total": 5, "scholarone": 3}, 6)
    repo.set_browser_settings(admin, "playwright", rules())
    assert client.get("/api/update/status").json()["max_workers"] == 3
    assert client.get("/api/update/status").json()["provider_limits"]["scholarone"] == 1
    privileged = TestClient(app)
    html_login(privileged, "admin@example.test")
    assert privileged.put(path, json={}, headers={"X-CSRF-Token": session_csrf(privileged)}).status_code == 403
    with pytest.raises(PermissionError):
        repo.set_update_limits(admin, {}, 6)


def test_live_limits_only_affect_own_pending_journals(tmp_path):
    repo, store, owner, other = setup(tmp_path)
    configure(repo, add_user(repo, "admin@example.test", admin=True))
    ids = [config(repo, store, owner, key) for key in "ABC"]
    em = config(repo, store, owner, "EM", "editorial_manager")
    foreign = config(repo, store, other, "Other")
    gates = {k: threading.Event() for k in ids + [em, foreign]}
    calls = []

    class Blocking(FakeProvider):
        def fetch(self, cfg, credentials):
            i = cfg["id"]
            calls.append(i)
            assert gates[i].wait(12)
            return [dict(original_id=str(i), manuscript_id=str(i))]

    runtime = AutomationRuntime(repo, store, "https://example.test")
    runtime.tracking = TrackingService(repo, store, max_workers=6, provider_factory=lambda *_: Blocking())
    repo.set_update_limits(owner, {"total": 2, "scholarone": 1}, 6)
    enqueue_update(repo, owner)
    enqueue_update(repo, other)
    try:
        runtime.start()
        wait_until(lambda: len(calls) >= 3)
        assert set(calls) == {ids[0], em, foreign}
        assert [r["state"] for r in repo.active_update_request(owner)["queue"]] == [
            "running",
            "queued",
            "queued",
            "running",
        ]
        repo.set_update_limits(owner, {"scholarone": 2}, 6)
        wait_until(lambda: ids[1] in calls)
        assert ids[2] not in calls
        repo.set_update_limits(owner, {"total": 1}, 6)
        gates[ids[0]].set()
        gates[ids[1]].set()
        wait_until(lambda: len(repo.latest_manuscripts(owner)) == 2)
        assert repo.active_update_request(owner)["queue"][2]["state"] == "queued"
        gates[em].set()
        wait_until(lambda: ids[2] in calls)
        for gate in gates.values():
            gate.set()
        wait_until(lambda: not repo.active_update_request(owner) and not repo.active_update_request(other))
        assert sorted(calls) == sorted(gates)
    finally:
        for gate in gates.values():
            gate.set()
        runtime.stop()


def test_direct_batches_share_personal_limit(tmp_path):
    repo, store, owner, _ = setup(tmp_path)
    configure(repo, add_user(repo, "admin@example.test", admin=True))
    config(repo, store, owner, "A")
    config(repo, store, owner, "B", "editorial_manager")
    repo.set_update_limits(owner, {"total": 1}, 6)
    gate = threading.Event()
    started = threading.Event()
    overlap = threading.Event()

    class Slow(FakeProvider):
        def fetch(self, cfg, credentials):
            if started.is_set() and not gate.is_set():
                overlap.set()
            started.set()
            assert gate.wait(4)
            return [dict(original_id=str(cfg["id"]), manuscript_id=str(cfg["id"]))]

    service = TrackingService(repo, store, max_workers=6, provider_factory=lambda *_: Slow())
    with ThreadPoolExecutor(max_workers=2) as workers:
        jobs = [
            workers.submit(service.track_journals, TenantRunContext(owner, owner), [cfg])
            for cfg in repo.list_journal_configs(owner)
        ]
        try:
            assert started.wait(3) and not overlap.wait(0.35)
        finally:
            gate.set()
        assert all(job.result()["success"] for job in jobs)
    assert not service.pacing.by_owner and not service.pacing.by_lane
