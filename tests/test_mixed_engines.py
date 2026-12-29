import json
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from manuscript_desk.automation_runtime import AutomationRuntime
from manuscript_desk.browser_engines import PROVIDERS, Provider, browser_policy, resolve_engine
from manuscript_desk.provider_origins import (
    PROVIDER_ORIGINS,
    ProviderOrigin,
    SafeProviderNavigation,
    UnsafeNavigationError,
)
from manuscript_desk.repository import Repository
from manuscript_desk.schema import connect, migrate_database
from manuscript_desk.tracking_models import BrowserTabCrashedError, ProviderLoginError
from manuscript_desk.tracking_service import TenantRunContext, TrackingService
from test_app_integration import add_user, build, html_login, session_csrf
from test_tracking_automation import config, enqueue_update, setup, wait_until


def rules(first="selenium", second="playwright", parallel=1, gap=0):
    return {
        "scholarone": dict(engine=first, parallel=parallel, gap=gap),
        "editorial_manager": dict(engine=second, parallel=2, gap=0),
    }


def test_v10_existing_configs_inherit_and_keep_data(tmp_path):
    repo, store, owner, _ = setup(tmp_path)
    a = config(repo, store, owner, "A")
    config(repo, store, owner, "B", "editorial_manager")
    repo.save_manuscript(owner, a, dict(original_id="M", manuscript_id="M"))
    with connect(repo.db_path) as conn:
        conn.execute("ALTER TABLE app_settings DROP COLUMN browser_policy_json")
        conn.execute("ALTER TABLE journal_configs DROP COLUMN browser_engine")
        conn.execute("UPDATE app_schema SET version=10,application_compatibility='manuscript-desk-multitenant-v10'")
        previous = [dict(row) for row in conn.execute("select * from journal_configs order by id")]
    migrate_database(repo.db_path)
    migrate_database(repo.db_path)
    repo = Repository(repo.db_path)
    assert repo.list_journal_configs(owner) == [dict(c, browser_engine="") for c in previous]
    assert [c["effective_engine"] for c in repo.list_journal_configs_for_browser(owner)] == ["selenium", "playwright"]
    with repo.connection() as conn:
        assert not conn.execute("pragma foreign_key_check").fetchall()
        assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
        assert conn.execute("select count(*) from manuscript_records").fetchone()[0] == 1


def test_admin_policy_and_tenant_override(tmp_path):
    repo, store, _, app = build(tmp_path)
    admin = add_user(repo, "admin@example.test", admin=True)
    owner = add_user(repo, "alice@example.test")
    add_user(repo, "bob@example.test")
    a, u, b = TestClient(app), TestClient(app), TestClient(app)
    for client, identity in ((a, "admin"), (u, "alice"), (b, "bob")):
        html_login(client, identity + "@example.test")
    url = "/admin/settings/engines"
    assert "浏览器引擎" in a.get("/admin/settings").text
    form = dict(
        default_engine="playwright",
        scholarone_engine="",
        scholarone_parallel="2",
        scholarone_gap="1",
        editorial_manager_engine="selenium",
        editorial_manager_parallel="1",
        editorial_manager_gap="0",
    )
    assert a.post(url, data=form).status_code == 403
    assert u.post(url, data=dict(form, csrf_token=session_csrf(u)), follow_redirects=False).status_code == 303
    with pytest.raises(PermissionError):
        repo.set_browser_settings(owner, "selenium", rules())
    form["csrf_token"] = session_csrf(a)
    before = repo.browser_settings()
    for bad in [
        dict(default_engine="unsupported"),
        dict(scholarone_engine="custom"),
        dict(editorial_manager_parallel="0"),
        dict(scholarone_gap="-1"),
        dict(scholarone_gap="61"),
        dict(scholarone_parallel="7"),
        dict(unknown="on"),
    ]:
        assert a.post(url, data=dict(form, **bad)).status_code == 400
        assert repo.browser_settings() == before
    headers = {"X-CSRF-Token": session_csrf(u)}
    payload = dict(
        journal_name="Example",
        journal_url="https://mc.manuscriptcentral.com/example",
        username="demo",
        password="test-only",
    )
    path = "/api/journal-configs"
    for val in ["other", None, [], True]:
        assert u.post(path, json=dict(payload, browser_engine=val), headers=headers).status_code == 400
    assert not repo.list_journal_configs(owner)
    assert u.post(path, json=payload, headers=headers).status_code == 200

    def current():
        return u.get(path).json()["configs"][0]

    assert current()["effective_engine"] == "selenium"
    ref = repo.list_journal_configs(owner)[0]["credential_ref"]
    assert "浏览器设置已保存" in a.post(url, data=form).text
    assert current()["effective_engine"] == "playwright" and not current()["browser_engine"]
    assert u.get("/api/update/status").json()["provider_limits"] == {"scholarone": 2, "editorial_manager": 1}
    assert "浏览器引擎" in u.get("/config").text and "间隔 1 秒" in u.get("/updates").text
    assert Repository(repo.db_path).browser_settings()["providers"]["editorial_manager"]["effective"] == "selenium"
    edit = path + "/" + str(current()["id"])
    payload["password"] = ""
    assert u.put(edit, json=dict(payload, browser_engine="selenium")).status_code == 403
    assert (
        b.put(
            edit, json=dict(payload, browser_engine="selenium"), headers={"X-CSRF-Token": session_csrf(b)}
        ).status_code
        == 404
    )
    for val in ("selenium", "playwright", ""):
        assert u.put(edit, json=dict(payload, browser_engine=val), headers=headers).status_code == 200
        assert u.put(edit, json=payload, headers=headers).status_code == 200
        assert current()["browser_engine"] == val and current()["effective_engine"] == (val or "playwright")
    assert store.read(ref) == "test-only" and repo.list_journal_configs(owner)[0]["credential_ref"] == ref
    assert ref not in u.get("/config").text and "test-only" not in u.get("/config").text
    with repo.connection() as conn:
        assert (
            conn.execute(
                "select count(*) from audit_events where actor_user_id=? and action='set_browser_engines'", (admin,)
            ).fetchone()[0]
            == 1
        )


def test_third_provider_capabilities(monkeypatch, tmp_path):
    monkeypatch.setitem(PROVIDER_ORIGINS, "demo", ProviderOrigin("demo", "Demo Portal", "example.test"))
    monkeypatch.setitem(PROVIDERS, "demo", Provider({"selenium": object}))
    repo, _, owner, _ = setup(tmp_path)
    row = dict(journal_name="Sample", journal_url="https://example.test/demo", provider="demo")
    assert resolve_engine(row, browser_policy({"default": "playwright"})) == "selenium"
    with pytest.raises(ValueError):
        repo.create_journal_config(owner, dict(row, browser_engine="playwright"))
    repo.create_journal_config(owner, row)
    assert repo.list_journal_configs_for_browser(owner)[0]["effective_engine"] == "selenium"
    monkeypatch.setitem(PROVIDERS, "demo", Provider({"selenium": object, "playwright": object}))
    assert resolve_engine(row, browser_policy({"default": "playwright"})) == "playwright"
    assert resolve_engine(dict(row, browser_engine="selenium"), browser_policy({"default": "playwright"})) == "selenium"


def test_queue_switches_only_pending_and_preserves_engine_history(tmp_path, monkeypatch):
    repo, store, owner, bob = setup(tmp_path)
    admin = add_user(repo, "admin@example.test", admin=True)
    ids = [config(repo, store, owner, name) for name in "AB"]
    config(repo, store, owner, "C", "editorial_manager")
    repo.set_browser_settings(admin, "playwright", rules())
    started = threading.Event()
    release = threading.Event()
    calls = []

    class Sync:
        def __init__(self, headless):
            assert headless

        def fetch(self, cfg, credentials):
            calls.append(("selenium", cfg["journal_name"]))
            started.set()
            assert release.wait(6)
            raise ProviderLoginError("provider_entry_denied")

        def close(self):
            pass

    class Async:
        def __init__(self, page):
            pass

        async def fetch(self, cfg, credentials):
            calls.append(("playwright", cfg["journal_name"]))
            return [dict(original_id=str(cfg["id"]), manuscript_id=str(cfg["id"]))]

    import asyncio

    for spec in PROVIDERS.values():
        monkeypatch.setitem(spec.adapters, "selenium", Sync)
        monkeypatch.setitem(spec.adapters, "playwright", Async)
    runtime = AutomationRuntime(repo, store, "https://example.test")
    monkeypatch.setattr(runtime.tracking.pool, "run", lambda op, headless: asyncio.run(op(object())))
    enqueue_update(repo, owner)
    try:
        runtime.start()
        assert started.wait(5)
        wait_until(lambda: ("playwright", "C") in calls)
        q = repo.active_update_request(owner)["queue"]
        assert q[0]["engine"] == "selenium" and q[1]["state"] == "queued" and "engine" not in q[1]
        repo.set_browser_settings(admin, "playwright", rules(first=""))
        assert enqueue_update(repo, owner, ids)["added"] == 0
        release.set()
        wait_until(lambda: not repo.active_update_request(owner))
    finally:
        release.set()
        runtime.stop()
    assert sorted(calls) == [("playwright", "B"), ("playwright", "C"), ("selenium", "A")]
    repo.set_browser_settings(admin, "selenium", rules(second="selenium"))
    log = repo.list_automation_runs(owner)[0]
    assert [(v["name"], v["engine"], v["state"]) for v in log["journal_timings"]] == [
        ("A", "selenium", "failed"),
        ("B", "playwright", "success"),
        ("C", "playwright", "success"),
    ]
    assert all(v["seconds"] >= 0 for v in log["journal_timings"])
    assert not repo.list_automation_runs(bob) and "same@example.test" not in json.dumps(log)
    assert log["retry_targets"] == [{"config_id": ids[0], "name": "A"}]


def test_transient_retry_pinned_and_no_fallback(tmp_path, monkeypatch):
    repo, store, owner, _ = setup(tmp_path)
    admin = add_user(repo, "admin@example.test", admin=True)
    config(repo, store, owner, "Journal")
    svc = TrackingService(repo, store)
    seen = []

    class Tracker:
        def __init__(self, headless):
            seen.append("created")

        def fetch(self, cfg, credentials):
            if len(seen) == 1:
                repo.set_browser_settings(admin, "playwright", rules(first="playwright"))
                raise BrowserTabCrashedError()
            return [dict(original_id="P", manuscript_id="P")]

        def close(self):
            seen.append("closed")

    monkeypatch.setitem(PROVIDERS["scholarone"].adapters, "selenium", Tracker)
    monkeypatch.setattr("manuscript_desk.tracking_service.random.uniform", lambda *_: 0)
    monkeypatch.setattr(svc.pool, "run", lambda *_args, **_kw: pytest.fail("unexpected fallback"))
    try:
        result = svc.track_journals(TenantRunContext(owner, owner))
    finally:
        svc.close()
    assert seen == ["created", "closed"] * 2 and result["recovered_journals"] == 1
    assert result["journal_results"][0]["engine"] == "selenium"


@pytest.mark.parametrize(
    "urls",
    [["https://evil.example.test", None], ["https://www.editorialmanager.com/login", "https://evil.example.test/post"]],
)
def test_invalid_frame_or_form_rejected(urls):
    driver = SimpleNamespace(current_url="https://www.editorialmanager.com/wrap", execute_script=lambda *_: urls)
    with pytest.raises(UnsafeNavigationError):
        SafeProviderNavigation(driver, "editorial_manager").before_credentials(object())


def test_provider_gap_and_cap_span_engines(tmp_path, monkeypatch):
    repo, store, owner, _ = setup(tmp_path)
    admin = add_user(repo, "admin@example.test", admin=True)
    repo.set_browser_settings(admin, "selenium", rules(parallel=2, gap=1))
    ids = [config(repo, store, owner, n) for n in "ABC"]
    row = repo.list_journal_configs(owner)[1]
    repo.update_journal_config(owner, ids[1], dict(row, browser_engine="playwright"))
    service = AutomationRuntime(repo, store, "https://example.test")
    calls = []
    release = threading.Event()

    class Slow:
        def fetch(self, cfg, credentials):
            calls.append((cfg["id"], time.monotonic()))
            assert release.wait(7)
            return [dict(original_id=str(cfg["id"]), manuscript_id=str(cfg["id"]))]

        def close(self):
            pass

    service.tracking.provider_factory = lambda *_: Slow()
    repo.enqueue_run(owner, "update", datetime.now(timezone.utc).isoformat())
    try:
        service.start()
        wait_until(lambda: len(calls) == 2)
        assert calls[1][1] - calls[0][1] >= 1
        assert [r.get("engine") for r in repo.active_update_request(owner)["queue"]] == ["selenium", "playwright", None]
        time.sleep(1.3)
        assert len(calls) == 2
        release.set()
        wait_until(lambda: not repo.active_update_request(owner))
        assert [c[0] for c in calls] == ids
    finally:
        release.set()
        service.stop()
