import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from manuscript_desk.automation_runtime import AutomationRuntime
from manuscript_desk.repository import Repository
from manuscript_desk.schema import connect, migrate_database
from manuscript_desk.tracking_service import TenantRunContext, TrackingService
from test_app_integration import add_user, build, html_login, session_csrf
from test_mixed_engines import rules
from test_tracking_automation import FakeProvider, config, enqueue_update, setup, wait_until


def test_tag_storage_and_tenant_filters(tmp_path):
    repo, store, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    add_user(repo, "bob@example.test")
    client, other = TestClient(app), TestClient(app)
    for user, name in [(client, "alice"), (other, "bob")]:
        html_login(user, name + "@example.test")
        user.headers["X-CSRF-Token"] = session_csrf(user)
    api = "/api/journal-configs"
    body = dict(
        journal_name="Demo",
        journal_url="https://mc.manuscriptcentral.com/demo",
        username="synthetic",
        password="test-only",
    )
    for bad in ["A", [1], [None], [""], ["a,b"], ["X" * 33], ["A"] * 21]:
        assert client.post(api, json=dict(body, tags=bad)).status_code == 400
    assert not repo.list_journal_configs(owner)
    assert client.post(api, json=dict(body, tags=[" A ", "A", "重点  关注", "O'Neil <tag>"])).is_success
    cfg = client.get(api).json()["configs"][0]
    assert cfg["tags"] == ["A", "重点 关注", "O'Neil <tag>"] and "tags_json" not in cfg
    target = api + "/" + str(cfg["id"])
    ref = repo.list_journal_configs(owner)[0]["credential_ref"]
    body["password"] = ""
    assert other.put(target, json=dict(body, tags=["B"])).status_code == 404
    assert client.put(target, json=body).is_success
    for url in ("/config", "/updates", "/?view=all", "/journeys"):
        page = BeautifulSoup(client.get(url).text, "html.parser")
        assert [o.get("value") for o in page.select("#journalTagFilter option")] == [
            "",
            "untagged",
            "tag:A",
            "tag:O'Neil <tag>",
            "tag:重点 关注",
        ]
        assert not page.select("tag") and "重点 关注" not in other.get(url).text
    assert client.put(target, json=dict(body, tags=["C", "Journal 1"])).is_success
    assert repo.journal_update_rows(owner)[0]["tags"] == ["C", "Journal 1"]
    assert client.put(target, json=dict(body, tags=[])).is_success
    assert client.get(api).json()["configs"][0]["tags"] == []
    assert repo.list_journal_configs(owner)[0]["credential_ref"] == ref and store.read(ref) == "test-only"


def test_tags_v12_upgrade(tmp_path):
    repo, store, owner, _ = setup(tmp_path)
    config(repo, store, owner, "Demo")
    with connect(repo.db_path) as conn:
        conn.execute("ALTER TABLE journal_configs DROP COLUMN tags_json")
        conn.execute("UPDATE app_schema SET version=12,application_compatibility='manuscript-desk-multitenant-v12'")
        before = dict(conn.execute("select * from journal_configs").fetchone())
    migrate_database(repo.db_path)
    migrate_database(repo.db_path)
    repo = Repository(repo.db_path)
    assert repo.list_journal_configs(owner) == [dict(before, tags_json="[]")]
    assert repo.list_journal_configs_for_browser(owner)[0]["tags"] == []


def test_admin_ceiling_and_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("MANUSCRIPT_DESK_MAX_BROWSER_WORKERS", "12")
    repo, _, _, app = build(tmp_path)
    add_user(repo, "admin@example.test", admin=True)
    owner = add_user(repo, "demo@example.test")
    a, u = TestClient(app), TestClient(app)
    html_login(a, "admin@example.test")
    html_login(u, "demo@example.test")
    u.headers["X-CSRF-Token"] = session_csrf(u)
    form = BeautifulSoup(a.get("/admin/settings").text, "html.parser").select_one("#browser-settings form")
    fields = {e["name"]: e.get("value", "") for e in form.select("input[name]")}
    fields.update(default_engine="playwright", scholarone_engine="selenium", editorial_manager_engine="playwright")
    assert (
        fields["system_total"] == "12"
        and fields["scholarone_parallel"] == "6"
        and fields["scholarone_default_parallel"] == "3"
    )
    api = "/api/update/limits"
    before = u.get("/api/update/status").json()
    assert before["max_workers"] == 6 and before["ceilings"] == {"scholarone": 6, "editorial_manager": 6, "total": 12}
    assert before["defaults"] == {"scholarone": 3, "editorial_manager": 3}
    assert u.put(api, json={"total": 12}).json()["max_workers"] == 6
    assert u.put(api, json={"total": 12, "scholarone": 6, "editorial_manager": 6}).json()["max_workers"] == 12
    for bad in ({"total": 13}, {"scholarone": 7}, {"total": True}):
        assert u.put(api, json=bad).status_code == 400
    url = "/admin/settings/engines"
    for bad in (
        dict(system_total="13"),
        dict(system_total="0"),
        dict(scholarone_parallel="2"),
        dict(scholarone_default_parallel="0"),
    ):
        assert a.post(url, data=dict(fields, **bad)).status_code == 400
    assert a.post(url, data=dict(fields, system_total="5", scholarone_default_parallel="2")).is_success
    assert repo.update_policy(owner, 12)["max_workers"] == 5
    assert u.put(api, json={"total": 6}).status_code == 400
    reset = u.put(api, json={}).json()
    assert reset["max_workers"] == 5 and reset["provider_limits"] == {"scholarone": 2, "editorial_manager": 3}
    assert not repo.active_update_request(owner)


@pytest.mark.parametrize("queued", [True, False])
@pytest.mark.parametrize("overrides,expected", [(False, 12), (True, 8)])
def test_engine_capacity_never_blocks_available_selenium(tmp_path, queued, overrides, expected):
    repo, store, owner, _ = setup(tmp_path)
    admin = add_user(repo, "admin@example.test", admin=True)
    policies = rules(parallel=6)
    policies["editorial_manager"]["parallel"] = 6
    repo.set_browser_settings(admin, "playwright", policies, total=12)
    repo.set_update_limits(owner, {"total": 12, "scholarone": 6, "editorial_manager": 6}, 12)
    for i in range(12):
        platform = "scholarone" if i < 6 else "editorial_manager"
        cid = config(repo, store, owner, f"Journal {i:02}", platform)
        if overrides:
            row = repo.journal_configs_by_ids(owner, [cid])[0]
            repo.update_journal_config(owner, cid, dict(row, browser_engine="playwright" if i < 10 else "selenium"))
    gate = threading.Event()
    started = []

    class Block(FakeProvider):
        def fetch(self, cfg, credentials):
            started.append(cfg["id"])
            assert gate.wait(9)
            return [dict(original_id=str(cfg["id"]), manuscript_id=str(cfg["id"]))]

    runtime = AutomationRuntime(repo, store, "https://example.test")
    service = runtime.tracking = TrackingService(repo, store, max_workers=12, provider_factory=lambda *_: Block())
    with ThreadPoolExecutor(max_workers=1) as runner:
        try:
            if queued:
                enqueue_update(repo, owner)
                runtime.start()
            else:
                job = runner.submit(service.track_journals, TenantRunContext(owner, owner))
            wait_until(lambda: len(started) >= expected)
            with service.pacing.condition:
                assert service.pacing.by_engine == {"playwright": 6, "selenium": expected - 6}
            if queued:
                queue = repo.active_update_request(owner)["queue"]
                assert sum(r["state"] == "queued" for r in queue) == 12 - expected
            gate.set()
            if queued:
                wait_until(lambda: not repo.active_update_request(owner))
            else:
                assert job.result()["successful_journals"] == 12
            assert len(set(started)) == len(started) == 12
        finally:
            gate.set()
            runtime.stop()


def test_live_system_total_is_shared_by_accounts(tmp_path):
    repo, store, a, b = setup(tmp_path)
    admin = add_user(repo, "admin@example.test", admin=True)
    policies = rules(parallel=6)
    policies["editorial_manager"]["parallel"] = 6
    repo.set_browser_settings(admin, "playwright", policies, total=3)
    for owner in (a, b):
        for i in range(4):
            config(repo, store, owner, str(i), "scholarone" if i < 2 else "editorial_manager")
        enqueue_update(repo, owner)
    gate = threading.Event()
    calls = []

    class Block(FakeProvider):
        def fetch(self, cfg, credentials):
            calls.append(cfg["id"])
            assert gate.wait(10)
            return [dict(original_id=str(cfg["id"]), manuscript_id=str(cfg["id"]))]

    runtime = AutomationRuntime(repo, store, "https://example.test")
    runtime.tracking = TrackingService(repo, store, max_workers=12, provider_factory=lambda *_: Block())
    try:
        runtime.start()
        wait_until(lambda: len(calls) >= 3)
        assert sum(r["state"] == "running" for owner in (a, b) for r in repo.active_update_request(owner)["queue"]) == 3
        repo.set_browser_settings(admin, "playwright", policies, total=12)
        wait_until(lambda: len(calls) == 8)
        gate.set()
        wait_until(lambda: not repo.active_update_request(a) and not repo.active_update_request(b))
    finally:
        gate.set()
        runtime.stop()
