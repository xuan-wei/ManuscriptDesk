import hashlib
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from manuscript_desk.automation_runtime import AutomationRuntime
from manuscript_desk.browser_engines import PROVIDERS
from manuscript_desk.repository import Repository
from manuscript_desk.schema import create_database
from manuscript_desk.secrets_store import SecretStore
from manuscript_desk.security import hash_password
from manuscript_desk.tracking_models import (
    BrowserTabCrashedError,
    BrowserTimeoutError,
    ProviderContractError,
    ProviderLoginError,
    ProviderUnavailableError,
    TrackingDiagnosticCode,
)
from manuscript_desk.tracking_service import TenantRunContext, TrackingService


def setup(tmp_path):
    db = tmp_path / "tenant.db"
    create_database(db)
    repo = Repository(db)
    secrets = SecretStore(tmp_path / "secrets")
    alice = repo.create_user(
        "alice@example.test", "Alice", hash_password("correct horse battery staple1"), verified=True
    )
    bob = repo.create_user("bob@example.test", "Bob", hash_password("correct horse battery staple1"), verified=True)
    return repo, secrets, alice, bob


def config(repo, secrets, owner, name, provider="scholarone", username="same@example.test"):
    ref = secrets.write(str(owner), "credentials", "test-password")
    return repo.create_journal_config(
        owner,
        {
            "journal_name": name,
            "journal_url": "https://example.test",
            "username": username,
            "provider": provider,
            "credential_ref": ref,
        },
    )


class FakeProvider:
    def fetch(self, cfg, credentials):
        assert credentials.password == "test-password"
        return [
            {
                "original_id": "COLLIDE",
                "manuscript_id": "COLLIDE",
                "title": cfg["journal_name"],
                "status": "Under Review",
                "detailed_status": "Under Review",
            }
        ]

    def close(self):
        pass


def test_tracking_colliding_ids_stays_tenant_scoped(tmp_path):
    repo, secrets, alice, bob = setup(tmp_path)
    config(repo, secrets, alice, "Alice Journal")
    config(repo, secrets, bob, "Bob Journal")
    service = TrackingService(repo, secrets, provider_factory=lambda provider, headless: FakeProvider())
    service.track_journals(TenantRunContext(alice, alice))
    service.track_journals(TenantRunContext(bob, bob))
    assert [r["title"] for r in repo.latest_manuscripts(alice)] == ["Alice Journal"]
    assert [r["title"] for r in repo.latest_manuscripts(bob)] == ["Bob Journal"]


def test_tracking_retries_browser_crash_once_with_fresh_tracker(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    config(repo, secrets, alice, "Crash Journal")
    trackers = []

    class CrashThenSucceed:
        def __init__(self, should_crash):
            self.should_crash = should_crash
            self.closed = False

        def fetch(self, cfg, credentials):
            if self.should_crash:
                raise BrowserTabCrashedError()
            return [{"original_id": "OK", "manuscript_id": "OK", "title": cfg["journal_name"]}]

        def close(self):
            self.closed = True

    def factory(_provider, _headless):
        tracker = CrashThenSucceed(not trackers)
        trackers.append(tracker)
        return tracker

    summary = TrackingService(repo, secrets, provider_factory=factory).track_journals(TenantRunContext(alice, alice))

    assert summary["result"] == "success"
    assert summary["automatic_retries"] == summary["recovered_journals"] == 1
    assert len(trackers) == 2 and all(tracker.closed for tracker in trackers)
    assert [row["original_id"] for row in repo.latest_manuscripts(alice)] == ["OK"]


def test_tracking_retries_provider_unavailable_once_with_fresh_tracker(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    config(repo, secrets, alice, "Slow Journal")
    trackers = []

    class TimeoutThenSucceed:
        def __init__(self, should_fail):
            self.should_fail = should_fail
            self.closed = False

        def fetch(self, cfg, credentials):
            if self.should_fail:
                raise ProviderUnavailableError()
            return [{"original_id": "OK", "manuscript_id": "OK", "title": cfg["journal_name"]}]

        def close(self):
            self.closed = True

    def factory(_provider, _headless):
        tracker = TimeoutThenSucceed(not trackers)
        trackers.append(tracker)
        return tracker

    summary = TrackingService(repo, secrets, provider_factory=factory).track_journals(TenantRunContext(alice, alice))

    assert summary["result"] == "success"
    assert summary["automatic_retries"] == summary["recovered_journals"] == 1
    assert len(trackers) == 2 and all(tracker.closed for tracker in trackers)
    with repo.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM query_logs WHERE owner_user_id=?", (alice,)).fetchone()[0] == 1


def test_tracking_does_not_retry_unclassified_failure(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    config(repo, secrets, alice, "Broken Journal")
    trackers = []

    class DeterministicFailure:
        def __init__(self):
            self.closed = False

        def fetch(self, _cfg, _credentials):
            raise KeyError("unexpected response shape")

        def close(self):
            self.closed = True

    def factory(_provider, _headless):
        tracker = DeterministicFailure()
        trackers.append(tracker)
        return tracker

    summary = TrackingService(repo, secrets, provider_factory=factory).track_journals(TenantRunContext(alice, alice))

    assert summary["error"] == "tracking_failed"
    assert len(trackers) == 1 and trackers[0].closed


def test_tracking_retries_browser_timeout_once_with_fresh_tracker(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    config(repo, secrets, alice, "Timeout Journal")
    trackers = []

    class TimeoutThenSucceed:
        def __init__(self, should_fail):
            self.should_fail = should_fail
            self.closed = False

        def fetch(self, cfg, credentials):
            if self.should_fail:
                raise BrowserTimeoutError(TrackingDiagnosticCode.PROVIDER_LOGIN_RESPONSE_TIMEOUT)
            return [{"original_id": "OK", "manuscript_id": "OK", "title": cfg["journal_name"]}]

        def close(self):
            self.closed = True

    def factory(_provider, _headless):
        tracker = TimeoutThenSucceed(not trackers)
        trackers.append(tracker)
        return tracker

    summary = TrackingService(repo, secrets, provider_factory=factory).track_journals(TenantRunContext(alice, alice))

    assert summary["result"] == "success"
    assert summary["automatic_retries"] == summary["recovered_journals"] == 1
    assert len(trackers) == 2 and all(tracker.closed for tracker in trackers)


@pytest.mark.parametrize("provider", ["scholarone", "editorial_manager"])
@pytest.mark.parametrize(
    "diagnostic",
    [TrackingDiagnosticCode.PROVIDER_LOGIN_FORM_TIMEOUT, TrackingDiagnosticCode.PROVIDER_LOGIN_RESPONSE_TIMEOUT],
)
@pytest.mark.parametrize("recover", [True, False])
def test_login_timeout_retry_in_real_queue(tmp_path, provider, diagnostic, recover):
    repo, store, owner, _ = setup(tmp_path)
    config(repo, store, owner, "Example", provider)
    trackers = []

    class Timeout(FakeProvider):
        closed = False
        stage = (
            "login_response" if diagnostic == TrackingDiagnosticCode.PROVIDER_LOGIN_RESPONSE_TIMEOUT else "login_form"
        )

        def fetch(self, cfg, credentials):
            if not recover or len(trackers) == 1:
                raise ProviderLoginError(diagnostic)
            return super().fetch(cfg, credentials)

        def close(self):
            self.closed = True

    def factory(_provider, _headless):
        assert all(t.closed for t in trackers)
        trackers.append(Timeout())
        return trackers[-1]

    runtime = AutomationRuntime(repo, store, "https://example.test")
    runtime.tracking = TrackingService(repo, store, provider_factory=factory)
    summary = run_batch(runtime, owner, enqueue_update(repo, owner))
    assert summary["automatic_retries"] == 1 and summary["recovered_journals"] == int(recover)
    assert len(trackers) == 2 and all(t.closed for t in trackers)
    assert summary["result"] == ("success" if recover else "failed")
    if not recover:
        failure = summary["failures"][0]
        assert failure["diagnostic_code"] == diagnostic.value and failure["retry_count"] == 1
        assert failure["failure_stage"] == Timeout.stage
    with repo.connection() as conn:
        assert [tuple(row) for row in conn.execute("SELECT success,manuscripts_found FROM query_logs")] == [
            (int(recover), int(recover))
        ]
        assert conn.execute("SELECT count(*) FROM manuscript_records").fetchone()[0] == int(recover)


def test_tracking_contract_error_is_terminal_and_carries_diagnostic(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    config_id = config(repo, secrets, alice, "Layout Journal")
    repo.save_manuscript(
        alice,
        config_id,
        {"original_id": "OLD", "manuscript_id": "OLD", "title": "Existing", "status": "Under Review"},
    )
    trackers = []

    class ContractFailure:
        def __init__(self):
            self.closed = False

        def fetch(self, _cfg, _credentials):
            raise ProviderContractError(TrackingDiagnosticCode.PROVIDER_TABLE_HEADERS_CHANGED)

        def close(self):
            self.closed = True

    def factory(_provider, _headless):
        tracker = ContractFailure()
        trackers.append(tracker)
        return tracker

    now = datetime.now(timezone.utc).replace(microsecond=0)
    request = repo.enqueue_run(alice, "update", now.isoformat(), requested_by_user_id=alice)["request"]
    claimed = repo.claim_next_run(alice, "worker", now=now)
    run_id = repo.start_claimed_run(alice, claimed["id"], "worker")
    service = TrackingService(repo, secrets, provider_factory=factory)
    summary = service.track_journals(TenantRunContext(alice, alice, claimed["id"], run_id))
    repo.finish_run(alice, run_id, summary.get("result", "failed"), summary)

    # Deterministic layout regressions are never retried.
    assert len(trackers) == 1 and trackers[0].closed
    assert summary["journal_results"][0]["error_code"] == "tracking_failed"
    assert summary["journal_results"][0]["diagnostic_code"] == "provider_table_headers_changed"
    # Prior snapshot is retained.
    assert [row["original_id"] for row in repo.latest_manuscripts(alice)] == ["OLD"]

    item = repo.get_run_request(alice, request["id"])
    failure = item["summary"]["failures"][0]
    assert failure == {
        "code": "tracking_failed",
        "diagnostic_code": "provider_table_headers_changed",
        "journal_name": "Layout Journal",
        "retry_count": 0,
    }
    rendered = json.dumps(item["summary"])
    assert "missing_headers" not in rendered and "TimeoutException" not in rendered


def test_editorial_manager_row_contract_error_is_safe():
    from manuscript_desk.editorial_manager_tracker import EditorialManagerTracker

    with pytest.raises(ProviderContractError) as excinfo:
        EditorialManagerTracker.parse_row_values(
            {"manuscript_id": 0},
            [""],
            "submissions_being_processed",
            "Layout Journal",
            7,
            "sitekey",
        )
    assert excinfo.value.error_code.value == "tracking_failed"
    assert excinfo.value.diagnostic_code == "provider_row_data_incomplete"
    assert "Layout Journal" not in str(excinfo.value)


def test_tracking_does_not_retry_auth_failure_or_persist_payload(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    config_id = config(repo, secrets, alice, "Auth Journal")
    repo.save_manuscript(
        alice,
        config_id,
        {"original_id": "OLD", "manuscript_id": "OLD", "title": "Existing", "status": "Under Review"},
    )
    created = []

    class AuthFailure:
        def fetch(self, _cfg, _credentials):
            raise ProviderLoginError()

        def close(self):
            pass

    def factory(_provider, _headless):
        created.append(1)
        return AuthFailure()

    summary = TrackingService(repo, secrets, provider_factory=factory).track_journals(TenantRunContext(alice, alice))

    assert summary["error"] == "provider_login_failed"
    assert len(created) == 1
    assert [row["original_id"] for row in repo.latest_manuscripts(alice)] == ["OLD"]
    assert summary["journal_results"][0]["manuscripts"] == []
    assert summary["journal_results"][0]["error_message"] == ""


def test_tracking_worker_capacity_matches_selected_engine(monkeypatch, tmp_path):
    repo, secrets, _, _ = setup(tmp_path)
    monkeypatch.delenv("MANUSCRIPT_DESK_MAX_BROWSER_WORKERS", raising=False)
    monkeypatch.delenv("MANUSCRIPT_DESK_BROWSER_ENGINE", raising=False)
    assert TrackingService(repo, secrets).max_workers == 6
    monkeypatch.setenv("MANUSCRIPT_DESK_MAX_BROWSER_WORKERS", "10")
    assert TrackingService(repo, secrets).max_workers == 10
    monkeypatch.setenv("MANUSCRIPT_DESK_MAX_BROWSER_WORKERS", "12")
    service = TrackingService(repo, secrets)
    assert service.max_workers == 12 and service.pool.limit == 6
    monkeypatch.setenv("MANUSCRIPT_DESK_MAX_BROWSER_WORKERS", "3")
    assert TrackingService(repo, secrets).max_workers == 3
    monkeypatch.setenv("MANUSCRIPT_DESK_BROWSER_ENGINE", "selenium")
    monkeypatch.delenv("MANUSCRIPT_DESK_MAX_BROWSER_WORKERS")
    assert TrackingService(repo, secrets).max_workers == 2
    monkeypatch.setenv("MANUSCRIPT_DESK_MAX_BROWSER_WORKERS", "99")
    assert TrackingService(repo, secrets).max_workers == 12
    assert TrackingService(repo, secrets, max_workers=0).max_workers == 1


class RecordingProvider:
    fetched = []

    def fetch(self, cfg, credentials):
        self.fetched.append(cfg["id"])
        return []

    def close(self):
        pass


def test_starred_update_runs_only_persisted_target_journals(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    first = config(repo, secrets, alice, "First")
    second = config(repo, secrets, alice, "Second")
    third = config(repo, secrets, alice, "Third")
    for config_id, original_id in ((first, "A"), (second, "B"), (third, "C")):
        repo.save_manuscript(
            alice,
            config_id,
            {
                "original_id": original_id,
                "manuscript_id": original_id,
                "title": original_id,
                "journal": original_id,
                "status": "Under Review",
                "detailed_status": "Under Review",
            },
        )
    repo.toggle_star(alice, "A")
    repo.toggle_star(alice, "B")
    target = repo.starred_update_target(alice)
    assert target["enabled_journal_config_ids"] == [first, second]

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    request = repo.enqueue_run(
        alice,
        "update",
        now,
        requested_by_user_id=alice,
        payload={"update_scope": "starred", "journal_config_ids": target["enabled_journal_config_ids"]},
    )["request"]
    repo.toggle_star(alice, "C")
    RecordingProvider.fetched = []
    runtime = AutomationRuntime(repo, secrets, "https://desk.example.test")
    runtime.tracking = TrackingService(repo, secrets, provider_factory=lambda provider, headless: RecordingProvider())
    claimed = repo.claim_next_run(alice, runtime.worker_id)
    run_id = repo.start_claimed_run(alice, claimed["id"], runtime.worker_id)
    configs = repo.journal_configs_by_ids(alice, claimed["payload"]["journal_config_ids"])
    summary = runtime.tracking.track_journals(TenantRunContext(alice, alice, claimed["id"], run_id), configs)
    assert sorted(RecordingProvider.fetched) == [first, second]
    assert summary["attempted_journals"] == 2
    assert third not in RecordingProvider.fetched


def test_journal_update_payload_and_coverage_are_tenant_scoped(tmp_path):
    repo, _, alice, bob = setup(tmp_path)
    first = config(repo, _, alice, "First")
    second = config(repo, _, alice, "Second")
    foreign = config(repo, _, bob, "Foreign")
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    request = repo.enqueue_run(
        alice,
        "update",
        now,
        requested_by_user_id=alice,
        payload={"update_scope": "journal", "journal_config_ids": [first]},
    )
    assert request["request"]["payload"] == {"update_scope": "journal", "journal_config_ids": [first]}
    same = repo.enqueue_run(
        alice,
        "update",
        now,
        requested_by_user_id=alice,
        payload={"update_scope": "journal", "journal_config_ids": [first]},
    )
    different = repo.enqueue_run(
        alice,
        "update",
        now,
        requested_by_user_id=alice,
        payload={"update_scope": "journal", "journal_config_ids": [second]},
    )
    assert same["coverage"] == "same"
    assert different["coverage"] == "extended" and different["added"] == 1
    assert [r["journal_config_id"] for r in repo.active_update_request(alice)["queue"]] == [first, second]
    with pytest.raises(ValueError):
        repo._normalize_run_payload(alice, "update", {"update_scope": "journal", "journal_config_ids": []})
    with pytest.raises(ValueError):
        repo._normalize_run_payload(alice, "update", {"update_scope": "journal", "journal_config_ids": [first, second]})
    with pytest.raises(PermissionError):
        repo._normalize_run_payload(alice, "update", {"update_scope": "journal", "journal_config_ids": [foreign]})


def enqueue_update(repo, owner, ids=None, scope="selected"):
    return repo.enqueue_run(
        owner,
        "update",
        datetime.now(timezone.utc).isoformat(),
        payload={"update_scope": scope, "journal_config_ids": ids} if ids else None,
    )


def wait_until(fn):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if value := fn():
            return value
        time.sleep(0.02)
    raise AssertionError("timed out waiting for queue")


def run_batch(runtime, owner, req):
    try:
        runtime.start()
        wait_until(lambda: not runtime.repository.active_update_request(owner))
        return runtime.repository.get_run_request(owner, req["request"]["id"])["summary"]
    finally:
        runtime.stop()


@pytest.mark.parametrize("scope", ["journal", "working"])
def test_runtime_executes_only_persisted_journal_target(tmp_path, scope):
    repo, secrets, alice, _ = setup(tmp_path)
    first = config(repo, secrets, alice, "First")
    config(repo, secrets, alice, "Second")
    RecordingProvider.fetched = []
    runtime = AutomationRuntime(repo, secrets, "https://desk.example.test")
    runtime.tracking = TrackingService(repo, secrets, provider_factory=lambda *_: RecordingProvider())
    summary = run_batch(runtime, alice, enqueue_update(repo, alice, [first], scope))
    assert RecordingProvider.fetched == [first]
    assert summary["update_scope"] == scope and summary["requested_journals"] == 1


def test_working_items_and_update_target_use_visible_ongoing_manuscripts(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    first = config(repo, secrets, alice, "First")
    second = config(repo, secrets, alice, "Second")
    third = config(repo, secrets, alice, "Third")
    fourth = config(repo, secrets, alice, "Fourth")
    with repo.connection() as conn:
        conn.execute(
            "UPDATE journal_configs SET enabled=0 WHERE id=? AND owner_user_id=?",
            (second, alice),
        )
    for config_id, original_id, status in (
        (first, "REVIEW", "Under Review"),
        (second, "REVISION", "Revision"),
        (third, "ACCEPTED", "Accept"),
        (fourth, "HIDDEN", "Under Review"),
    ):
        repo.save_manuscript(
            alice,
            config_id,
            {
                "original_id": original_id,
                "manuscript_id": original_id,
                "title": original_id,
                "status": status,
                "detailed_status": status,
            },
        )
    repo.set_hidden(alice, "HIDDEN", True)

    assert {item["original_id"] for item in repo.email_items(alice, "working")} == {"REVIEW", "REVISION"}
    target = repo.working_update_target(alice)
    assert target == {
        "working_manuscript_count": 2,
        "journal_config_ids": [first, second],
        "enabled_journal_config_ids": [first],
    }


def test_working_update_payload_is_scoped_and_covered_by_all(tmp_path):
    repo, secrets, alice, bob = setup(tmp_path)
    first = config(repo, secrets, alice, "First")
    foreign = config(repo, secrets, bob, "Foreign")
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    request = repo.enqueue_run(
        alice,
        "update",
        now,
        requested_by_user_id=alice,
        payload={"update_scope": "working", "journal_config_ids": [first, first]},
    )
    assert request["request"]["payload"] == {"update_scope": "working", "journal_config_ids": [first]}
    duplicate = repo.enqueue_run(
        alice,
        "update",
        now,
        requested_by_user_id=alice,
        payload={"update_scope": "working", "journal_config_ids": [first]},
    )
    assert duplicate["coverage"] == "same"
    with pytest.raises(PermissionError):
        repo._normalize_run_payload(alice, "update", {"update_scope": "working", "journal_config_ids": [foreign]})

    repo.finish_run(
        alice,
        repo.start_claimed_run(alice, repo.claim_next_run(alice, "worker")["id"], "worker"),
        "success",
    )
    all_request = repo.enqueue_run(alice, "update", now, requested_by_user_id=alice)
    covered = repo.enqueue_run(
        alice,
        "update",
        now,
        requested_by_user_id=alice,
        payload={"update_scope": "working", "journal_config_ids": [first]},
    )
    assert all_request["created"] is True and covered["coverage"] == "superset"


def test_working_update_without_enabled_target_reports_working_reason(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    config_id = config(repo, secrets, alice, "Disabled")
    with repo.connection() as conn:
        conn.execute(
            "UPDATE journal_configs SET enabled=0 WHERE id=? AND owner_user_id=?",
            (config_id, alice),
        )
    runtime = AutomationRuntime(repo, secrets, "https://desk.example.test")
    summary = run_batch(runtime, alice, enqueue_update(repo, alice, [config_id], "working"))
    assert summary["result"] == "no_changes"
    assert summary["reason"] == "no_enabled_working_journals"
    assert summary["update_scope"] == "working"


def test_hidden_items_are_excluded_from_email_and_starred_targets(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    first = config(repo, secrets, alice, "First")
    second = config(repo, secrets, alice, "Second")
    for config_id, original_id in ((first, "A"), (second, "B")):
        repo.save_manuscript(
            alice,
            config_id,
            {
                "original_id": original_id,
                "manuscript_id": original_id,
                "title": original_id,
                "status": "Under Review",
                "detailed_status": "Under Review",
            },
        )
        repo.toggle_star(alice, original_id)
    repo.set_hidden(alice, "A", True)
    assert [item["original_id"] for item in repo.email_items(alice, "all")] == ["B"]
    assert [item["original_id"] for item in repo.email_items(alice, "starred")] == ["B"]
    target = repo.starred_update_target(alice)
    assert target["starred_manuscript_count"] == 1
    assert target["enabled_journal_config_ids"] == [second]

    journey = repo.create_submission_journey(alice, ["A", "B"])
    repo.set_hidden(alice, "A", False)
    repo.set_submission_journey_hidden(alice, journey["id"], True)
    assert repo.email_items(alice, "all") == []
    assert repo.starred_update_target(alice)["starred_manuscript_count"] == 0


def test_queue_claims_are_isolated_and_serialized(tmp_path):
    repo, _, alice, bob = setup(tmp_path)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    a = repo.enqueue_run(alice, "update", now.isoformat(), requested_by_user_id=alice)["request"]["id"]
    b = repo.enqueue_run(bob, "update", now.isoformat(), requested_by_user_id=bob)["request"]["id"]
    assert repo.claim_next_run(alice, "worker-a", now=now)["id"] == a
    assert repo.claim_next_run(alice, "worker-b", now=now) is None
    assert repo.claim_next_run(bob, "worker-b", now=now)["id"] == b
    later = now + timedelta(seconds=301)
    assert repo.claim_next_run(alice, "worker-c", now=later)["id"] == a


def test_active_run_uniqueness_and_terminal_requeue(tmp_path):
    repo, _, alice, bob = setup(tmp_path)
    now = datetime.now(timezone.utc).replace(microsecond=0)

    first = repo.enqueue_run(alice, "update", now.isoformat(), requested_by_user_id=alice)
    duplicate = repo.enqueue_run(alice, "update", (now + timedelta(seconds=1)).isoformat(), requested_by_user_id=alice)
    other_tenant = repo.enqueue_run(bob, "update", now.isoformat(), requested_by_user_id=bob)
    assert first["created"] is True
    assert duplicate["created"] is False
    assert duplicate["request"]["id"] == first["request"]["id"]
    assert other_tenant["created"] is True

    claimed = repo.claim_next_run(alice, "worker", now=now)
    run_id = repo.start_claimed_run(alice, claimed["id"], "worker")
    assert repo.finish_run(alice, run_id, "success", {"result": "success"})
    next_run = repo.enqueue_run(alice, "update", (now + timedelta(seconds=2)).isoformat(), requested_by_user_id=alice)
    assert next_run["created"] is True
    assert next_run["request"]["id"] != first["request"]["id"]


def test_email_run_uniqueness_is_per_job(tmp_path):
    repo, _, alice, _ = setup(tmp_path)
    first_job = repo.save_automation_job(
        alice,
        {
            "kind": "email",
            "name": "First",
            "cron_expression": "0 7 * * *",
            "recipients": ["alice@example.test"],
        },
    )
    second_job = repo.save_automation_job(
        alice,
        {
            "kind": "email",
            "name": "Second",
            "cron_expression": "0 8 * * *",
            "recipients": ["alice@example.test"],
        },
    )
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    first = repo.enqueue_run(alice, "email", now, job_id=first_job, requested_by_user_id=alice)
    duplicate = repo.enqueue_run(alice, "email", now, job_id=first_job, requested_by_user_id=alice)
    separate = repo.enqueue_run(alice, "email", now, job_id=second_job, requested_by_user_id=alice)
    assert first["created"] is True
    assert duplicate["created"] is False
    assert separate["created"] is True
    assert set(repo.active_email_requests(alice)) == {first_job, second_job}


def test_run_request_status_is_tenant_scoped(tmp_path):
    repo, _, alice, bob = setup(tmp_path)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    request = repo.enqueue_run(alice, "update", now.isoformat(), requested_by_user_id=alice)["request"]
    assert repo.get_run_request(alice, request["id"])["status"] == "queued"
    assert repo.get_run_request(bob, request["id"]) is None
    claimed = repo.claim_next_run(alice, "worker", now=now)
    assert repo.get_run_request(alice, claimed["id"])["status"] == "claimed"
    run_id = repo.start_claimed_run(alice, claimed["id"], "worker")
    running = repo.get_run_request(alice, claimed["id"])
    assert running["status"] == "running" and running["result"] == "running"
    repo.finish_run(alice, run_id, "partial", {"result": "partial", "failed_journals": 1})
    finished = repo.get_run_request(alice, claimed["id"])
    assert finished["status"] == "finished" and finished["result"] == "partial"
    assert finished["summary"]["failed_journals"] == 1


def test_run_summary_is_compact_on_write_and_read(tmp_path):
    repo, _, alice, bob = setup(tmp_path)
    own = config(repo, SecretStore(tmp_path / "extra-secrets"), alice, "Alice Journal")
    foreign = config(repo, SecretStore(tmp_path / "foreign-secrets"), bob, "Bob Journal")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    request = repo.enqueue_run(alice, "update", now.isoformat(), requested_by_user_id=alice)["request"]
    claimed = repo.claim_next_run(alice, "worker", now=now)
    run_id = repo.start_claimed_run(alice, claimed["id"], "worker")

    assert repo.finish_run(
        alice,
        run_id,
        "partial",
        {
            "result": "partial",
            "attempted_journals": 9,
            "successful_journals": 2,
            "failed_journals": 7,
            "results": {"Alice Journal": [{"title": "Secret title", "original_id": "SECRET-ID"}]},
            "journal_results": [
                {
                    "journal_config_id": own,
                    "success": False,
                    "error_code": "provider_login_failed",
                    "diagnostic_code": "provider_login_rejected",
                },
                {"journal_config_id": foreign, "success": False, "error_code": "raw traceback"},
                {
                    "journal_config_id": own,
                    "success": False,
                    "error_code": "tracking_failed",
                    "diagnostic_code": "missing_headers:Manuscript Number",
                },
                {"journal_config_id": own, "success": False, "error_code": "browser_timeout"},
                {"journal_config_id": own, "success": False, "error_code": "unsafe_provider_redirect"},
                {"journal_config_id": own, "success": False, "error_code": "credentials_unavailable"},
            ],
            "url": "https://private.example.test",
            "stack": "Traceback: password=secret",
        },
    )

    item = repo.get_run_request(alice, request["id"])
    summary = item["summary"]
    assert set(summary) == {
        "summary_version",
        "result",
        "kind",
        "attempted_journals",
        "successful_journals",
        "failed_journals",
        "failures",
        "historical",
    }
    assert len(summary["failures"]) == 5
    assert summary["failures"][0] == {
        "code": "provider_login_failed",
        "diagnostic_code": "provider_login_rejected",
        "journal_name": "Alice Journal",
    }
    assert "journal_name" not in summary["failures"][1]
    # A raw, non-allowlisted diagnostic string is dropped rather than exposed.
    assert "diagnostic_code" not in summary["failures"][2]
    rendered = json.dumps(summary)
    assert "Secret title" not in rendered and "SECRET-ID" not in rendered
    assert "private.example" not in rendered and "Traceback" not in rendered and "raw traceback" not in rendered
    assert "Manuscript Number" not in rendered
    with repo.connection() as conn:
        stored = conn.execute("SELECT summary_json FROM automation_job_runs WHERE id=?", (run_id,)).fetchone()[0]
    assert "Secret title" not in stored and "private.example" not in stored


def test_smtp_source_and_system_health_are_safe_and_owner_scoped(tmp_path):
    repo, _, alice, bob = setup(tmp_path)
    assert repo.get_user_smtp_source(alice) == "personal"
    assert repo.get_user_smtp_source(bob) == "personal"
    assert repo.get_system_smtp_health()["health"] == "unconfigured"

    config = repo.save_system_smtp(
        alice,
        {
            "host": "smtp.system.test",
            "port": 465,
            "security_mode": "ssl",
            "username": "system-user",
            "sender_address": "system@example.test",
            "sender_name": "System",
            "credential_ref": "users/00000000-0000-0000-0000-000000000000/smtp/ref",
        },
    )
    assert repo.get_system_smtp_health() == {
        "configured": True,
        "health": "untested",
        "selectable": False,
        "tested_at": None,
        "message": "系统发送通道尚未由管理员测试",
    }
    with pytest.raises(Exception, match="system_smtp_unavailable"):
        repo.set_user_smtp_source(alice, "system")

    assert repo.record_system_smtp_test(config["config_generation"], "success")
    repo.set_user_smtp_source(alice, "system")
    assert repo.get_user_smtp_source(alice) == "system"
    assert repo.get_user_smtp_source(bob) == "personal"
    resolved = repo.resolve_automation_smtp(alice)
    assert resolved["host"] == "smtp.system.test" and resolved["smtp_source"] == "system"

    repo.save_system_smtp(alice, {**config, "sender_name": "Changed"})
    assert repo.get_system_smtp_health()["health"] == "stale"
    with pytest.raises(Exception, match="system_smtp_unavailable"):
        repo.resolve_automation_smtp(alice)


def test_smtp_config_is_owned(tmp_path):
    repo, _, alice, bob = setup(tmp_path)
    repo.save_user_smtp(
        alice,
        {
            "host": "smtp.alice.test",
            "port": 465,
            "security_mode": "ssl",
            "sender_address": "alice@example.test",
            "credential_ref": f"users/{alice}/smtp/a",
        },
    )
    assert repo.get_user_smtp(alice)["host"] == "smtp.alice.test"
    assert repo.get_user_smtp(bob) is None


class RecordingSMTP:
    messages = []

    def __init__(self, *args, **kwargs):
        pass

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, username, password):
        pass

    def send_message(self, message, to_addrs=None):
        self.messages.append(message)

    def quit(self):
        pass

    def close(self):
        pass


def test_digest_html_marks_only_unread_statuses(monkeypatch, tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    smtp_ref = secrets.write(str(alice), "smtp", "smtp-password")
    repo.save_user_smtp(
        alice,
        {
            "host": "smtp.example.test",
            "port": 465,
            "security_mode": "ssl",
            "username": "alice",
            "sender_address": "alice@example.test",
            "sender_name": "Alice",
            "credential_ref": smtp_ref,
        },
    )
    config_id = repo.create_journal_config(
        alice,
        {
            "journal_name": "Journal",
            "journal_url": "https://example.test",
            "username": "alice",
            "provider": "scholarone",
        },
    )
    for original_id, title, status in (
        ("NEW", "New status paper", "Revision"),
        ("SAME", "Read status paper", "Under Review"),
    ):
        repo.save_manuscript(
            alice,
            config_id,
            {
                "original_id": original_id,
                "manuscript_id": original_id,
                "title": title,
                "journal": "Journal",
                "status": status,
                "detailed_status": status,
            },
        )
        repo.acknowledge(alice, original_id)
    repo.save_manuscript(
        alice,
        config_id,
        {
            "original_id": "NEW",
            "manuscript_id": "NEW.R1",
            "title": "New status paper",
            "journal": "Journal",
            "version_number": 2,
            "status": "Accept",
            "detailed_status": "Accept",
        },
    )
    job_id = repo.save_automation_job(
        alice,
        {
            "kind": "email",
            "name": "Digest",
            "cron_expression": "0 7 * * *",
            "payload": {"manuscript_scope": "all", "delivery_policy": "always"},
            "recipients": ["alice@example.test"],
        },
    )
    with repo.connection() as conn:
        run_id = conn.execute(
            "INSERT INTO automation_job_runs(owner_user_id,job_id,status) VALUES(?,?,'running')",
            (alice, job_id),
        ).lastrowid
    RecordingSMTP.messages = []
    monkeypatch.setattr("manuscript_desk.automation_runtime.smtplib.SMTP_SSL", RecordingSMTP)
    runtime = AutomationRuntime(repo, secrets, "https://desk.example.test")

    status, summary = runtime._run_email(alice, job_id, run_id)

    assert status == "success"
    assert summary["item_count"] == 2
    assert summary["new_status_count"] == 1
    message = RecordingSMTP.messages[-1]
    assert message["Subject"] == "Manuscript Desk · 2 篇稿件，1 篇有新状态"
    plain = message.get_body(preferencelist=("plain",)).get_content()
    rich = message.get_body(preferencelist=("html",)).get_content()
    assert "标记为已读" in plain and "链接有效期为一周" in plain
    assert "标记为已读" in rich and "新状态" in rich
    with repo.connection() as conn:
        token = conn.execute(
            "SELECT expires_at FROM automation_ack_tokens WHERE owner_user_id=?",
            (alice,),
        ).fetchone()
        delivery_items = conn.execute(
            "SELECT original_id FROM automation_email_delivery_items WHERE owner_user_id=?",
            (alice,),
        ).fetchall()
    assert token is not None
    expires = datetime.fromisoformat(token["expires_at"])
    assert timedelta(days=6, hours=23) < expires - datetime.now(timezone.utc) <= timedelta(days=7)
    assert [row["original_id"] for row in delivery_items] == ["NEW"]


def test_working_digest_only_includes_visible_ongoing_manuscripts(monkeypatch, tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    smtp_ref = secrets.write(str(alice), "smtp", "smtp-password")
    repo.save_user_smtp(
        alice,
        {
            "host": "smtp.example.test",
            "port": 465,
            "security_mode": "ssl",
            "sender_address": "alice@example.test",
            "credential_ref": smtp_ref,
        },
    )
    config_id = repo.create_journal_config(
        alice, {"journal_name": "Journal", "journal_url": "https://example.test", "username": "alice"}
    )
    for original_id, status in (
        ("REVIEW", "Under Review"),
        ("REVISION", "Revision"),
        ("ACCEPTED", "Accept"),
        ("HIDDEN", "Under Review"),
    ):
        repo.save_manuscript(
            alice,
            config_id,
            {
                "original_id": original_id,
                "manuscript_id": original_id,
                "title": original_id,
                "journal": "Journal",
                "status": status,
                "detailed_status": status,
            },
        )
    repo.set_hidden(alice, "HIDDEN", True)
    job_id = repo.save_automation_job(
        alice,
        {
            "kind": "email",
            "name": "Working Digest",
            "cron_expression": "0 7 * * *",
            "payload": {"manuscript_scope": "working", "delivery_policy": "always"},
            "recipients": ["alice@example.test"],
        },
    )
    with repo.connection() as conn:
        run_id = conn.execute(
            "INSERT INTO automation_job_runs(owner_user_id,job_id,status) VALUES(?,?,'running')",
            (alice, job_id),
        ).lastrowid
    RecordingSMTP.messages = []
    monkeypatch.setattr("manuscript_desk.automation_runtime.smtplib.SMTP_SSL", RecordingSMTP)
    runtime = AutomationRuntime(repo, secrets, "https://desk.example.test")

    status, summary = runtime._run_email(alice, job_id, run_id)

    assert status == "success" and summary["item_count"] == 2
    plain = RecordingSMTP.messages[-1].get_body(preferencelist=("plain",)).get_content()
    assert "REVIEW" in plain and "REVISION" in plain
    assert "ACCEPTED" not in plain and "HIDDEN" not in plain


def test_digest_without_unread_status_has_no_mark_read_link(monkeypatch, tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    smtp_ref = secrets.write(str(alice), "smtp", "smtp-password")
    repo.save_user_smtp(
        alice,
        {
            "host": "smtp.example.test",
            "port": 465,
            "security_mode": "ssl",
            "sender_address": "alice@example.test",
            "credential_ref": smtp_ref,
        },
    )
    config_id = repo.create_journal_config(
        alice,
        {
            "journal_name": "Journal",
            "journal_url": "https://example.test",
            "username": "alice",
            "provider": "scholarone",
        },
    )
    repo.save_manuscript(
        alice,
        config_id,
        {
            "original_id": "READ",
            "manuscript_id": "READ",
            "title": "Read paper",
            "journal": "Journal",
            "status": "Under Review",
            "detailed_status": "Under Review",
        },
    )
    repo.acknowledge(alice, "READ")
    job_id = repo.save_automation_job(
        alice,
        {
            "kind": "email",
            "name": "Digest",
            "cron_expression": "0 7 * * *",
            "payload": {"manuscript_scope": "all", "delivery_policy": "always"},
            "recipients": ["alice@example.test"],
        },
    )
    with repo.connection() as conn:
        run_id = conn.execute(
            "INSERT INTO automation_job_runs(owner_user_id,job_id,status) VALUES(?,?,'running')",
            (alice, job_id),
        ).lastrowid
    RecordingSMTP.messages = []
    monkeypatch.setattr("manuscript_desk.automation_runtime.smtplib.SMTP_SSL", RecordingSMTP)
    runtime = AutomationRuntime(repo, secrets, "https://desk.example.test")

    status, summary = runtime._run_email(alice, job_id, run_id)

    assert status == "success" and summary["new_status_count"] == 0
    message = RecordingSMTP.messages[-1]
    assert message["Subject"] == "Manuscript Desk · 1 篇稿件，暂无新状态"
    assert "标记为已读" not in message.get_body(preferencelist=("plain",)).get_content()
    assert "标记为已读" not in message.get_body(preferencelist=("html",)).get_content()
    with repo.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM automation_ack_tokens").fetchone()[0] == 0


def test_ack_token_cannot_cross_tenant(tmp_path):
    repo, _, alice, bob = setup(tmp_path)
    ac = repo.create_journal_config(alice, {"journal_name": "A", "journal_url": "https://a.test", "username": "a"})
    bc = repo.create_journal_config(bob, {"journal_name": "B", "journal_url": "https://b.test", "username": "b"})
    for owner, cfg, title in ((alice, ac, "Alice"), (bob, bc, "Bob")):
        repo.save_manuscript(
            owner,
            cfg,
            {
                "original_id": "COLLIDE",
                "manuscript_id": "COLLIDE",
                "title": title,
                "status": "Revision",
                "detailed_status": "Revision",
            },
        )
    job = repo.save_automation_job(
        alice, {"kind": "email", "name": "mail", "cron_expression": "0 7 * * *", "recipients": ["alice@example.test"]}
    )
    raw = "ack-token-for-test-that-is-long-enough"
    delivery = repo.create_email_delivery(
        alice,
        job,
        repo.email_items(alice),
        "<a@example.test>",
        hashlib.sha256(raw.encode()).hexdigest(),
        (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    )
    repo.mark_email_delivery(alice, delivery, "sent")
    assert repo.consume_ack_token(bob, raw) is None
    assert repo.consume_ack_token(alice, raw) == {"acknowledged": 1, "skipped_newer": 0}
    assert repo.consume_ack_token(alice, raw) is None


def test_persistence_conflict_isolated_and_projected_safely(tmp_path, caplog):
    repo, secrets, alice, _ = setup(tmp_path)
    bad = config(repo, secrets, alice, "Bad Journal")
    good = config(repo, secrets, alice, "Good Journal")
    existing = {
        "original_id": "OLD",
        "manuscript_id": "OLD",
        "title": "Preserved",
        "recorded_at": "2026-01-01 00:00:00",
    }
    repo.save_manuscript(alice, bad, existing)
    trackers = []

    class Provider:
        def __init__(self):
            self.closed = False
            trackers.append(self)

        def fetch(self, cfg, credentials):
            if cfg["id"] == bad:
                return [
                    {"original_id": "ROLLBACK", "manuscript_id": "ROLLBACK", "title": "Not committed"},
                    dict(existing, title="Not overwritten"),
                ]
            row = {"original_id": "GOOD", "manuscript_id": "GOOD", "title": "Committed"}
            return [row, dict(row, title="Duplicate")]

        def close(self):
            self.closed = True

    now = datetime.now(timezone.utc).replace(microsecond=0)
    request = repo.enqueue_run(alice, "update", now.isoformat(), requested_by_user_id=alice)["request"]
    claimed = repo.claim_next_run(alice, "worker", now=now)
    run_id = repo.start_claimed_run(alice, claimed["id"], "worker")
    service = TrackingService(repo, secrets, max_workers=1, provider_factory=lambda *_: Provider())
    result = service.track_journals(TenantRunContext(alice, alice))
    assert result["result"] == "partial"
    assert (result["attempted_journals"], result["successful_journals"], result["failed_journals"]) == (2, 1, 1)
    assert result["total_manuscripts"] == 1
    failure = next(r for r in result["journal_results"] if r["journal_config_id"] == bad)
    assert failure["error_code"] == "persistence_conflict"
    assert not failure["success"] and failure["manuscripts"] == [] and failure["manuscripts_found"] == 0
    assert failure["error_message"] == failure["diagnostic_code"] == ""
    assert len(trackers) == 2 and all(t.closed for t in trackers)
    with repo.connection() as conn:
        rows = conn.execute("SELECT manuscript_id,title FROM manuscript_records ORDER BY id").fetchall()
        logs = conn.execute("SELECT success,manuscripts_found,error_message FROM query_logs ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("OLD", "Preserved"), ("GOOD", "Committed")]
    assert len(logs) == 2
    assert [dict(r) for r in logs if not r["success"]] == [
        {"success": 0, "manuscripts_found": 0, "error_message": "persistence_conflict"}
    ]
    repo.finish_run(alice, run_id, "partial", result)
    summary = repo.get_run_request(alice, request["id"])["summary"]
    assert summary["failures"] == [{"code": "persistence_conflict", "journal_name": "Bad Journal", "retry_count": 0}]
    assert summary["total_manuscripts"] == 1
    assert "persistence_conflict" in caplog.text
    assert "UNIQUE constraint" not in caplog.text and "ROLLBACK" not in caplog.text
    assert "test-password" not in caplog.text and "Not overwritten" not in caplog.text


@pytest.mark.parametrize("secondary", [None, sqlite3.IntegrityError, LookupError])
def test_all_persistence_conflicts_stay_failed_even_if_failure_log_unavailable(
    tmp_path, monkeypatch, caplog, secondary
):
    repo, secrets, alice, _ = setup(tmp_path)
    config(repo, secrets, alice, "Journal")
    calls = []
    real_persist = repo.persist_journal_result

    def persist(owner, config_id, result):
        calls.append(result)
        if result["success"]:
            raise sqlite3.IntegrityError("PRIVATE-DATABASE-DETAIL")
        if secondary:
            raise secondary("PRIVATE-SECONDARY-DETAIL")
        return real_persist(owner, config_id, result)

    monkeypatch.setattr(repo, "persist_journal_result", persist)
    result = TrackingService(repo, secrets, provider_factory=lambda *_: FakeProvider()).track_journals(
        TenantRunContext(alice, alice)
    )
    assert result["result"] == "failed" and result["successful_journals"] == 0
    assert result["total_manuscripts"] == 0 and result["failed_journals"] == 1
    assert len(calls) == 2 and calls[1]["outcome"] == "failed"
    assert "category=other_integrity" in caplog.text
    assert "PRIVATE" not in caplog.text


@pytest.mark.parametrize("fail_success_write", [True, False])
def test_operational_error_is_not_hidden_as_a_conflict(tmp_path, monkeypatch, fail_success_write):
    repo, secrets, alice, _ = setup(tmp_path)
    config(repo, secrets, alice, "Journal")

    def persist(owner, config_id, result):
        if result["success"] and not fail_success_write:
            raise sqlite3.IntegrityError("synthetic")
        raise sqlite3.OperationalError("synthetic database failure")

    monkeypatch.setattr(repo, "persist_journal_result", persist)
    with pytest.raises(sqlite3.OperationalError):
        TrackingService(repo, secrets, provider_factory=lambda *_: FakeProvider()).track_journals(
            TenantRunContext(alice, alice)
        )


@pytest.mark.parametrize(
    "name,expected",
    [
        ("SQLITE_CONSTRAINT_UNIQUE", "unique"),
        ("SQLITE_CONSTRAINT_FOREIGNKEY", "foreign_key"),
        ("SQLITE_CONSTRAINT_NOTNULL", "not_null"),
        ("SQLITE_CONSTRAINT_CHECK", "check"),
        ("PRIVATE-SQL-TEXT", "other_integrity"),
    ],
)
def test_integrity_diagnostic_uses_only_fixed_categories(name, expected):
    from manuscript_desk.tracking_service import _integrity_category

    error = sqlite3.IntegrityError("PRIVATE")
    error.sqlite_errorname = name
    assert _integrity_category(error) == expected


@pytest.mark.parametrize("include_good", [False, True])
def test_empty_provider_result_is_failure_not_success(tmp_path, include_good):
    repo, secrets, alice, _ = setup(tmp_path)
    empty = config(repo, secrets, alice, "Empty Journal")
    repo.save_manuscript(alice, empty, {"original_id": "OLD", "manuscript_id": "OLD", "title": "Preserved"})
    if include_good:
        config(repo, secrets, alice, "Good Journal")
    closed = []

    class Provider(FakeProvider):
        def fetch(self, cfg, credentials):
            return [] if cfg["id"] == empty else super().fetch(cfg, credentials)

        def close(self):
            closed.append(True)

    result = TrackingService(repo, secrets, provider_factory=lambda *_: Provider()).track_journals(
        TenantRunContext(alice, alice)
    )
    assert result["result"] == ("partial" if include_good else "failed")
    assert result["failed_journals"] == 1
    assert result["successful_journals"] == int(include_good)
    assert result["total_manuscripts"] == int(include_good)
    assert result["error"] == "empty_result_anomaly"
    assert len(closed) == 1 + int(include_good)
    assert any(row["original_id"] == "OLD" for row in repo.latest_manuscripts(alice))
    with repo.connection() as conn:
        log = conn.execute(
            "SELECT success,error_message FROM query_logs WHERE journal_config_id=?", (empty,)
        ).fetchone()
    assert dict(log) == {"success": 0, "error_message": "empty_result_anomaly"}


def test_verified_empty_succeeds_only_without_existing_records(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    fresh = config(repo, secrets, alice, "Fresh Empty Journal", provider="editorial_manager")
    prior = config(repo, secrets, alice, "Previously Populated Journal", provider="editorial_manager")
    repo.save_manuscript(alice, prior, {"original_id": "OLD", "manuscript_id": "OLD", "title": "Preserved"})

    class VerifiedEmptyProvider(FakeProvider):
        def fetch(self, cfg, credentials):
            self.verified_empty = True
            return []

    service = TrackingService(repo, secrets, provider_factory=lambda *_: VerifiedEmptyProvider())
    fresh_only = service.track_journals(
        TenantRunContext(alice, alice), [repo.journal_configs_by_ids(alice, [fresh])[0]]
    )
    assert fresh_only["success"] is True
    assert fresh_only["result"] == "no_changes"
    assert fresh_only["successful_journals"] == 1
    assert fresh_only["failed_journals"] == 0
    with repo.connection() as conn:
        fresh_log = conn.execute(
            "SELECT success,manuscripts_found,error_message FROM query_logs WHERE journal_config_id=?", (fresh,)
        ).fetchone()
    assert dict(fresh_log) == {"success": 1, "manuscripts_found": 0, "error_message": ""}

    prior_only = service.track_journals(
        TenantRunContext(alice, alice), [repo.journal_configs_by_ids(alice, [prior])[0]]
    )
    assert prior_only["success"] is False
    assert prior_only["result"] == "failed"
    assert prior_only["error"] == "empty_result_anomaly"
    assert any(row["original_id"] == "OLD" for row in repo.latest_manuscripts(alice))


def test_unverified_empty_still_fails_even_without_existing_records(tmp_path):
    repo, secrets, alice, _ = setup(tmp_path)
    fresh = config(repo, secrets, alice, "Fresh Unverified Journal")

    class UnverifiedEmptyProvider(FakeProvider):
        def fetch(self, cfg, credentials):
            return []

    summary = TrackingService(repo, secrets, provider_factory=lambda *_: UnverifiedEmptyProvider()).track_journals(
        TenantRunContext(alice, alice), [repo.journal_configs_by_ids(alice, [fresh])[0]]
    )
    assert summary["success"] is False
    assert summary["error"] == "empty_result_anomaly"


def test_config_deleted_during_tracking_does_not_discard_other_results(tmp_path, caplog):
    repo, secrets, alice, _ = setup(tmp_path)
    deleted = config(repo, secrets, alice, "Deleted Journal")
    config(repo, secrets, alice, "Good Journal")
    closed = []

    class Provider(FakeProvider):
        def fetch(self, cfg, credentials):
            if cfg["id"] == deleted:
                with repo.connection() as conn:
                    conn.execute("DELETE FROM journal_configs WHERE id=? AND owner_user_id=?", (deleted, alice))
            return super().fetch(cfg, credentials)

        def close(self):
            closed.append(True)

    result = TrackingService(repo, secrets, max_workers=1, provider_factory=lambda *_: Provider()).track_journals(
        TenantRunContext(alice, alice)
    )
    assert result["result"] == "partial"
    assert result["successful_journals"] == result["failed_journals"] == 1
    assert result["total_manuscripts"] == 1
    assert result["error"] == "persistence_conflict"
    assert [row["title"] for row in repo.latest_manuscripts(alice)] == ["Good Journal"]
    assert len(closed) == 2
    assert "category=config_unavailable" in caplog.text
    assert "test-password" not in caplog.text
    with repo.connection() as conn:
        assert conn.execute("SELECT count(*) FROM query_logs").fetchone()[0] == 1


def test_retry_scope_runtime_and_timeout_history(tmp_path):
    repo, secrets, owner, _ = setup(tmp_path)
    config(repo, secrets, owner, "Already updated")
    failed = config(repo, secrets, owner, "Timeout Journal")
    attempts = []

    class Failing(FakeProvider):
        def fetch(self, cfg, credentials):
            attempts.append(cfg["id"])
            raise BrowserTimeoutError(TrackingDiagnosticCode.PROVIDER_LOGIN_RESPONSE_TIMEOUT)

    runtime = AutomationRuntime(repo, secrets, "https://example.test")
    runtime.tracking = TrackingService(repo, secrets, provider_factory=lambda *_: Failing())
    req = enqueue_update(repo, owner, [failed], "failed")
    summary = run_batch(runtime, owner, req)
    assert attempts == [failed, failed] and summary["failed_journals"] == 1
    assert summary["automatic_retries"] == 1 and summary["recovered_journals"] == 0
    assert summary["update_scope"] == "failed" and summary["failures"][0]["retry_count"] == 1
    assert summary["failures"][0]["diagnostic_code"] == "provider_login_response_timeout"
    with repo.connection() as conn:
        conn.execute("UPDATE journal_configs SET enabled=0 WHERE id=?", (failed,))
    another = AutomationRuntime(repo, secrets, "https://example.test")
    another.tracking = runtime.tracking
    assert (
        run_batch(another, owner, enqueue_update(repo, owner, [failed], "failed"))["attempted_journals"] == 0
        and len(attempts) == 2
    )


def test_scheduler_reports_actual_runtime_lifecycle(tmp_path):
    repo, secrets, _, _ = setup(tmp_path)
    runtime = AutomationRuntime(repo, secrets, "https://example.test")
    assert not runtime.is_running
    try:
        runtime.start()
        assert runtime.is_running
    finally:
        runtime.stop()
    assert not runtime.is_running


def test_live_append_overlap_and_global_browser_limit(tmp_path):
    repo, store, alice, bob = setup(tmp_path)
    a = config(repo, store, alice, "A")
    b, c, d = [config(repo, store, alice, n, "editorial_manager") for n in "BCD"]
    other = config(repo, store, bob, "A", "editorial_manager")
    gates = {i: threading.Event() for i in [a, b, c, d, other]}
    calls = []

    class Slow(FakeProvider):
        def fetch(self, cfg, credentials):
            i = cfg["id"]
            calls.append(i)
            assert gates[i].wait(12)
            if i == c:
                raise ProviderLoginError("unsafe exception text")
            return [{"original_id": str(i), "manuscript_id": str(i), "title": "private manuscript"}]

    runtime = AutomationRuntime(repo, store, "https://example.test")
    runtime.tracking = TrackingService(repo, store, max_workers=2, provider_factory=lambda *_: Slow())
    first = enqueue_update(repo, alice, [a], "journal")["request"]["id"]
    try:
        runtime.start()
        wait_until(lambda: calls == [a])
        second = enqueue_update(repo, alice, [b], "journal")
        assert second["request"]["id"] == first and second["added"] == 1
        wait_until(lambda: calls == [a, b])
        overlap = enqueue_update(repo, alice, [b, c, c])
        assert (overlap["added"], overlap["reused"]) == (1, 1)
        assert enqueue_update(repo, alice)["added"] == 1
        assert enqueue_update(repo, alice, [a])["added"] == 0
        enqueue_update(repo, bob, [other])
        assert [r["state"] for r in repo.active_update_request(alice)["queue"]] == [
            "running",
            "running",
            "queued",
            "queued",
        ]
        gates[b].set()
        wait_until(lambda: len(calls) == 3)
        assert enqueue_update(repo, alice, [b])["reused"] == 1
        assert len(repo.latest_manuscripts(alice)) == 1
        gates[calls[-1]].set()
        wait_until(lambda: len(calls) == 4)
        assert other in calls
        for gate in gates.values():
            gate.set()
        wait_until(lambda: not repo.active_update_request(alice) and not repo.active_update_request(bob))
        assert sorted(calls) == sorted(gates)
        result = repo.get_run_request(alice, first)
        assert result["result"] == "partial" and result["summary"]["successful_journals"] == 3
        assert result["summary"]["update_scope"] == "mixed"
        assert repo.list_automation_runs(alice)[0]["retry_targets"] == [{"config_id": c, "name": "C"}]
        assert repo.get_run_request(bob, first) is None
        assert "private manuscript" not in str(result) and "unsafe exception" not in str(result)
        assert "claim_token" not in result
    finally:
        for gate in gates.values():
            gate.set()
        runtime.stop()
    assert enqueue_update(repo, alice, [a])["created"]


def test_provider_limits_and_racing_submissions(tmp_path, monkeypatch):
    monkeypatch.setitem(PROVIDERS, "scholarone", replace(PROVIDERS["scholarone"], parallel=1, gap=0))
    monkeypatch.setitem(PROVIDERS, "editorial_manager", replace(PROVIDERS["editorial_manager"], parallel=2))
    repo, store, owner, _ = setup(tmp_path)
    ids = [config(repo, store, owner, str(i), "scholarone" if i < 8 else "editorial_manager") for i in range(12)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        enqueues = list(pool.map(lambda i: enqueue_update(repo, owner, [ids[i], ids[(i + 1) % 12]]), range(12)))
    assert sum(r["added"] for r in enqueues) == 12 and sum(r["created"] for r in enqueues) == 1
    gate = threading.Event()
    calls = []

    class Slow(FakeProvider):
        def fetch(self, cfg, credentials):
            calls.append(cfg["id"])
            gate.wait(10)
            return [{"original_id": str(cfg["id"]), "manuscript_id": str(cfg["id"])}]

    runtime = AutomationRuntime(repo, store, "https://example.test")
    runtime.tracking = TrackingService(repo, store, max_workers=10, provider_factory=lambda *_: Slow())
    try:
        runtime.start()
        wait_until(lambda: len(calls) == 3)
        assert len(set(calls) & set(ids[:8])) == 1
        assert len(set(calls) & set(ids[8:])) == 2
        queue = repo.active_update_request(owner)["queue"]
        assert [j["state"] for j in queue].count("queued") == 9
        assert enqueue_update(repo, owner)["reused"] == 12
        gate.set()
        wait_until(lambda: not repo.active_update_request(owner))
        assert sorted(calls) == ids
        assert repo.list_automation_runs(owner)[0]["summary"]["successful_journals"] == 12
    finally:
        gate.set()
        runtime.stop()


def test_checkpoint_takeover_fences_late_result_and_resumes_remaining(tmp_path):
    repo, store, owner, _ = setup(tmp_path)
    a, b = [config(repo, store, owner, n) for n in "AB"]
    rid = enqueue_update(repo, owner)["request"]["id"]
    first = repo.claim_next_run(owner, "worker-a")
    token = first["claim_token"]
    run = repo.start_claimed_run(owner, rid, "worker-a", token)
    result = {
        "success": True,
        "manuscripts": [{"original_id": "a", "manuscript_id": "a", "recorded_at": "2025-01-01 01:00:00"}],
    }
    assert repo.dispatch_journal(owner, rid, token, run)[1]["id"] == a
    repo.checkpoint_journal(owner, rid, token, a, result)
    assert repo.dispatch_journal(owner, rid, token, run)[1]["id"] == b
    with repo.connection() as conn:
        conn.execute("UPDATE automation_run_requests SET lease_expires_at='2000-01-01' WHERE id=?", (rid,))
    claimed = repo.claim_next_run(owner, "worker-b")
    fresh = claimed["claim_token"]
    assert repo.start_claimed_run(owner, rid, "worker-b", fresh) == run
    assert repo.dispatch_journal(owner, rid, fresh, run)[1]["id"] == b
    with pytest.raises(LookupError):
        repo.checkpoint_journal(owner, rid, token, b, result)
    repo.checkpoint_journal(owner, rid, fresh, b, result)
    assert repo.dispatch_journal(owner, rid, fresh, run)[0] == "finished"
    assert len(repo.list_automation_runs(owner)) == 1
    assert repo.get_run_request(owner, rid)["summary"]["failures"][0]["code"] == "persistence_conflict"
    with repo.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM query_logs").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM manuscript_records").fetchone()[0] == 1


def test_enqueue_racing_with_seal_is_never_lost(tmp_path):
    repo, store, owner, _ = setup(tmp_path)
    a, b = [config(repo, store, owner, n) for n in "AB"]
    rid = enqueue_update(repo, owner, [a])["request"]["id"]
    token = repo.claim_next_run(owner, "worker")["claim_token"]
    run = repo.start_claimed_run(owner, rid, "worker", token)
    repo.dispatch_journal(owner, rid, token, run)
    repo.checkpoint_journal(owner, rid, token, a, {"success": False})
    with ThreadPoolExecutor(max_workers=2) as pool:
        seal = pool.submit(repo.dispatch_journal, owner, rid, token, run)
        add = pool.submit(enqueue_update, repo, owner, [b])
        action = seal.result()[0]
        assert add.result()["created"] == (action == "finished")
    assert repo.active_update_request(owner)["queue"][-1]["journal_config_id"] == b


def test_scheduled_update_extends_manual_and_email_waits_for_recovery(tmp_path, monkeypatch):
    monkeypatch.setitem(PROVIDERS, "scholarone", replace(PROVIDERS["scholarone"], gap=1))
    repo, store, owner, _ = setup(tmp_path)
    a, b = [config(repo, store, owner, n) for n in "AB"]
    update = repo.save_automation_job(owner, {"kind": "update", "name": "Update", "cron_expression": "0 6 * * *"})
    mail = repo.save_automation_job(
        owner, {"kind": "email", "name": "Mail", "cron_expression": "5 6 * * *", "recipients": ["test@example.test"]}
    )
    runtime = AutomationRuntime(repo, store, "https://example.test")
    rid = enqueue_update(repo, owner, [a], "journal")["request"]["id"]
    first = repo.claim_next_run(owner, "other-worker")
    repo.start_claimed_run(owner, rid, "other-worker", first["claim_token"])
    runtime._enqueue_scheduled(owner, update, "update")
    runtime._enqueue_scheduled(owner, mail, "email")
    assert [r["journal_config_id"] for r in repo.active_update_request(owner)["queue"]] == [a, b]
    assert not runtime._due_requests()
    with repo.connection() as conn:
        conn.execute("UPDATE automation_run_requests SET lease_expires_at='2000-01-01' WHERE id=?", (rid,))
    sent = []

    def send(*_):
        sent.append(repo.active_update_request(owner) is None)
        return "no_changes", {}

    runtime.tracking = TrackingService(repo, store, provider_factory=lambda *_: RecordingProvider())
    runtime._run_email = send
    try:
        runtime.start()
        wait_until(lambda: not repo.active_email_requests(owner))
        assert sent == [True]
    finally:
        runtime.stop()


@pytest.mark.parametrize(
    "code",
    [
        "provider_login_verification",
        "provider_access_denied",
        "provider_rate_limited",
        "provider_entry_denied",
        "provider_login_denied",
    ],
)
def test_failure_does_not_pause_other_journals_or_later_batches(tmp_path, monkeypatch, code):
    monkeypatch.setitem(PROVIDERS, "scholarone", replace(PROVIDERS["scholarone"], gap=0))
    repo, store, alice, bob = setup(tmp_path)
    a = config(repo, store, alice, "A")
    b = config(repo, store, alice, "B", username=" SAME@example.test ")
    other = config(repo, store, alice, "C", username="other@example.test")
    em = config(repo, store, alice, "D", "editorial_manager")
    foreign = config(repo, store, bob, "E")
    calls = []
    reads = []
    read = store.read

    def read_secret(ref):
        reads.append(ref)
        return read(ref)

    monkeypatch.setattr(store, "read", read_secret)

    class Restricted(FakeProvider):
        def fetch(self, cfg, credentials):
            i = cfg["id"]
            calls.append(i)
            if i == a and calls.count(a) == 1:
                raise ProviderLoginError(code)
            return [{"original_id": str(i), "manuscript_id": str(i)}]

    def runtime():
        service = AutomationRuntime(repo, store, "https://example.test")
        service.tracking.provider_factory = lambda *_: Restricted()
        return service

    with repo.connection() as conn:
        conn.execute("INSERT INTO rate_limit_events(action,subject_hash) VALUES('scholarone_login_pause','legacy')")
    summary = run_batch(runtime(), alice, enqueue_update(repo, alice))
    assert summary["result"] == "partial" and summary["successful_journals"] == 3
    assert not summary.get("paused_journals") and summary["failed_journals"] == 1
    assert summary["attempted_journals"] == 4 and summary["automatic_retries"] == 0
    assert summary["failures"][0]["diagnostic_code"] == code
    assert sorted(calls) == [a, b, other, em] and len(reads) == 4
    run = repo.list_automation_runs(alice)[0]
    assert [t["config_id"] for t in run["retry_targets"]] == [a]
    assert not any(t in str(run) for t in ("same@example.test", "test-password", "failed_config_ids"))
    with pytest.raises(LookupError):
        repo.retry_failed_update(bob, run["run_id"], [a])
    assert run_batch(runtime(), alice, repo.retry_failed_update(alice, run["run_id"], [a]))["successful_journals"] == 1
    assert calls[-1] == a and len(calls) == 5
    assert run_batch(runtime(), bob, enqueue_update(repo, bob))["result"] == "success" and calls[-1] == foreign
    with repo.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM query_logs WHERE owner_user_id=?", (alice,)).fetchone()[0] == 5
        assert (
            conn.execute("SELECT COUNT(*) FROM rate_limit_events WHERE action='scholarone_login_pause'").fetchone()[0]
            == 1
        )


def test_login_rejection_does_not_pause_next_journal(tmp_path, monkeypatch):
    monkeypatch.setitem(PROVIDERS, "scholarone", replace(PROVIDERS["scholarone"], gap=0, parallel=1))
    repo, store, owner, _ = setup(tmp_path)
    ids = [config(repo, store, owner, n) for n in "AB"]
    calls = []

    class Rejected(FakeProvider):
        def fetch(self, cfg, credentials):
            calls.append(cfg["id"])
            raise ProviderLoginError(TrackingDiagnosticCode.PROVIDER_LOGIN_REJECTED)

    service = AutomationRuntime(repo, store, "https://example.test")
    service.tracking.provider_factory = lambda *_: Rejected()
    summary = run_batch(service, owner, enqueue_update(repo, owner))
    assert calls == ids and summary["failed_journals"] == 2 and summary["automatic_retries"] == 0


@pytest.mark.parametrize("provider,delay", [("scholarone", (3, 5)), ("editorial_manager", (5, 10))])
def test_stop_interrupts_transient_backoff(tmp_path, monkeypatch, provider, delay):
    from manuscript_desk.browser_pool import PoolStopped

    repo, store, owner, _ = setup(tmp_path)
    config(repo, store, owner, "A", provider)
    service = TrackingService(repo, store)
    delays = []

    class Timeout(FakeProvider):
        def fetch(self, cfg, credentials):
            raise BrowserTimeoutError()

    service.provider_factory = lambda *_: Timeout()

    def stop_on_retry(low, high):
        delays.append((low, high))
        service.close()
        return low

    monkeypatch.setattr("manuscript_desk.tracking_service.random.uniform", stop_on_retry)
    with pytest.raises(PoolStopped):
        service.track_journals(TenantRunContext(owner, owner))
    assert delays == [delay]


def test_changes_only_digest_legacy_whitespace_real_change_and_ack(tmp_path, monkeypatch):
    from bs4 import BeautifulSoup

    from manuscript_desk.repository import manuscript_fingerprint

    repo, store, owner, other = setup(tmp_path)
    journal = config(repo, store, owner, "Journal")
    repo.save_user_smtp(
        owner,
        dict(
            host="smtp.example.test",
            port=465,
            security_mode="ssl",
            sender_address="demo@example.test",
            credential_ref=store.write(str(owner), "smtp", "synthetic"),
        ),
    )
    runtime = AutomationRuntime(repo, store, "https://desk.example.test")
    monkeypatch.setattr(RecordingSMTP, "messages", [])
    monkeypatch.setattr("manuscript_desk.automation_runtime.smtplib.SMTP_SSL", RecordingSMTP)

    def snapshot(key, n, detail="Awaiting Review", raw="Editor: Example\nAwaiting Review", version=1):
        repo.save_manuscript(
            owner,
            journal,
            dict(
                original_id=key,
                manuscript_id=key if version == 1 else key + ".R1",
                version_number=version,
                title="Demo " + key,
                status="Under Review",
                detailed_status=detail,
                status_text=raw,
                recorded_at=f"2026-01-0{n} 01:00:00",
            ),
        )

    for key in "ABCDE":
        snapshot(key, 1)
        if key != "E":
            repo.acknowledge(owner, key)
    job = repo.save_automation_job(
        owner,
        dict(
            name="Morning",
            kind="email",
            cron_expression="30 6 * * *",
            payload=dict(manuscript_scope="working", delivery_policy="changes_only"),
            recipients=["demo@example.test"],
        ),
    )

    def run():
        with repo.connection() as conn:
            run_id = conn.execute(
                "INSERT INTO automation_job_runs(owner_user_id,job_id,status) VALUES(?,?,'running')", (owner, job)
            ).lastrowid
        return runtime._run_email(owner, job, run_id)

    assert run()[0] == "no_changes"
    items = repo.email_items(owner, "working")
    with repo.connection() as conn:
        for item in items:
            assert (
                conn.execute(
                    "UPDATE automation_email_manuscript_state SET state_fingerprint=? WHERE owner_user_id=? AND job_id=? AND original_id=?",
                    (manuscript_fingerprint(item), owner, job, item["original_id"]),
                ).rowcount
                == 1
            )
    for key in "ABCDE":
        snapshot(key, 2, raw="Editor: Example\t  Awaiting Review")
    assert run()[0] == "no_changes" and not RecordingSMTP.messages
    with repo.connection() as conn:
        assert conn.execute("SELECT count(*) FROM automation_email_deliveries").fetchone()[0] == 0
    for key in "ABCD":
        snapshot(key, 3, "Awaiting Decision")
    repo.acknowledge(owner, "C")
    snapshot("E", 3, raw="Different editor\nAwaiting Review")
    snapshot("F", 3)
    with monkeypatch.context() as fail:

        def fail_smtp(*args):
            raise OSError("synthetic")

        fail.setattr(runtime, "_send_digest", fail_smtp)
        with pytest.raises(RuntimeError, match="email_delivery_failed"):
            run()
    result, summary = run()
    assert result == "success" and summary["new_status_count"] == summary["item_count"] == 4
    assert run()[0] == "no_changes" and len(RecordingSMTP.messages) == 1
    msg = RecordingSMTP.messages[0]
    body = BeautifulSoup(msg.get_body(preferencelist=("html",)).get_content(), "html.parser")
    link = body.find("a", string=lambda s: s and "标记为已读" in s)["href"]
    assert link.startswith("https://desk.example.test/starred/email-ack#token=")
    assert all(("Demo " + key in body.text) == (key in "ABDF") for key in "ABCDEF")
    raw = link.split("#token=")[1]
    snapshot("A", 4, "Awaiting Decision", raw="Presentation only")
    snapshot("B", 4, "Decision Pending")
    snapshot("D", 4, "Awaiting Decision", version=2)
    assert repo.consume_ack_token(other, raw) is None
    assert repo.consume_ack_token(owner, raw) == {"acknowledged": 2, "skipped_newer": 2}
    assert repo.consume_ack_token(owner, raw) is None
    assert repo.changed_status_ids(owner) == {"B", "D", "E"}
    assert run()[1]["item_count"] == 2
    assert run()[0] == "no_changes"


def test_legacy_ack_still_matches_layout_but_not_a_new_state(tmp_path):
    from manuscript_desk.repository import manuscript_fingerprint

    repo, store, owner, _ = setup(tmp_path)
    journal = config(repo, store, owner, "Demo")
    job = repo.save_automation_job(owner, dict(kind="email", name="Daily", cron_expression="30 6 * * *"))
    for key in "AB":
        repo.save_manuscript(
            owner,
            journal,
            dict(
                original_id=key,
                manuscript_id=key,
                status="Under Review",
                detailed_status="Pending",
                status_text="Editor\nPending",
                recorded_at="2026-01-01 00:00:00",
            ),
        )
    items = repo.email_items(owner)
    raw = "synthetic-legacy-link"
    delivery = repo.create_email_delivery(
        owner,
        job,
        items,
        "<synthetic@example.test>",
        hashlib.sha256(raw.encode()).hexdigest(),
        (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    )
    with repo.connection() as conn:
        for item in items:
            conn.execute(
                "UPDATE automation_email_delivery_items SET delivered_fingerprint=? WHERE delivery_id=? AND original_id=?",
                (manuscript_fingerprint(item), delivery, item["original_id"]),
            )
    repo.mark_email_delivery(owner, delivery, "sent")
    for key in "AB":
        repo.save_manuscript(
            owner,
            journal,
            dict(
                original_id=key,
                manuscript_id=key,
                status="Under Review",
                detailed_status="Pending" if key == "A" else "New state",
                status_text="Editor  Pending",
                recorded_at="2026-01-02 00:00:00",
            ),
        )
    assert repo.consume_ack_token(owner, raw) == {"acknowledged": 1, "skipped_newer": 1}
    assert repo.changed_status_ids(owner) == {"B"}
