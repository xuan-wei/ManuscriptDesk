from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from manuscript_desk.automation_runtime import AutomationRuntime
from manuscript_desk.automation_summaries import STAGE_LABELS, project_automation_summary
from manuscript_desk.credentials import Credentials
from manuscript_desk.scholarone_tracker import ScholarOneTracker
from manuscript_desk.tracking_models import BrowserTimeoutError
from manuscript_desk.tracking_service import TrackingService
from test_app_integration import add_user, build, html_login
from test_tracking_automation import config, enqueue_update, run_batch


@pytest.mark.parametrize(
    "label,stage",
    [
        ("Submitted Manuscripts", "submitted_switch"),
        ("Manuscripts with Decisions", "decisions_switch"),
        ("Manuscripts I Have Co-Authored", "coauthor_switch"),
    ],
)
def test_switch_failure_is_not_a_partial_success(monkeypatch, label, stage):
    link = SimpleNamespace(text=label, is_displayed=lambda: True, get_attribute=lambda _: None)

    def find(by, selector):
        return [link] if selector == "a" or label in selector else []

    tracker = ScholarOneTracker.__new__(ScholarOneTracker)
    tracker.driver = SimpleNamespace(current_url="https://mc.manuscriptcentral.com/demo", find_elements=find)
    monkeypatch.setattr(tracker, "login_to_journal", lambda *_: True)
    monkeypatch.setattr(tracker, "navigate_to_author_dashboard", lambda: True)

    def timeout(*args, **kwargs):
        raise BrowserTimeoutError()

    monkeypatch.setattr(tracker, "_queue_state", lambda *_: "")
    monkeypatch.setattr(tracker, "_switch_queue", timeout)
    with pytest.raises(BrowserTimeoutError):
        tracker.fetch({"journal_url": tracker.driver.current_url}, Credentials("test", "synthetic"))
    assert tracker.stage == stage


@pytest.mark.parametrize(
    "stage", ["decisions_switch", "coauthor_switch", "login_response", "author_dashboard", "private text"]
)
def test_stage_propagation_and_redaction(tmp_path, caplog, stage):
    repo, store, _, app = build(tmp_path)
    owner = add_user(repo, "demo@example.test")
    config(repo, store, owner, "Sample")

    class Timeout:
        def fetch(self, cfg, credentials):
            self.stage = stage
            raise BrowserTimeoutError()

        def close(self):
            pass

    runtime = AutomationRuntime(repo, store, "https://example.test")
    runtime.tracking = TrackingService(repo, store, provider_factory=lambda *_: Timeout())
    summary = run_batch(runtime, owner, enqueue_update(repo, owner))
    client = TestClient(app)
    html_login(client, "demo@example.test")
    status = client.get("/api/update/status").json()
    runs = client.get("/api/automation/runs").json()
    assert summary["failed_journals"] == 1 and summary["automatic_retries"] == 1
    expected = stage if stage in STAGE_LABELS else None
    for row in (summary["failures"][0], status["journals"][0], runs["runs"][0]["summary"]["failures"][0]):
        assert row.get("failure_stage") == expected
    if expected:
        assert STAGE_LABELS[stage] in status["message"] and STAGE_LABELS[stage] in status["journals"][0]["message"]
        assert caplog.text.count("stage=" + stage) >= 2
    assert "private text" not in str((status, runs, caplog.text))
    redacted = project_automation_summary({"failures": [{"failure_stage": ["private text"]}]}, status="failed")
    assert "failure_stage" not in redacted["failures"][0]


@pytest.mark.parametrize("retry", ["timeout", "recovered", "unsafe"])
def test_coauthor_interruption_preserves_only_confirmed_snapshots(tmp_path, retry):
    from manuscript_desk.provider_origins import UnsafeNavigationError
    from manuscript_desk.scholarone_tracker import ManuscriptStatus

    repo, store, _, app = build(tmp_path)
    owner = add_user(repo, "demo@example.test")
    jid = config(repo, store, owner, "Sample")
    repo.save_manuscript(
        owner,
        jid,
        dict(
            original_id="PREV",
            manuscript_id="PREV",
            author_role="coauthor",
            recorded_at="2026-01-01 00:00:00",
            status="Under Review",
        ),
    )
    attempts = []

    class Interrupted(ScholarOneTracker):
        def __init__(self):
            self.driver = None
            attempts.append(self)

        def login_to_journal(self, *args):
            return True

        def navigate_to_author_dashboard(self):
            return True

        def get_manuscripts_submitted_by_me(self):
            return [
                ManuscriptStatus("", mid, "Synthetic title", "", "", "Under Review", "Under Review", "")
                for mid in ("draft", f"PRIMARY-{len(attempts)}")
            ]

        def get_manuscripts_submitted_by_coauthors(self):
            self.stage = "coauthor_switch"
            if len(attempts) == 2:
                if retry == "recovered":
                    return [ManuscriptStatus("", "CO", "Synthetic title", "", "", "Under Review", "Under Review", "")]
                if retry == "unsafe":
                    raise UnsafeNavigationError()
            raise BrowserTimeoutError()

    runtime = AutomationRuntime(repo, store, "https://example.test")
    runtime.tracking = TrackingService(repo, store, provider_factory=lambda *_: Interrupted())
    summary = run_batch(runtime, owner, enqueue_update(repo, owner))
    assert len(attempts) == 2
    with repo.connection() as conn:
        records = conn.execute("SELECT manuscript_id,author_role FROM manuscript_records ORDER BY id").fetchall()
        logs = conn.execute("SELECT success,manuscripts_found FROM query_logs").fetchall()
        assert not any(
            "Synthetic title" in row[0] for row in conn.execute("SELECT payload_json FROM automation_run_requests")
        )
    assert tuple(records[0]) == ("PREV", "coauthor")
    if retry == "unsafe":
        assert len(records) == 1 and summary["result"] == "failed" and tuple(logs[0]) == (0, 0)
        return
    assert tuple(records[1]) == ("PRIMARY-2", "primary") and len(logs) == 1
    if retry == "recovered":
        assert len(records) == 3 and tuple(records[-1]) == ("CO", "coauthor")
        assert summary["result"] == "success" and tuple(logs[0]) == (1, 2)
        return
    assert len(records) == 2 and tuple(logs[0]) == (0, 1)
    assert summary["result"] == "partial" and summary["successful_journals"] == 0 and summary["failed_journals"] == 1
    assert all(not card["representative"]["missing_in_latest_query"] for card in repo.manuscript_cards(owner))
    client = TestClient(app)
    html_login(client, "demo@example.test")
    status = client.get("/api/update/status").json()
    run = client.get("/api/automation/runs").json()["runs"][0]
    assert run["retry_targets"][0]["config_id"] == jid
    assert run["summary"]["failures"][0]["primary_saved"] == 1
    assert status["journals"][0]["primary_saved"] == 1 and "查询不完整" in status["message"]
    assert "查询不完整" in client.get("/updates").text
    assert "PRIMARY-2" not in str((status, run))


@pytest.mark.parametrize(
    "bad", [{"provider": "editorial_manager"}, {"journal_config_id": -1}, {"author_role": "coauthor"}]
)
def test_primary_checkpoint_rejects_untrusted_scope(tmp_path, bad):
    repo, store, _, _ = build(tmp_path)
    owner = add_user(repo, "demo@example.test")
    jid = config(repo, store, owner, "Sample")
    row = dict(
        original_id="TEST", manuscript_id="TEST", provider="scholarone", journal_config_id=jid, author_role="primary"
    )
    with pytest.raises(ValueError):
        repo.persist_journal_result(
            owner, jid, dict(success=False, outcome="primary_only", manuscripts=[dict(row, **bad)])
        )
    assert not repo.latest_manuscripts(owner)
