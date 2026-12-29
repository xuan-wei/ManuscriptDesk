"""Only a reauthenticated owner can request one stored journal password."""

import json
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from manuscript_desk import web
from test_app_integration import PASSWORD, add_user, build, html_login, session_csrf

SAMPLE = "  demo<&>密碼  "


def login(app, email):
    client = TestClient(app)
    html_login(client, email)
    client.headers["X-CSRF-Token"] = session_csrf(client)
    return client


@pytest.fixture
def fixture(tmp_path):
    repo, store, _, app = build(tmp_path)
    owner = add_user(repo, "demo@example.test")
    ref = store.write(str(owner), "credentials", SAMPLE)
    journal = repo.create_journal_config(
        owner,
        dict(
            journal_name="Demo",
            journal_url="https://www.editorialmanager.com/demo",
            provider="editorial_manager",
            username="sample",
            credential_ref=ref,
        ),
    )
    return repo, store, app, owner, journal, ref, f"/api/auth/journal-configs/{journal}/reveal"


def test_journal_secret_requires_explicit_reauthentication(fixture, caplog, monkeypatch):
    repo, store, app, owner, journal, ref, url = fixture
    client = login(app, "demo@example.test")
    page = client.get("/config")
    assert page.headers["cache-control"] == "no-store"
    assert "unsafe-inline" not in page.headers["content-security-policy"]
    soup = BeautifulSoup(page.text, "html.parser")
    assert soup.select_one(f'button[data-reveal-id="{journal}"]')
    assert not soup.select('script[src^="http"],link[href^="http"]')
    assert not soup.select_one("#journalSecret").text
    for response in [page, client.get("/api/journal-configs")]:
        assert SAMPLE not in response.text and ref not in response.text
    read = Mock(wraps=store.read)
    monkeypatch.setattr(store, "read", read)
    body = {"current_password": PASSWORD}
    assert client.get(url).status_code == 405
    assert TestClient(app).post(url, json=body).status_code == 401
    assert client.post(url, json=body, headers={"X-CSRF-Token": "bad"}).status_code == 403
    assert client.post(url, json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    for invalid in ({}, {"current_password": ""}, dict(body, credential_ref=ref), dict(body, owner_user_id=owner)):
        assert client.post(url, json=invalid).status_code == 400
    rejected = client.post(url, json={"current_password": "wrong-demo-password"})
    assert rejected.status_code == 403 and rejected.headers["cache-control"] == "no-store"
    read.assert_not_called()
    response = client.post(url, json=body)
    assert response.status_code == 200 and response.json() == {"password": SAMPLE}
    assert response.headers["cache-control"] == "no-store"
    read.assert_called_once_with(ref)
    assert client.post(url, json={"current_password": "wrong-demo-password"}).status_code == 403
    assert read.call_count == 1
    with repo.connection() as conn:
        events = conn.execute(
            "SELECT actor_user_id,outcome,metadata_json FROM audit_events WHERE action='journal_password_reveal' ORDER BY id"
        ).fetchall()
    assert [e[1] for e in events] == ["denied", "failure", "success", "failure"]
    assert all(e[0] == owner and json.loads(e[2]) == {"config_id": journal} for e in events)
    for value in [SAMPLE, ref, PASSWORD, "wrong-demo-password"]:
        assert value not in caplog.text + rejected.text


def test_journal_secret_isolation_and_missing_file(fixture, monkeypatch):
    repo, store, app, owner, journal, ref, url = fixture
    other = add_user(repo, "other@example.test")
    add_user(repo, "admin@example.test", admin=True)
    body = {"current_password": PASSWORD}
    read = Mock(wraps=store.read)
    monkeypatch.setattr(store, "read", read)
    assert login(app, "other@example.test").post(url, json=body).status_code == 404
    assert login(app, "admin@example.test").post(url, json=body).status_code == 403
    client = login(app, "demo@example.test")
    foreign = store.write(str(other), "credentials", "foreign-synthetic")
    smtp = store.write(str(owner), "smtp", "smtp-synthetic")
    for bad_ref in (foreign, smtp, None):
        with repo.connection() as conn:
            conn.execute("UPDATE journal_configs SET credential_ref=? WHERE id=?", (bad_ref, journal))
        response = client.post(url, json=body)
        assert response.status_code == 503 and "synthetic" not in response.text
    read.assert_not_called()
    assert "data-reveal-id" not in client.get("/config").text
    with repo.connection() as conn:
        conn.execute("UPDATE journal_configs SET credential_ref=? WHERE id=?", (ref, journal))
    store.delete(ref)
    missing = client.post(url, json=body)
    assert missing.status_code == 503 and ref not in missing.text
    (store.root / ref).symlink_to(store.root / foreign)
    assert client.post(url, json=body).status_code == 503


def test_reveal_rate_limit_is_per_account_not_session(fixture):
    repo, _, app, owner, _, _, url = fixture
    client = login(app, "demo@example.test")
    for _ in range(5):
        assert client.post(url, json={"current_password": "incorrect"}).status_code == 403
    limited = login(app, "demo@example.test").post(url, json={"current_password": PASSWORD})
    assert limited.status_code == 429 and SAMPLE not in limited.text
    with repo.connection() as conn:
        assert (
            conn.execute(
                "SELECT outcome FROM audit_events WHERE actor_user_id=? ORDER BY id DESC LIMIT 1", (owner,)
            ).fetchone()[0]
            == "rate_limited"
        )


def test_reveal_rechecks_session_after_verifying_password(fixture, monkeypatch):
    repo, store, app, owner, _, _, url = fixture
    client = login(app, "demo@example.test")
    verify = web.verify_password

    def revoke(*args):
        result = verify(*args)
        repo.revoke_sessions(owner)
        return result

    monkeypatch.setattr(web, "verify_password", revoke)
    monkeypatch.setattr(store, "read", lambda _: pytest.fail("revoked session read a secret"))
    assert client.post(url, json={"current_password": PASSWORD}).status_code == 401
