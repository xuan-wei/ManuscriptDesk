"""Integration tests for the full HTML/Jinja multi-tenant application.

These exercise the wired application produced by ``create_app`` with the overlay
templates/static mounted: HTML route availability, admin-vs-tenant navigation,
tenant manuscript/config isolation through the session-authenticated APIs, form
CSRF enforcement, and owner-scoped configuration.
"""

import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from manuscript_desk.repository import Repository
from manuscript_desk.schema import create_database
from manuscript_desk.secrets_store import SecretStore
from manuscript_desk.security import hash_password
from manuscript_desk.web import create_app
from manuscript_desk.webui import _time_ago, _update_status_view, normalize_shortcut_base_url

KEY = b"k" * 32
RATE_KEY = b"r" * 32
CAPTCHA_KEY = b"c" * 32
PASSWORD = "correct horse battery staple1"


class RecordingMailer:
    def __init__(self):
        self.codes = []
        self.invitations = []

    def configured(self):
        return True

    def send_code(self, email, display_name, code, purpose):
        self.codes.append((email, code, purpose))

    def send_invitation(self, email, display_name, token):
        self.invitations.append((email, token))

    def _send(self, recipient, subject, body):
        self.codes.append((recipient, subject, "raw"))


def build(tmp_path, *, shortcut_wait_seconds=110.0, shortcut_poll_seconds=0.5):
    db = tmp_path / "app.db"
    create_database(db)
    repo = Repository(db)
    store = SecretStore(tmp_path / "secrets")
    mailer = RecordingMailer()
    app = create_app(
        db,
        KEY,
        RATE_KEY,
        CAPTCHA_KEY,
        mailer,
        cookie_secure=False,
        secret_store=store,
        secret_cleanup=store.delete,
        public_base_url="http://testserver",
        shortcut_wait_seconds=shortcut_wait_seconds,
        shortcut_poll_seconds=shortcut_poll_seconds,
        shortcut_continuation_ttl_seconds=3600,
    )
    # A fresh TestClient per login keeps cookie jars isolated between tenants.
    return repo, store, mailer, app


def add_user(repo, email, *, admin=False):
    return repo.create_user(email, email.split("@")[0], hash_password(PASSWORD), is_admin=admin, verified=True)


def html_login(client, identifier):
    """Log in through the HTML form and return the session CSRF token."""
    page = client.get("/login")
    assert page.status_code == 200
    token = re.search(r'name="csrf-token" content="([^"]*)"', page.text)
    # login page is anonymous: csrf comes from the anon cookie echoed into the form
    form_token = re.search(r'name="csrf_token" value="([^"]*)"', page.text).group(1)
    resp = client.post(
        "/login",
        data={"identifier": identifier, "password": PASSWORD, "csrf_token": form_token},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303), resp.text
    # Fetch an authenticated page to read the session CSRF token from the meta tag.
    home = client.get("/", follow_redirects=False)
    return home


def session_csrf(client):
    """Read the session CSRF token from any authenticated page's meta tag."""
    for path in ("/", "/admin/users"):
        page = client.get(path, follow_redirects=False)
        if page.status_code == 200:
            match = re.search(r'name="csrf-token" content="([^"]*)"', page.text)
            if match and match.group(1):
                return match.group(1)
    raise AssertionError("no authenticated page available for CSRF token")


def test_shortcut_base_url_normalization_contract():
    assert normalize_shortcut_base_url(" https://desk.example.test/ ") == "https://desk.example.test"
    assert normalize_shortcut_base_url("http://203.0.113.20:8123/app/") == "http://203.0.113.20:8123/app"
    assert normalize_shortcut_base_url("https://[2001:db8::1]:9443/desk/") == "https://[2001:db8::1]:9443/desk"
    for invalid in (
        "ftp://desk.example.test",
        "https://user:password@desk.example.test",
        "https://desk.example.test/path?token=x",
        "https://desk.example.test/path#fragment",
        "https://desk.example.test:70000",
        "https:///missing-host",
        "https://desk.example.test/\x00bad",
    ):
        with pytest.raises(ValueError):
            normalize_shortcut_base_url(invalid)


def test_shortcut_management_requires_tenant_session_and_csrf(tmp_path):
    repo, _, _, app = build(tmp_path)
    add_user(repo, "alice@example.test")
    add_user(repo, "admin@example.test", admin=True)

    anonymous = TestClient(app)
    assert anonymous.get("/shortcuts", follow_redirects=False).headers["location"] == "/login"
    assert (
        anonymous.post(
            "/shortcuts/base-url", data={"base_url": "https://desk.example.test"}, follow_redirects=False
        ).headers["location"]
        == "/login"
    )

    tenant = TestClient(app)
    html_login(tenant, "alice@example.test")
    denied = tenant.post(
        "/shortcuts/base-url",
        data={"base_url": "https://desk.example.test", "csrf_token": "wrong"},
    )
    assert denied.status_code == 403
    assert repo.get_shortcut_settings(1) is None

    admin = TestClient(app)
    html_login(admin, "admin@example.test")
    assert admin.get("/shortcuts", follow_redirects=False).headers["location"] == "/admin/users"
    assert (
        admin.post(
            "/shortcuts/base-url",
            data={"base_url": "https://desk.example.test", "csrf_token": session_csrf(admin)},
            follow_redirects=False,
        ).headers["location"]
        == "/admin/users"
    )


def test_shortcut_layout_is_fixed_width_and_wraps_content():
    template = (Path(__file__).parents[1] / "src/manuscript_desk/templates/shortcut_starred.html").read_text()
    assert "table-layout:fixed" in template
    assert "max-width:100%" in template
    assert "overflow-x:hidden" in template
    assert '<colgroup><col class="c-num">' in template
    assert ".tt{font-weight:500;white-space:normal" in template
    assert ".st{display:inline-block;max-width:100%" in template
    assert ".dt{font-size:.72em;color:#8e8e93;white-space:normal" in template
    assert "text-overflow:ellipsis" not in template


def test_timeline_event_styles_follow_event_type():
    template = (Path(__file__).parents[1] / "src/manuscript_desk/templates/index.html").read_text()
    assert "e.type==='submitted'?'submitted':e.type==='decision'?'decision':'status'" in template

    status_rules_end = template.index("/* 更新状态条 */")
    styles = template[:status_rules_end]
    state_rule = styles.index(".ptl-n.st-reject-resubmit .dot")
    submitted_rule = styles.index(".ptl-n.ev-submitted .dot{background:#dc3545;box-shadow:0 0 0 2px #bd2130")
    decision_rule = styles.index(".ptl-n.ev-decision .dot{background:#28a745;box-shadow:0 0 0 2px #1e7e34")
    status_rule = styles.index(".ptl-n.ev-status .dot{background:#6c757d;box-shadow:0 0 0 2px #545b62")

    assert state_rule < submitted_rule < decision_rule < status_rule
    assert ".ptl-n.ev-status .card{opacity:.7}" in styles
    assert ".ptl-n .card{opacity:.7}" not in styles


def test_config_table_compact_layout_contract():
    css = (Path(__file__).parents[1] / "src/manuscript_desk/static/ui/account.css").read_text()
    assert ".account-table-wrap{overflow-x:auto" in css
    assert ".config-table{min-width:900px}" in css
    assert ".config-table th,.config-table td{padding:8px 10px;line-height:1.25}" in css
    assert ".config-table th[scope=row]{min-width:180px;text-transform:none;letter-spacing:normal}" in css
    assert (
        ".config-description-preview{display:block;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
        in css
    )
    assert ".config-table-actions{flex-wrap:nowrap;white-space:nowrap}" in css
    assert ".config-table-actions .account-button{min-height:36px;flex:0 0 auto" in css


def test_time_ago_supports_scholarone_and_editorial_manager_dates():
    assert _time_ago("27-Apr-2026")
    assert _time_ago("Aug 12, 2026")
    assert _time_ago("December 04, 2025")
    assert _time_ago("not a date") == ""


def test_auth_pages_available_without_login(tmp_path):
    _, _, _, app = build(tmp_path)
    client = TestClient(app)
    # Registration disabled by default -> /register redirects to /login.
    for path, expected in [
        ("/login", 200),
        ("/forgot-password", 200),
        ("/reset-password", 200),
        ("/invite/some-token", 200),
        ("/verify-email", 200),
    ]:
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == expected, f"{path} -> {resp.status_code}"
    # Protected pages redirect anonymous users to the login page.
    for path in ("/", "/profile", "/config", "/automation", "/admin/users"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code in (302, 303) and resp.headers["location"] == "/login", path


def test_password_recovery_links_to_code_entry(tmp_path):
    repo, _, mailer, app = build(tmp_path)
    add_user(repo, "xuan@example.test")
    client = TestClient(app)

    page = client.get("/forgot-password")
    csrf = re.search(r'name="csrf_token" value="([^"]*)"', page.text).group(1)
    submitted = client.post(
        "/forgot-password",
        data={"email": "xuan@example.test", "csrf_token": csrf},
    )

    assert submitted.status_code == 200
    assert "如果该邮箱对应有效账号" in submitted.text
    assert 'href="/reset-password?email=xuan%40example.test"' in submitted.text
    assert "输入验证码并设置新密码" in submitted.text
    assert mailer.codes and mailer.codes[-1][2] == "password_reset"

    reset = client.get("/reset-password?email=xuan%40example.test")
    assert reset.status_code == 200
    assert 'name="email" value="xuan@example.test"' in reset.text
    assert 'name="code"' in reset.text
    assert 'name="password"' in reset.text
    assert 'name="confirm_password"' in reset.text


def test_password_recovery_submitted_state_does_not_enumerate_accounts(tmp_path):
    _, _, mailer, app = build(tmp_path)
    client = TestClient(app)

    page = client.get("/forgot-password")
    csrf = re.search(r'name="csrf_token" value="([^"]*)"', page.text).group(1)
    submitted = client.post(
        "/forgot-password",
        data={"email": "missing@example.test", "csrf_token": csrf},
    )

    assert submitted.status_code == 200
    assert "如果该邮箱对应有效账号" in submitted.text
    assert 'href="/reset-password?email=missing%40example.test"' in submitted.text
    assert mailer.codes == []


def test_static_assets_are_mounted(tmp_path):
    _, _, _, app = build(tmp_path)
    client = TestClient(app)
    assert client.get("/static/ui/shell.css").status_code == 200
    assert client.get("/static/ui/account.js").status_code == 200
    assert client.get("/static/automation/automation.js").status_code == 200
    automation_page = client.get("/automation", follow_redirects=False)
    assert automation_page.status_code in (302, 303)


def test_tenant_sees_manuscript_nav_admin_sees_control_plane(tmp_path):
    repo, _, _, app = build(tmp_path)
    add_user(repo, "tenant@example.test")
    add_user(repo, "admin@example.test", admin=True)

    tenant = TestClient(app)
    html_login(tenant, "tenant@example.test")
    home = tenant.get("/", follow_redirects=False)
    assert home.status_code == 200
    assert "稿件" in home.text and "期刊配置" in home.text
    assert "/admin/users" not in home.text.split("app-navigation")[1].split("app-sidebar-footer")[0]

    admin = TestClient(app)
    html_login(admin, "admin@example.test")
    # Admin is steered to the control plane and cannot reach the tenant workspace.
    root = admin.get("/", follow_redirects=False)
    assert root.status_code in (302, 303) and root.headers["location"] == "/admin/users"
    users = admin.get("/admin/users", follow_redirects=False)
    assert users.status_code == 200 and "用户管理" in users.text
    # Tenant cannot reach the admin control plane.
    assert tenant.get("/admin/users", follow_redirects=False).headers["location"] == "/"


def test_tenant_manuscript_isolation_via_api(tmp_path):
    repo, store, _, app = build(tmp_path)
    alice = add_user(repo, "alice@example.test")
    bob = add_user(repo, "bob@example.test")
    a_cfg = repo.create_journal_config(
        alice, {"journal_name": "Shared", "journal_url": "https://mc.manuscriptcentral.com/x", "username": "a"}
    )
    b_cfg = repo.create_journal_config(
        bob, {"journal_name": "Shared", "journal_url": "https://mc.manuscriptcentral.com/x", "username": "b"}
    )
    repo.save_manuscript(
        alice,
        a_cfg,
        {
            "original_id": "COLLIDE",
            "manuscript_id": "COLLIDE",
            "title": "Alice paper",
            "status": "Accept",
            "detailed_status": "Accept",
        },
    )
    repo.save_manuscript(
        bob,
        b_cfg,
        {
            "original_id": "COLLIDE",
            "manuscript_id": "COLLIDE",
            "title": "Bob paper",
            "status": "Reject",
            "detailed_status": "Reject",
        },
    )

    alice_client = TestClient(app)
    html_login(alice_client, "alice@example.test")
    data = alice_client.get("/api/manuscripts").json()
    assert [m["title"] for m in data["manuscripts"]] == ["Alice paper"]

    bob_client = TestClient(app)
    html_login(bob_client, "bob@example.test")
    data = bob_client.get("/api/manuscripts").json()
    assert [m["title"] for m in data["manuscripts"]] == ["Bob paper"]
    # Bob's history for the colliding id must never surface Alice's record.
    hist = bob_client.get("/api/manuscripts/COLLIDE/history").json()
    assert all(row["title"] == "Bob paper" for row in hist["history"])


def test_json_mutation_requires_csrf(tmp_path):
    repo, _, _, app = build(tmp_path)
    alice = add_user(repo, "alice@example.test")
    cfg = repo.create_journal_config(
        alice, {"journal_name": "J", "journal_url": "https://mc.manuscriptcentral.com/x", "username": "a"}
    )
    repo.save_manuscript(
        alice,
        cfg,
        {"original_id": "M1", "manuscript_id": "M1", "title": "P", "status": "Accept", "detailed_status": "Accept"},
    )

    client = TestClient(app)
    html_login(client, "alice@example.test")
    # No CSRF header -> rejected.
    assert client.post("/api/manuscripts/M1/star").status_code == 403
    # With the session CSRF header -> accepted.
    csrf = session_csrf(client)
    resp = client.post("/api/manuscripts/M1/star", headers={"X-CSRF-Token": csrf})
    assert resp.status_code == 200 and resp.json()["starred"] is True


def test_html_form_csrf_enforced(tmp_path):
    repo, _, _, app = build(tmp_path)
    add_user(repo, "alice@example.test")
    client = TestClient(app)
    html_login(client, "alice@example.test")
    # Profile update with a bogus CSRF token is rejected (403) and does not persist.
    resp = client.post("/profile", data={"display_name": "Hacked", "timezone": "UTC", "csrf_token": "wrong"})
    assert resp.status_code == 403
    assert repo.get_user_by_email("alice@example.test")["display_name"] != "Hacked"
    # With the correct token the update succeeds.
    csrf = session_csrf(client)
    ok = client.post("/profile", data={"display_name": "Alice New", "timezone": "UTC", "csrf_token": csrf})
    assert ok.status_code == 200
    assert repo.get_user_by_email("alice@example.test")["display_name"] == "Alice New"


def automation_csrf(client):
    page = client.get("/automation")
    assert page.status_code == 200
    return re.search(r'name="automation-csrf" content="([^"]*)"', page.text).group(1)


def test_automation_smtp_source_is_sanitized_and_csrf_protected(tmp_path):
    repo, _, _, app = build(tmp_path)
    alice = add_user(repo, "alice@example.test")
    client = TestClient(app)
    html_login(client, "alice@example.test")
    csrf = automation_csrf(client)

    page = client.get("/automation")
    assert page.text.count('<option value="') >= 24
    assert 'value="Asia/Shanghai"' in page.text
    assert 'name="smtp_source" value="system"' in page.text
    assert 'name="smtp_source" value="personal"' in page.text

    initial = client.get("/api/automation/smtp").json()
    assert initial["source"] == "personal"
    assert initial["system"]["health"] == "unconfigured"
    assert set(initial["system"]) == {"configured", "health", "selectable", "tested_at", "message"}
    assert not ({"host", "username", "sender_address", "credential_ref", "config_generation"} & set(initial["system"]))

    no_csrf = client.put("/api/automation/smtp/source", json={"source": "personal"})
    assert no_csrf.status_code == 403
    unavailable = client.put(
        "/api/automation/smtp/source",
        json={"source": "system"},
        headers={"X-Automation-CSRF": csrf},
    )
    assert unavailable.status_code == 409

    config = repo.save_system_smtp(
        alice,
        {
            "host": "smtp.system.test",
            "port": 465,
            "security_mode": "ssl",
            "username": "private-user",
            "sender_address": "private@example.test",
            "credential_ref": "users/0/smtp/private-ref",
        },
    )
    repo.record_system_smtp_test(config["config_generation"], "success")
    switched = client.put(
        "/api/automation/smtp/source",
        json={"source": "system"},
        headers={"X-Automation-CSRF": csrf},
    )
    assert switched.status_code == 200
    projected = client.get("/api/automation/smtp")
    assert projected.json()["source"] == "system"
    assert "smtp.system.test" not in projected.text
    assert "private-user" not in projected.text
    assert "private@example.test" not in projected.text
    assert "private-ref" not in projected.text


def test_profile_uses_compact_timezones_and_preserves_uncommon_values(tmp_path):
    repo, _, _, app = build(tmp_path)
    add_user(repo, "alice@example.test")
    client = TestClient(app)
    html_login(client, "alice@example.test")
    csrf = session_csrf(client)

    page = client.get("/profile")
    assert page.status_code == 200
    assert 'type="search"' not in page.text
    assert "<optgroup" not in page.text
    assert page.text.count("<option value=") == 24
    assert 'value="Asia/Shanghai"' in page.text
    assert 'value="Pacific/Chatham"' not in page.text

    valid = client.post(
        "/profile", data={"display_name": "Alice Chatham", "timezone": "Pacific/Chatham", "csrf_token": csrf}
    )
    assert valid.status_code == 200
    assert repo.get_user_by_email("alice@example.test")["timezone"] == "Pacific/Chatham"
    preserved = client.get("/profile")
    assert 'value="Pacific/Chatham" selected' in preserved.text
    assert "Pacific/Chatham（当前已保存）" in preserved.text

    invalid = client.post(
        "/profile", data={"display_name": "Must Not Persist", "timezone": "Not/A_Zone", "csrf_token": csrf}
    )
    assert invalid.status_code == 400
    user = repo.get_user_by_email("alice@example.test")
    assert user["display_name"] == "Alice Chatham"
    assert user["timezone"] == "Pacific/Chatham"
    assert "请选择有效的 IANA 时区" in invalid.text


def test_status_filter_has_native_hierarchy_without_changing_values(tmp_path):
    repo, _, _, app = build(tmp_path)
    add_user(repo, "alice@example.test")
    client = TestClient(app)
    html_login(client, "alice@example.test")
    page = client.get("/")
    select = page.text.split('id="statusFilter"', 1)[1].split("</select>", 1)[0]
    assert '<optgroup label="Revision">' in select
    assert '<optgroup label="Reject">' in select
    assert '<optgroup label="Under Review">' in select
    assert re.findall(r'<option value="([^"]*)"', select) == [
        "",
        "accept",
        "revision",
        "minor",
        "major",
        "reject_and_resubmit",
        "reject",
        "reject-only",
        "desk",
        "transferred",
        "draft",
        "under_review",
        "awaiting",
        "review",
        "other",
    ]


def test_config_ownership_create_and_cross_tenant_isolation(tmp_path):
    repo, store, _, app = build(tmp_path)
    alice = add_user(repo, "alice@example.test")
    add_user(repo, "bob@example.test")

    alice_client = TestClient(app)
    html_login(alice_client, "alice@example.test")
    csrf = session_csrf(alice_client)
    payload = {
        "journal_name": "Alice MixedCase Journal",
        "journal_url": "https://mc.manuscriptcentral.com/aj",
        "username": "alice",
        "provider": "scholarone",
        "password": "journal-secret-value",
        "enabled": True,
        "description": "A concise opening that continues into a much longer journal description for hover display.",
    }
    created = alice_client.post("/api/journal-configs", json=payload, headers={"X-CSRF-Token": csrf})
    assert created.status_code == 200, created.text
    # The plaintext password and internal secret reference are never echoed.
    configs = alice_client.get("/api/journal-configs").json()["configs"]
    assert len(configs) == 1 and configs[0]["credential_configured"] is True
    assert "credential_ref" not in configs[0]
    assert "owner_user_id" not in configs[0]
    with repo.connection() as conn:
        ref = conn.execute(
            "SELECT credential_ref FROM journal_configs WHERE id=? AND owner_user_id=?",
            (configs[0]["id"], alice),
        ).fetchone()[0]
    assert "journal-secret-value" not in ref
    assert ref.startswith(f"users/{alice}/credentials/")
    assert store.read(ref) == "journal-secret-value"

    config_page = alice_client.get("/config")
    assert config_page.status_code == 200
    assert '<table class="account-table config-table">' in config_page.text
    assert '<caption class="visually-hidden">' in config_page.text
    assert "登录账号与凭据" in config_page.text
    assert "Alice MixedCase Journal" in config_page.text
    account_cell = config_page.text.split('<td class="config-account-cell">', 1)[1].split("</td>", 1)[0]
    assert "alice" in account_cell and "凭据已配置" in account_cell
    assert "<a " not in account_cell and payload["journal_url"] not in account_cell
    preview = payload["description"][:32] + "…"
    assert preview in config_page.text
    assert f'title="{payload["description"]}"' in config_page.text
    assert f'aria-label="完整描述：{payload["description"]}"' in config_page.text
    assert 'class="account-table-actions config-table-actions"' in config_page.text
    assert payload["journal_url"] in config_page.text
    assert "credential_ref" not in config_page.text
    assert "owner_user_id" not in config_page.text
    assert "journal-secret-value" not in config_page.text

    edited = alice_client.put(
        f"/api/journal-configs/{configs[0]['id']}",
        json={**payload, "short_name": "AJ", "description": "Updated", "password": ""},
        headers={"X-CSRF-Token": csrf},
    )
    assert edited.status_code == 200
    internal = repo.list_journal_configs(alice)[0]
    assert internal["short_name"] == "AJ"
    assert internal["description"] == "Updated"
    assert internal["credential_ref"] == ref

    # Bob cannot see Alice's configuration.
    bob_client = TestClient(app)
    html_login(bob_client, "bob@example.test")
    assert bob_client.get("/api/journal-configs").json()["configs"] == []
    # Provider/URL mismatch is rejected.
    bob_csrf = session_csrf(bob_client)
    bad = bob_client.post(
        "/api/journal-configs",
        json={
            "journal_name": "X",
            "journal_url": "https://evil.test",
            "username": "b",
            "provider": "scholarone",
            "password": "x" * 12,
        },
        headers={"X-CSRF-Token": bob_csrf},
    )
    assert bad.status_code == 400


def test_hidden_and_journey_api_are_tenant_scoped(tmp_path):
    repo, _, _, app = build(tmp_path)
    alice = add_user(repo, "alice@example.test")
    bob = add_user(repo, "bob@example.test")
    alice_config = repo.create_journal_config(
        alice, {"journal_name": "Alice", "journal_url": "https://mc.manuscriptcentral.com/a", "username": "a"}
    )
    bob_config = repo.create_journal_config(
        bob, {"journal_name": "Bob", "journal_url": "https://mc.manuscriptcentral.com/b", "username": "b"}
    )
    for owner, config_id in ((alice, alice_config), (bob, bob_config)):
        for original_id, status in (("ONE", "Under Review"), ("TWO", "Revision")):
            repo.save_manuscript(
                owner,
                config_id,
                {
                    "original_id": original_id,
                    "manuscript_id": original_id,
                    "title": f"{owner}-{original_id}",
                    "status": status,
                    "detailed_status": status,
                },
            )

    client = TestClient(app)
    html_login(client, "alice@example.test")
    csrf = session_csrf(client)
    assert client.put("/api/manuscripts/ONE/hidden").status_code == 403
    hidden = client.put("/api/manuscripts/ONE/hidden", headers={"X-CSRF-Token": csrf})
    assert hidden.status_code == 200
    assert [item["original_id"] for item in client.get("/api/manuscripts").json()["manuscripts"]] == ["TWO"]
    hidden_page = client.get("/?view=hidden")
    assert hidden_page.status_code == 200 and "1-ONE" in hidden_page.text

    assert client.delete("/api/manuscripts/ONE/hidden", headers={"X-CSRF-Token": csrf}).status_code == 200
    created = client.post(
        "/api/journeys",
        json={"member_original_ids": ["ONE", "TWO"]},
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status_code == 201, created.text
    journey = created.json()["journey"]
    cards = client.get("/api/manuscript-cards").json()["cards"]
    assert len(cards) == 1 and cards[0]["kind"] == "journey"
    assert cards[0]["representative"]["original_id"] == "TWO"
    stale_revision = journey["revision"]
    reordered = client.put(
        f"/api/journeys/{journey['id']}/order",
        json={"ordered_original_ids": ["TWO", "ONE"], "expected_revision": stale_revision},
        headers={"X-CSRF-Token": csrf},
    )
    assert reordered.status_code == 200
    conflict = client.put(
        f"/api/journeys/{journey['id']}/order",
        json={"ordered_original_ids": ["ONE", "TWO"], "expected_revision": stale_revision},
        headers={"X-CSRF-Token": csrf},
    )
    assert conflict.status_code == 409

    assert client.put(f"/api/journeys/{journey['id']}/hidden", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/manuscripts").json()["manuscripts"] == []
    assert client.get("/api/manuscript-cards").json()["cards"] == []
    hidden_cards = client.get("/api/manuscript-cards?view=hidden").json()["cards"]
    assert len(hidden_cards) == 1 and hidden_cards[0]["journey_id"] == journey["id"]
    assert client.delete(f"/api/journeys/{journey['id']}/hidden", headers={"X-CSRF-Token": csrf}).status_code == 200

    bob_client = TestClient(app)
    html_login(bob_client, "bob@example.test")
    assert bob_client.get(f"/api/journeys/{journey['id']}").status_code == 404


def test_navigation_badge_is_visible_card_scoped_and_does_not_renew_session(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    add_user(repo, "bob@example.test")
    add_user(repo, "admin@example.test", admin=True)
    journal = repo.create_journal_config(
        owner, {"journal_name": "Journal", "journal_url": "https://example.test", "username": "a"}
    )
    for key in ("FIRST", "SECOND", "HIDDEN"):
        repo.save_manuscript(owner, journal, {"original_id": key, "manuscript_id": key, "status": "Under Review"})
    journey = repo.create_submission_journey(owner, ["FIRST", "SECOND"])
    repo.set_hidden(owner, "HIDDEN", True)
    endpoint = "/api/navigation/changes"
    client = TestClient(app)
    assert client.get(endpoint).status_code == 401
    html_login(client, "alice@example.test")
    for path in ("/updates", "/?view=hidden", "/journeys", "/runs/latest", "/profile"):
        page = BeautifulSoup(client.get(path).text, "html.parser")
        assert page.select_one('nav a[href="/?view=changed"] [data-nav-new-count]').text == "1"

    def idle_times():
        with repo.connection() as conn:
            return tuple(conn.execute("SELECT last_seen_at,idle_expires_at FROM user_sessions").fetchone())

    before = idle_times()
    assert client.get(endpoint).json() == {"count": 1}
    assert idle_times() == before
    other = TestClient(app)
    html_login(other, "bob@example.test")
    assert other.get(endpoint, params={"owner_user_id": owner}).json() == {"count": 0}
    admin = TestClient(app)
    html_login(admin, "admin@example.test")
    assert admin.get(endpoint).status_code == 403
    assert "data-nav-new-count" not in admin.get("/admin/users").text
    repo.set_submission_journey_hidden(owner, journey["id"], True)
    assert client.get(endpoint).json() == {"count": 0}
    assert BeautifulSoup(client.get("/journeys").text, "html.parser").select_one("[data-nav-new-count][hidden]")
    repo.set_hidden(owner, "HIDDEN", False)
    assert client.get(endpoint).json() == {"count": 1}
    repo.acknowledge(owner, "HIDDEN")
    assert client.get(endpoint).json() == {"count": 0}


def test_changed_view_includes_only_visible_unacknowledged_cards(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    config = repo.create_journal_config(
        owner, {"journal_name": "Journal", "journal_url": "https://example.test", "username": "a"}
    )
    for key in ("EARLY", "LATE", "READ", "HIDDEN", "SINGLE"):
        repo.save_manuscript(
            owner,
            config,
            {
                "original_id": key,
                "manuscript_id": key,
                "status": "Under Review",
                "submitted_date": "2026-01-01" if key == "EARLY" else "2026-02-01",
            },
        )
    repo.set_hidden(owner, "HIDDEN", True)
    repo.acknowledge(owner, "READ")
    repo.acknowledge(owner, "LATE")
    journey = repo.create_submission_journey(owner, ["EARLY", "LATE"])
    client = TestClient(app)
    home = html_login(client, "alice@example.test")
    assert (
        home.text.index('href="/?view=starred"')
        < home.text.index('href="/?view=changed"')
        < home.text.index('href="/?view=hidden"')
    )
    assert BeautifulSoup(home.text, "html.parser").select_one("#newCount").parent["href"] == "/?view=changed"
    page = BeautifulSoup(client.get("/?view=changed").text, "html.parser")
    active = page.select_one('nav [aria-current="page"]')
    assert active.select_one("span").text == "有新状态"
    assert active.select_one("[data-nav-new-count]").text == "2"
    assert page.select_one("[data-sidebar-open][data-has-changes]")
    assert {card["data-original-id"] for card in page.select(".manuscript-card")} == {"SINGLE", "LATE"}
    assert page.select_one('tr[data-original-id="LATE"] button[data-do="unread"]')
    grouped = next(c for c in json.loads(page.select_one("#deskData").string) if c["journey_id"])
    assert [m["original_id"] for m in grouped["members"] if m["unread"]] == ["EARLY"]
    headers = {"X-CSRF-Token": session_csrf(client)}
    assert client.post(f"/api/journeys/{journey['id']}/acknowledge", headers=headers).is_success
    assert 'data-original-id="LATE"' not in client.get("/?view=changed").text
    assert client.post("/api/manuscripts/SINGLE/acknowledge", headers=headers).is_success
    empty = client.get("/?view=changed").text
    assert "没有待确认的新状态" in empty and "确认全部" not in empty
    assert BeautifulSoup(empty, "html.parser").select_one("#newCount").text == "0"
    assert BeautifulSoup(empty, "html.parser").select_one("[data-nav-new-count][hidden]")
    assert not BeautifulSoup(empty, "html.parser").select_one("[data-sidebar-open][data-has-changes]")
    assert 'data-original-id="SINGLE"' in client.get("/?view=all").text


def test_manuscript_navigation_includes_ongoing_and_hidden(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    config_id = repo.create_journal_config(
        owner, {"journal_name": "Journal", "journal_url": "https://mc.manuscriptcentral.com/j", "username": "a"}
    )
    repo.save_manuscript(
        owner,
        config_id,
        {
            "original_id": "ACTIVE",
            "manuscript_id": "ACTIVE",
            "title": "Active",
            "status": "Under Review",
            "detailed_status": "Under Review",
        },
    )
    repo.save_manuscript(
        owner,
        config_id,
        {
            "original_id": "INACTIVE",
            "manuscript_id": "INACTIVE",
            "title": "Inactive",
            "status": "Reject",
            "detailed_status": "Reject",
        },
    )
    repo.acknowledge(owner, "INACTIVE")
    client = TestClient(app)
    html_login(client, "alice@example.test")
    page = client.get("/")
    assert "/?view=all" in page.text and ">全部稿件<" in page.text
    assert "/?view=ongoing" in page.text and ">进行中<" in page.text
    assert "/?view=hidden" in page.text and ">隐藏稿件<" in page.text
    assert 'data-manuscript-id="ACTIVE"' in page.text
    assert 'data-manuscript-id="INACTIVE"' not in page.text
    assert 'href="/?view=ongoing" aria-current="page"' in page.text
    all_manuscripts = client.get("/?view=all")
    assert 'data-manuscript-id="ACTIVE"' in all_manuscripts.text
    assert 'data-manuscript-id="INACTIVE"' in all_manuscripts.text
    assert 'href="/?view=all" aria-current="page"' in all_manuscripts.text
    ongoing = client.get("/?view=ongoing")
    assert "Active" in ongoing.text
    assert 'href="/journeys"' in page.text
    assert 'id="journeyModal"' not in page.text and 'id="createJourneyBtn"' not in page.text
    assert "openJourneyEditor" not in page.text
    desk_script = (Path(__file__).parents[1] / "src/manuscript_desk/static/ui/desk.js").read_text()
    assert "隐藏这次投稿？以后仍会继续抓取" in desk_script
    assert 'data-filter-scope="latest"' in page.text
    assert 'data-filter-scope="any"' in page.text
    assert "只看最新" in page.text and "任一投稿" in page.text
    soup = BeautifulSoup(page.text, "html.parser")
    assert len(soup.select("table.desk-table tbody tr")) == 1
    assert soup.select_one('tr[data-manuscript-id="ACTIVE"] [data-do="detail"]').text == "Active"
    assert soup.select_one("dialog#detailDialog #timeline")
    assert soup.select_one('dialog#detailDialog [data-do="prev"]')
    assert soup.select_one('dialog#detailDialog [data-do="next"]')
    assert soup.select_one('[data-order="recent"]') and soup.select_one('[data-order="journal"]')
    assert "generateManuscriptTimeline(res.history, current.original_id)" in desk_script
    assert not soup.select("tbody .collapse")


def test_manuscript_update_buttons_and_separate_run_pages():
    root = Path(__file__).parents[1]
    manuscript_template = (root / "src/manuscript_desk/templates/index.html").read_text()
    automation_template = (root / "src/manuscript_desk/templates/automation.html").read_text()
    automation_script = (root / "src/manuscript_desk/static/automation.js").read_text()

    assert "journal-update-btn" in manuscript_template and "button.disabled = running" not in manuscript_template
    script = (root / "src/manuscript_desk/static/ui/desk.js").read_text()
    assert 'data-do="update"' in manuscript_template
    assert "manualUpdate(m.journal_config_id, b)" in script
    assert "detail.open ? member : c.members.at(-1)" in script
    assert (
        "JSON.stringify({update_scope: 'journal', journal_config_ids: [Number(journalConfigId)]})"
        in manuscript_template
    )
    assert 'role="tablist"' not in automation_template
    assert 'id="panel-settings"' in automation_template and 'class="run-table"' not in automation_template
    assert "/api/automation/runs" not in automation_script
    log_script = (root / "src/manuscript_desk/static/ui/runs.js").read_text()
    assert "/api/automation/smtp" not in log_script
    assert "/api/automation/jobs" not in log_script


def test_automation_run_log_shows_safe_troubleshooting_detail():
    root = Path(__file__).parents[1]
    automation_script = (root / "src/manuscript_desk/static/ui/runs.js").read_text()

    # Source, scope, and per-failure diagnostics render as fixed Chinese labels.
    assert "手动运行" in automation_script and "定时任务" in automation_script
    assert "全部启用期刊" in automation_script
    assert "diagnosticLabels" in automation_script
    assert "provider_table_headers_changed" in automation_script
    assert "稿件列表字段发生变化" in automation_script
    # Duration is derived client-side and failures are surfaced, not hidden.
    assert "function formatDuration" in automation_script
    assert "function failureLines" in automation_script
    assert "metaParts.push(`耗时 ${duration}`)" in automation_script
    # Run rows never read a serialized summary blob.
    assert "summary_json" not in automation_script


def test_automation_runs_api_exposes_safe_troubleshooting_fields(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    config_id = repo.create_journal_config(
        owner,
        {
            "journal_name": "Layout Journal",
            "journal_url": "https://example.test",
            "username": "a",
            "provider": "scholarone",
        },
    )
    client = TestClient(app)
    html_login(client, "alice@example.test")

    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).replace(microsecond=0)
    request = repo.enqueue_run(owner, "update", now.isoformat(), requested_by_user_id=owner)["request"]
    claimed = repo.claim_next_run(owner, "worker", now=now)
    run_id = repo.start_claimed_run(owner, claimed["id"], "worker")
    repo.finish_run(
        owner,
        run_id,
        "partial",
        {
            "result": "partial",
            "update_scope": "all",
            "attempted_journals": 1,
            "successful_journals": 0,
            "failed_journals": 1,
            "journal_results": [
                {
                    "journal_config_id": config_id,
                    "success": False,
                    "error_code": "tracking_failed",
                    "diagnostic_code": "provider_table_headers_changed",
                }
            ],
        },
    )

    run = client.get("/api/automation/runs").json()["runs"][0]
    assert run["source"] == "manual"
    assert run["started_at"] and run["finished_at"]
    assert run["summary"]["update_scope"] == "all"
    failure = run["summary"]["failures"][0]
    assert failure == {
        "code": "tracking_failed",
        "diagnostic_code": "provider_table_headers_changed",
        "journal_name": "Layout Journal",
    }
    rendered = str(run)
    assert "summary_json" not in rendered and "credential" not in rendered
    assert "owner_user_id" not in rendered and f"'id': {request['id']}" not in rendered


def test_manual_update_frontend_polls_and_reloads_each_request_once():
    template = (Path(__file__).parents[1] / "src/manuscript_desk/templates/index.html").read_text()

    assert "let _watchedRequestId = null;" in template
    assert "function stopPolling()" in template
    assert "if (_pollController) _pollController.abort();" in template
    assert "const generation = _pollGeneration;" in template
    assert "if (generation !== _pollGeneration || !resp.ok) return;" in template
    assert "if (generation !== _pollGeneration || _watchedRequestId === null) return;" in template
    assert "if (!watchedTerminal && _watchedRequestId !== null) {" in template
    assert "_watchedRequestId = null;\n                cancelPendingReload();" in template
    assert "if (renderUpdateStatus(s)) startPolling();" in template
    assert "watchActiveRequest(startResult.request_id);" in template
    assert "if (startResult.active && startResult.request_id != null)" in template
    assert "watchActiveRequest(startResult.request_id);\n                        startPolling();" in template
    assert "setUpdateBtn(true);\n            stopPolling();" in template
    assert "sessionGet(_reloadedRequestKey) === key" in template
    assert "sessionSet(_reloadedRequestKey, key);" in template
    assert "key !== _watchedRequestId" in template
    assert "s.outcome === 'success' || s.outcome === 'partial'" in template
    assert "if (_reloadRequestId !== null && _reloadRequestId !== key) cancelPendingReload();" in template
    assert "_reloadScheduled" not in template


def test_manual_update_frontend_status_dismissal_is_request_scoped():
    template = (Path(__file__).parents[1] / "src/manuscript_desk/templates/index.html").read_text()

    assert "const _dismissedRequestPrefix = 'manuscriptDesk.update.dismissed.';" in template
    assert "sessionSet(`${_dismissedRequestPrefix}${_statusRequestId}`, '1');" in template
    assert "isStatusDismissed(requestId)" in template
    assert "bar.style.display = '';" in template


def test_manual_update_enqueue_and_status(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    repo.create_journal_config(
        owner,
        {
            "journal_name": "Journal",
            "journal_url": "https://example.test",
            "username": "alice",
            "provider": "scholarone",
        },
    )
    client = TestClient(app)
    html_login(client, "alice@example.test")
    csrf = session_csrf(client)
    first = client.post("/api/update", headers={"X-CSRF-Token": csrf}).json()
    assert first["phase"] == "queued" and first["active"] is True
    # A second enqueue while one is queued attaches to the active request.
    second = client.post("/api/update", headers={"X-CSRF-Token": csrf}).json()
    assert second["created"] is False
    assert second["request_id"] == first["request_id"]
    status = client.get("/api/update/status").json()
    assert status["active"] is True and status["phase"] == "queued"


def test_update_workspace_scopes_and_query_history(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    other = add_user(repo, "bob@example.test")

    def config(name, user=owner, enabled=True):
        return repo.create_journal_config(
            user,
            {
                "journal_name": name,
                "journal_url": "https://example.test/" + name,
                "username": "private-login",
                "credential_ref": "private-ref",
                "enabled": enabled,
            },
        )

    active = config("WorkingOnly")
    starred = config("StarOnly")
    disabled = config("Disabled", enabled=False)
    hidden = config("HiddenOnly")
    config("OtherTenant", other)
    for key, journal, status in [
        ("A", active, "Under Review"),
        ("B", active, "Revision"),
        ("C", starred, "Reject"),
        ("D", disabled, "Revision"),
        ("E", hidden, "Revision"),
    ]:
        repo.save_manuscript(owner, journal, {"original_id": key, "manuscript_id": key, "status": status})
        if key in "CDE":
            repo.toggle_star(owner, key)
    repo.set_hidden(owner, "E", True)
    repo.persist_journal_result(owner, active, {"outcome": "verified_empty"})
    repo.persist_journal_result(owner, active, {"outcome": "failed", "error_code": "provider_login_failed"})
    client = TestClient(app)
    assert client.get("/updates", follow_redirects=False).headers["location"] == "/login"
    html_login(client, "alice@example.test")
    html = client.get("/updates").text
    assert all(value not in html for value in ("private-ref", "private-login", "OtherTenant"))
    page = BeautifulSoup(html, "html.parser")
    assert page.select_one('[aria-labelledby="nav-workflow"] a[aria-current="page"]')["href"] == "/updates"
    assert page.select_one(f'button[data-journal="{disabled}"]').has_attr("disabled")
    assert "查询失败" in page.select_one(f'button[data-journal="{active}"]').parent.text
    assert len(page.select('[data-scope="journal"]')) == 4
    assert not page.select("a.journal-link")
    assert client.post("/api/update", json={"update_scope": "working"}).status_code == 403
    headers = {"X-CSRF-Token": session_csrf(client)}

    def start(scope, **kwargs):
        return client.post("/api/update", json={"update_scope": scope, **kwargs}, headers=headers)

    assert start("working", journal_config_ids=[starred]).status_code == 400
    assert start("starred", journal_config_ids=[active]).status_code == 400
    assert start("journal", journal_config_ids=[disabled]).status_code == 409
    for scope, expected in [("working", [active]), ("starred", [starred]), ("all", None)]:
        response = start(scope)
        assert response.status_code == 202
        assert start(scope).json()["created"] is False
        if scope == "working":
            addition = start("starred")
            assert addition.status_code == 202 and addition.json()["added"] == 1
            assert addition.json()["request_id"] == response.json()["request_id"]
            scope, expected = "mixed", [active, starred]
        assert 'data-active="true"' in client.get("/updates").text
        claim = repo.claim_next_run(owner, "worker")
        assert claim["payload"]["update_scope"] == scope
        assert claim["payload"].get("journal_config_ids") == expected
        run = repo.start_claimed_run(owner, claim["id"], "worker")
        repo.finish_run(owner, run, "success")
    repo.toggle_star(owner, "C")
    assert start("starred").status_code == 409
    assert repo.active_update_request(owner) is None


def test_updates_page_renders_safe_journal_login_links(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    repo.create_journal_config(
        owner,
        {
            "journal_name": "Management Science",
            "short_name": "MS",
            "journal_url": "http://MC.ManuscriptCentral.com/ms",
            "username": "alice",
            "provider": "scholarone",
        },
    )
    repo.create_journal_config(
        owner,
        {
            "journal_name": "Decision Support Systems",
            "short_name": "DSS",
            "journal_url": "https://www.editorialmanager.com/dss/",
            "username": "alice",
            "provider": "editorial_manager",
        },
    )
    repo.create_journal_config(
        owner,
        {
            "journal_name": "Unsafe Journal",
            "journal_url": "javascript:alert(1)",
            "username": "alice",
            "provider": "scholarone",
        },
    )
    client = TestClient(app)
    html_login(client, "alice@example.test")
    page = BeautifulSoup(client.get("/updates").text, "html.parser")
    links = {a["href"]: a for a in page.select("a.journal-link")}
    assert set(links) == {
        "https://mc.manuscriptcentral.com/ms",
        "https://www.editorialmanager.com/dss/",
    }
    for href, link in links.items():
        assert link.get("target") == "_blank"
        assert set(link.get("rel") or []) == {"noopener", "noreferrer"}
    assert "Unsafe Journal" in page.text
    repo.persist_journal_result(owner, repo.list_journal_configs(owner)[0]["id"], {"outcome": "verified_empty"})
    updated = BeautifulSoup(client.get("/updates").text, "html.parser")
    time_el = updated.select_one(".journal-result time[data-utc]")
    assert time_el is not None and time_el.get("data-ago") == "past"


def test_manual_journal_update_is_scoped_and_tenant_safe(tmp_path):
    repo, _, _, app = build(tmp_path)
    alice = add_user(repo, "alice@example.test")
    bob = add_user(repo, "bob@example.test")
    own = repo.create_journal_config(
        alice,
        {"journal_name": "Own", "journal_url": "https://example.test", "username": "alice", "provider": "scholarone"},
    )
    foreign = repo.create_journal_config(
        bob,
        {"journal_name": "Foreign", "journal_url": "https://example.test", "username": "bob", "provider": "scholarone"},
    )
    client = TestClient(app)
    html_login(client, "alice@example.test")
    headers = {"X-CSRF-Token": session_csrf(client)}

    started = client.post(
        "/api/update",
        json={"update_scope": "journal", "journal_config_ids": [own]},
        headers=headers,
    )
    assert started.status_code == 202
    with repo.connection() as conn:
        payload = json.loads(conn.execute("SELECT payload_json FROM automation_run_requests").fetchone()[0])
    assert payload.pop("queue") == [{"journal_config_id": own, "state": "queued", "scopes": ["journal"]}]
    assert payload == {"update_scope": "journal", "journal_config_ids": [own]}

    repo.finish_run(
        alice,
        repo.start_claimed_run(alice, repo.claim_next_run(alice, "worker")["id"], "worker"),
        "success",
    )
    denied = client.post(
        "/api/update",
        json={"update_scope": "journal", "journal_config_ids": [foreign]},
        headers=headers,
    )
    assert denied.status_code == 404 and denied.json()["detail"] == "期刊配置不存在"

    for invalid_ids in ([{}], [own, "2"], [True]):
        malformed = client.post(
            "/api/update",
            json={"update_scope": "journal", "journal_config_ids": invalid_ids},
            headers=headers,
        )
        assert malformed.status_code == 400
        assert malformed.json()["detail"] == "更新请求格式无效"


def test_manual_update_without_enabled_journal_is_controlled(tmp_path):
    repo, _, _, app = build(tmp_path)
    add_user(repo, "alice@example.test")
    client = TestClient(app)
    html_login(client, "alice@example.test")
    response = client.post("/api/update", headers={"X-CSRF-Token": session_csrf(client)})
    assert response.status_code == 409
    assert response.json()["error_code"] == "no_enabled_journals"
    with repo.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM automation_run_requests").fetchone()[0] == 0


def test_manual_update_terminal_status_is_flat_and_sanitized(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    repo.create_journal_config(
        owner,
        {
            "journal_name": "Journal",
            "journal_url": "https://example.test",
            "username": "alice",
            "provider": "scholarone",
        },
    )
    client = TestClient(app)
    html_login(client, "alice@example.test")
    csrf = session_csrf(client)
    started = client.post("/api/update", headers={"X-CSRF-Token": csrf}).json()
    claimed = repo.claim_next_run(owner, "test-worker")
    run_id = repo.start_claimed_run(owner, claimed["id"], "test-worker")
    repo.finish_run(
        owner,
        run_id,
        "failed",
        {
            "result": "failed",
            "error": "browser_start_failed",
            "attempted_journals": 1,
            "successful_journals": 0,
            "failed_journals": 1,
        },
    )

    status = client.get("/api/update/status").json()

    assert status["request_id"] == started["request_id"]
    assert status["active"] is False and status["phase"] == "failed"
    assert status["outcome"] == "failed" and status["error_code"] == "browser_start_failed"
    assert "自动化浏览器无法启动" in status["message"]
    rendered = str(status)
    assert "SessionNotCreatedException" not in rendered and "chromedriver" not in rendered.casefold()


def test_admin_invitation_html_is_idempotent_and_token_free(tmp_path):
    repo, _, mailer, app = build(tmp_path)
    add_user(repo, "admin@example.test", admin=True)
    client = TestClient(app)
    html_login(client, "admin@example.test")
    csrf = session_csrf(client)
    payload = {
        "email": "invite@example.test",
        "username": "inviteuser",
        "display_name": "Invite",
        "csrf_token": csrf,
    }

    first = client.post("/admin/users/invite", data=payload)
    assert first.status_code == 200 and "邀请已发送。" in first.text
    assert len(mailer.invitations) == 1
    second = client.post("/admin/users/invite", data=payload)
    assert second.status_code == 200 and "邀请已存在，无需重复创建" in second.text
    assert len(mailer.invitations) == 1
    assert "raw-token-dialog" not in second.text
    assert "#token=" not in second.text
    with repo.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE email='invite@example.test'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM activation_tokens").fetchone()[0] == 1


def test_admin_invitation_resend_rotates_token(tmp_path):
    repo, _, mailer, app = build(tmp_path)
    add_user(repo, "admin@example.test", admin=True)
    client = TestClient(app)
    html_login(client, "admin@example.test")
    csrf = session_csrf(client)
    client.post(
        "/admin/users/invite",
        data={
            "email": "invite@example.test",
            "username": "inviteuser",
            "display_name": "Invite",
            "csrf_token": csrf,
        },
    )
    invited = repo.get_user_by_email("invite@example.test")
    first_token = mailer.invitations[-1][1]
    response = client.post(f"/admin/users/{invited['id']}/resend-invitation", data={"csrf_token": csrf})
    assert response.status_code == 200 and "旧链接已失效" in response.text
    second_token = mailer.invitations[-1][1]
    assert second_token != first_token
    assert len(mailer.invitations) == 2


def test_automation_jobs_owner_scoped_and_cron_preview(tmp_path):
    repo, _, _, app = build(tmp_path)
    add_user(repo, "alice@example.test")
    client = TestClient(app)
    html_login(client, "alice@example.test")
    csrf = session_csrf(client)
    headers = {"X-CSRF-Token": csrf}
    # Cron preview returns concrete future timestamps.
    preview = client.post(
        "/api/automation/cron-preview",
        json={"cron_expression": "0 7 * * *", "timezone": "Asia/Shanghai"},
        headers=headers,
    )
    assert preview.status_code == 200 and len(preview.json()["next_runs"]) == 5
    # Create an email job scoped to the tenant.
    created = client.post(
        "/api/automation/jobs",
        json={
            "kind": "email",
            "name": "Daily",
            "cron_expression": "0 7 * * *",
            "timezone": "Asia/Shanghai",
            "enabled": True,
            "manuscript_scope": "working",
            "delivery_policy": "changes_only",
            "recipients": ["alice@example.test"],
        },
        headers=headers,
    )
    assert created.status_code == 200
    jobs = client.get("/api/automation/jobs").json()
    assert len(jobs["jobs"]) == 1 and jobs["jobs"][0]["recipients"] == ["alice@example.test"]
    assert jobs["jobs"][0]["next_run_iso"]
    assert jobs["jobs"][0]["manuscript_scope"] == "working"
    stored_job = repo.get_automation_job(repo.get_user_by_email("alice@example.test")["id"], created.json()["id"])
    assert stored_job["payload"]["manuscript_scope"] == "working"
    invalid_scope = client.post(
        "/api/automation/jobs",
        json={
            "kind": "email",
            "name": "Invalid",
            "cron_expression": "0 7 * * *",
            "timezone": "Asia/Shanghai",
            "manuscript_scope": "unknown",
            "recipients": ["alice@example.test"],
        },
        headers=headers,
    )
    assert invalid_scope.status_code == 400
    assert jobs["scheduler"]["is_running"] is False

    rare_preview = client.post(
        "/api/automation/cron-preview",
        json={"cron_expression": "15 8 * * *", "timezone": "Asia/Kathmandu"},
        headers=headers,
    )
    assert rare_preview.status_code == 200
    rare_job = client.post(
        "/api/automation/jobs",
        json={
            "kind": "update",
            "name": "Chatham",
            "cron_expression": "30 9 * * *",
            "timezone": "Pacific/Chatham",
            "enabled": True,
        },
        headers=headers,
    )
    assert rare_job.status_code == 200
    assert (
        repo.get_automation_job(repo.get_user_by_email("alice@example.test")["id"], rare_job.json()["id"])["timezone"]
        == "Pacific/Chatham"
    )
    invalid = client.post(
        "/api/automation/cron-preview", json={"cron_expression": "0 7 * * *", "timezone": "UTC+8"}, headers=headers
    )
    assert invalid.status_code == 400


def test_automation_runs_api_uses_job_or_request_kind(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    client = TestClient(app)
    html_login(client, "alice@example.test")

    with repo.connection() as conn:
        request_id = conn.execute(
            """INSERT INTO automation_run_requests
               (owner_user_id,kind,source,scheduled_for,status,requested_by_user_id)
               VALUES(?,'update','manual',CURRENT_TIMESTAMP,'running',?)""",
            (owner, owner),
        ).lastrowid
        conn.execute(
            """INSERT INTO automation_job_runs
               (owner_user_id,request_id,status,summary_json,started_at)
               VALUES(?,?,'running','{}',CURRENT_TIMESTAMP)""",
            (owner, request_id),
        )

    response = client.get("/api/automation/runs")
    assert response.status_code == 200
    run = response.json()["runs"][0]
    assert run["kind"] == "update"
    assert run["job_name"] == "手动"
    assert "summary" in run and "summary_json" not in run
    assert run["summary"]["message_code"] == "historical_summary_unavailable"
    page = client.get("/runs")
    assert page.status_code == 200
    assert 'class="run-table"' in page.text
    assert 'id="run-summary-dialog"' not in page.text
    script = (Path(__file__).parents[1] / "src/manuscript_desk/static/ui/runs.js").read_text()
    assert "summary_json" not in script
    assert "data-run-summary" not in script
    assert "部分完成" in script and "没有发现变化" in script


def test_shortcut_check_age_and_title_length(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    config = repo.create_journal_config(
        owner, {"journal_name": "Journal", "journal_url": "https://example.test", "username": "a"}
    )
    repo.create_api_token(owner, "test-read", "test", ["working:read", "starred:read"])
    now = datetime.now(timezone.utc)
    first = (now - timedelta(days=4, hours=2)).isoformat()
    latest = (now - timedelta(minutes=15, seconds=5)).isoformat()
    title = "An international comparison of cities"
    paper = {"original_id": "A", "manuscript_id": "A", "title": title, "status": "Under Review"}
    repo.save_manuscript(owner, config, dict(paper, recorded_at=first))
    repo.toggle_star(owner, "A")
    repo.save_manuscript(owner, config, dict(paper, recorded_at=latest))
    repo.persist_journal_result(owner, config, {"outcome": "failed"})
    client = TestClient(app)
    for route in ("working", "starred"):
        page = BeautifulSoup(client.get(f"/{route}?api=test-read").text, "html.parser")
        assert [th.text for th in page.select("th")][-2:] == ["Updated", "Last Checked"]
        cells = page.select("tbody td")
        assert cells[2]["title"] == title and cells[2].text == title[:20] + "…"
        assert cells[4]["title"] == first and cells[4].text == "4 days ago"
        assert cells[5]["title"] == latest and cells[5].text == "15 minutes ago"
    for minutes, short in enumerate(("12345678901234567890", "一二三四五六七八九十", "One two three four")):
        checked = (now - timedelta(minutes=10 - minutes)).isoformat()
        repo.save_manuscript(owner, config, dict(paper, title=short, recorded_at=checked))
        page = BeautifulSoup(client.get("/working?api=test-read").text, "html.parser")
        assert page.select_one("td.tt").text == short
    assert _time_ago((now - timedelta(hours=1, minutes=5)).isoformat(), subday=True) == "1 hour ago"
    assert _time_ago(None, subday=True) == ""


def test_shortcut_token_links_are_persisted_and_scoped(tmp_path):
    repo, store, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    config = repo.create_journal_config(
        owner,
        {
            "journal_name": "Journal",
            "journal_url": "https://example.test",
            "short_name": "JRN",
            "username": "alice",
        },
    )
    repo.save_manuscript(
        owner,
        config,
        {
            "original_id": "STAR",
            "manuscript_id": "STAR",
            "title": "Starred paper",
            "journal": "Journal",
            "status": "Under Review",
            "detailed_status": "Under Review",
        },
    )
    repo.toggle_star(owner, "STAR")
    client = TestClient(app)
    html_login(client, "alice@example.test")
    csrf = session_csrf(client)
    shortcuts = client.get("/shortcuts")
    assert shortcuts.status_code == 200
    assert "请先保存网站地址" in shortcuts.text
    assert (
        client.post(
            "/shortcuts/base-url", data={"base_url": "http://203.0.113.20:8123/", "csrf_token": csrf}
        ).status_code
        == 200
    )
    created = client.post(
        "/shortcuts/tokens",
        data={"label": "iPhone Shortcuts", "csrf_token": csrf},
    )
    assert created.status_code == 200
    assert "http://203.0.113.20:8123/starred?api=" in created.text
    assert "/update_starred?api=" in created.text
    assert "/working?api=" in created.text
    assert "/update_working?api=" in created.text
    with repo.connection() as conn:
        token = dict(conn.execute("SELECT * FROM api_tokens WHERE owner_user_id=?", (owner,)).fetchone())
    assert token["scopes"] == "starred:read starred:update working:read working:update"
    assert token["secret_ref"].startswith(f"users/{owner}/tokens/")
    raw = store.read(token["secret_ref"])
    assert raw not in token["token_hash"]

    fresh = TestClient(app)
    starred = fresh.get(f"/starred?api={raw}")
    assert starred.status_code == 200
    assert "Starred paper" in starred.text
    assert ">JRN</td>" in starred.text
    assert "ago</td>" in starred.text or ">today</td>" in starred.text
    assert 'class="bar"' in starred.text
    assert "<table>" in starred.text
    assert 'class="chip c-t"' in starred.text
    assert "只读标星稿件状态" in starred.text
    assert starred.headers["referrer-policy"] == "no-referrer"
    assert starred.headers["cache-control"] == "no-store"
    working = fresh.get(f"/working?api={raw}")
    assert working.status_code == 200
    assert "Starred paper" in working.text
    assert "只读进行中稿件状态" in working.text
    assert working.headers["cache-control"] == "no-store"

    result = {}

    def open_update():
        result["response"] = fresh.get(f"/update_starred?api={raw}")

    waiter = threading.Thread(target=open_update)
    waiter.start()
    deadline = time.time() + 3
    request_row = None
    while time.time() < deadline:
        with repo.connection() as conn:
            request_row = conn.execute(
                """SELECT * FROM automation_run_requests
                   WHERE owner_user_id=? AND kind='update' ORDER BY id DESC LIMIT 1""",
                (owner,),
            ).fetchone()
        if request_row:
            break
        time.sleep(0.01)
    assert request_row is not None
    assert waiter.is_alive()
    claimed = repo.claim_next_run(owner, "test-worker")
    run_id = repo.start_claimed_run(owner, claimed["id"], "test-worker")
    repo.save_manuscript(
        owner,
        config,
        {
            "original_id": "STAR",
            "manuscript_id": "STAR",
            "title": "Starred paper",
            "journal": "Journal",
            "status": "Revision",
            "detailed_status": "Major Revision",
            "recorded_at": "2026-08-30 12:34:56",
        },
    )
    repo.finish_run(
        owner,
        run_id,
        "success",
        {
            "attempted_journals": 1,
            "successful_journals": 1,
            "failed_journals": 0,
            "update_scope": "starred",
        },
    )
    waiter.join(timeout=3)
    assert not waiter.is_alive()
    response = result["response"]
    assert response.status_code == 200
    assert "已更新 1/1 个标星期刊" in response.text
    assert "Major Revision" in response.text
    with repo.connection() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM automation_run_requests WHERE owner_user_id=? AND kind='update'",
                (owner,),
            ).fetchone()[0]
            == 1
        )
    alias_result = {}

    def open_legacy_alias():
        alias_result["response"] = fresh.get(f"/renew_starred?api={raw}")

    alias_waiter = threading.Thread(target=open_legacy_alias)
    alias_waiter.start()
    deadline = time.time() + 3
    second_request = None
    while time.time() < deadline:
        with repo.connection() as conn:
            second_request = conn.execute(
                "SELECT * FROM automation_run_requests WHERE owner_user_id=? ORDER BY id DESC LIMIT 1",
                (owner,),
            ).fetchone()
        if second_request and second_request["id"] != request_row["id"]:
            break
        time.sleep(0.01)
    assert second_request and second_request["id"] != request_row["id"]
    claimed = repo.claim_next_run(owner, "test-worker-alias")
    alias_run = repo.start_claimed_run(owner, claimed["id"], "test-worker-alias")
    repo.finish_run(
        owner,
        alias_run,
        "no_changes",
        {
            "attempted_journals": 1,
            "successful_journals": 1,
            "failed_journals": 0,
            "update_scope": "starred",
        },
    )
    alias_waiter.join(timeout=3)
    assert alias_result["response"].status_code == 200
    assert fresh.get(f"/starred/ack-all?api={raw}").status_code == 403
    assert fresh.get(f"/api/starred?api={raw}").status_code == 404

    revoked = client.post(
        f"/shortcuts/tokens/{token['id']}/revoke",
        data={"csrf_token": csrf},
    )
    assert revoked.status_code == 200
    assert fresh.get(f"/starred?api={raw}").status_code == 401
    with pytest.raises(FileNotFoundError):
        store.read(token["secret_ref"])


def test_shortcut_renew_timeout_continues_same_request(tmp_path):
    repo, store, _, app = build(tmp_path, shortcut_wait_seconds=0.05, shortcut_poll_seconds=0.01)
    owner = add_user(repo, "alice@example.test")
    config = repo.create_journal_config(
        owner,
        {
            "journal_name": "Journal",
            "journal_url": "https://example.test",
            "short_name": "JRN",
            "username": "alice",
        },
    )
    repo.save_manuscript(
        owner,
        config,
        {
            "original_id": "STAR",
            "manuscript_id": "STAR",
            "title": "Starred paper",
            "journal": "Journal",
            "status": "Under Review",
            "detailed_status": "Under Review",
        },
    )
    repo.toggle_star(owner, "STAR")
    session = TestClient(app)
    html_login(session, "alice@example.test")
    csrf = session_csrf(session)
    assert (
        session.post(
            "/shortcuts/base-url",
            data={"base_url": "https://desk.example.test/research/", "csrf_token": csrf},
        ).status_code
        == 200
    )
    session.post("/shortcuts/tokens", data={"label": "Shortcut", "csrf_token": csrf})
    with repo.connection() as conn:
        token = dict(conn.execute("SELECT * FROM api_tokens WHERE owner_user_id=?", (owner,)).fetchone())
    raw = store.read(token["secret_ref"])

    fresh = TestClient(app)
    pending = fresh.get(f"/update_starred?api={raw}")
    assert pending.status_code == 200
    assert "更新仍在进行" in pending.text
    assert raw not in pending.text
    match = re.search(r'href="([^"]*continue=[^"]+)"', pending.text)
    assert match
    continuation_url = match.group(1).replace("&amp;", "&")
    assert fresh.get(continuation_url.replace("/update_starred", "/update_working")).status_code == 401
    with repo.connection() as conn:
        request = dict(conn.execute("SELECT * FROM automation_run_requests WHERE owner_user_id=?", (owner,)).fetchone())
    claimed = repo.claim_next_run(owner, "test-worker")
    run_id = repo.start_claimed_run(owner, claimed["id"], "test-worker")
    repo.finish_run(
        owner,
        run_id,
        "no_changes",
        {
            "attempted_journals": 1,
            "successful_journals": 1,
            "failed_journals": 0,
        },
    )

    completed = fresh.get(continuation_url)
    assert completed.status_code == 200
    assert "没有发现变化" in completed.text
    reused = fresh.get(continuation_url)
    assert reused.status_code == 200
    with repo.connection() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM automation_run_requests WHERE owner_user_id=?", (owner,)).fetchone()[0]
            == 1
        )
    session.post(f"/shortcuts/tokens/{token['id']}/revoke", data={"csrf_token": csrf})
    assert fresh.get(continuation_url).status_code == 401


def test_legacy_json_token_api_is_not_exposed(tmp_path):
    repo, _, _, app = build(tmp_path)
    alice = add_user(repo, "alice@example.test")
    raw = "legacy-bearer-token-for-testing"
    repo.create_api_token(alice, raw, "legacy", ["manuscripts:read"])

    client = TestClient(app)
    assert client.get("/api/starred").status_code == 404
    assert client.get("/api/starred", headers={"Authorization": f"Bearer {raw}"}).status_code == 404
    assert client.post("/api/starred/acknowledge", headers={"Authorization": f"Bearer {raw}"}).status_code == 404
    assert client.get(f"/update_starred?api={raw}").status_code == 401
    assert client.get(f"/renew_starred?api={raw}").status_code == 401
    assert client.get(f"/starred?api={raw}").status_code == 401


@pytest.mark.parametrize("decision", ["Reject", "Accept", "Reject and Resubmit"])
def test_ongoing_retains_new_decisions_until_acknowledged(tmp_path, decision):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    add_user(repo, "bob@example.test")
    config_id = repo.create_journal_config(
        owner, {"journal_name": "Journal", "journal_url": "https://mc.manuscriptcentral.com/j", "username": "a"}
    )
    record = {
        "original_id": "CHANGED",
        "manuscript_id": "CHANGED",
        "title": "Changed paper",
        "recorded_at": "2026-01-01 00:00:00",
        "status": "Under Review",
        "detailed_status": "Under Review",
    }
    repo.save_manuscript(owner, config_id, record)
    repo.acknowledge(owner, "CHANGED")
    client = TestClient(app)
    html_login(client, "alice@example.test")
    csrf = session_csrf(client)
    assert 'data-manuscript-id="CHANGED"' in client.get("/").text
    repo.save_manuscript(
        owner, config_id, dict(record, status=decision, detailed_status=decision, recorded_at="2026-01-02 00:00:00")
    )
    for path in ("/", "/?view=ongoing", "/?view=all", "/?view=changed"):
        page = client.get(path)
        assert 'data-manuscript-id="CHANGED"' in page.text
        assert 'data-status-changed="true"' in page.text
    assert repo.statistics(owner)["ongoing"] == 1
    assert repo.working_update_target(owner)["journal_config_ids"] == []
    bob_client = TestClient(app)
    html_login(bob_client, "bob@example.test")
    assert 'data-manuscript-id="CHANGED"' not in bob_client.get("/").text
    assert bob_client.post(
        "/api/manuscripts/CHANGED/acknowledge", headers={"X-CSRF-Token": session_csrf(bob_client)}
    ).json() == {"success": False}
    assert repo.statistics(owner)["ongoing"] == 1
    assert client.post("/api/manuscripts/CHANGED/acknowledge").status_code == 403
    response = client.post("/api/manuscripts/CHANGED/acknowledge", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200
    assert 'data-manuscript-id="CHANGED"' not in client.get("/").text
    assert 'data-manuscript-id="CHANGED"' in client.get("/?view=all").text
    assert repo.statistics(owner)["ongoing"] == 0
    repo.save_manuscript(
        owner,
        config_id,
        dict(record, status=decision, detailed_status="New decision detail", recorded_at="2026-01-03 00:00:00"),
    )
    assert 'data-manuscript-id="CHANGED"' in client.get("/").text
    repo.set_hidden(owner, "CHANGED", True)
    assert 'data-manuscript-id="CHANGED"' not in client.get("/").text


def test_journey_management_all_members_deep_links_and_append(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "manager@example.test")
    add_user(repo, "other@example.test")
    add_user(repo, "admin@example.test", admin=True)
    config_id = repo.create_journal_config(
        owner,
        {"journal_name": "Synthetic Journal", "journal_url": "https://mc.manuscriptcentral.com/j", "username": "a"},
    )
    for index in range(1, 7):
        repo.save_manuscript(
            owner,
            config_id,
            {
                "original_id": f"MS{index}",
                "manuscript_id": f"MS{index}",
                "title": "Old searchable title"
                if index == 1
                else "<script>alert(1)</script>"
                if index == 5
                else f"New title {index}",
                "journal": "Synthetic Journal",
                "submitted_date": f"2024-0{index}-01",
                "status": "Accept",
            },
        )
    journey = repo.create_submission_journey(owner, ["MS4", "MS3", "MS2", "MS1"])
    repo.set_hidden(owner, "MS2", True)
    repo.set_submission_journey_hidden(owner, journey["id"], True)
    client = TestClient(app)
    assert client.get("/journeys", follow_redirects=False).headers["location"] == "/login"
    html_login(client, "manager@example.test")
    csrf = session_csrf(client)
    page = client.get(f"/journeys?edit={journey['id']}")
    assert page.status_code == 200
    assert 'href="/journeys" aria-current="page"' in page.text
    assert "Old searchable title" in page.text
    assert "<script>alert(1)</script>" not in page.text
    payload = json.loads(
        re.search(r'<script type="application/json" id="journey-data">(.*?)</script>', page.text, re.S).group(1)
    )
    assert payload["journeys"][0]["hidden"] is True
    assert payload["journeys"][0]["member_count"] == 4
    assert {item["original_id"] for item in payload["candidates"]} == {"MS5", "MS6"}
    assert client.get("/?view=hidden").text.count(f'href="/journeys?edit={journey["id"]}"') == 1
    assert client.get("/journeys?edit=invalid").status_code == 404
    body = {
        "ordered_original_ids": ["MS5", "MS4", "MS3", "MS2", "MS1"],
        "expected_revision": payload["journeys"][0]["revision"],
    }
    url = f"/api/journeys/{journey['id']}/order"
    assert client.put(url, json=body).status_code == 403
    result = client.put(url, json=body, headers={"X-CSRF-Token": csrf})
    assert result.status_code == 200
    assert [item["original_id"] for item in result.json()["journey"]["members"]] == ["MS1", "MS2", "MS3", "MS4", "MS5"]
    assert result.json()["journey"]["representative"]["original_id"] == "MS5"
    assert client.put(url, json=body, headers={"X-CSRF-Token": csrf}).status_code == 409
    assert client.get(f"/api/journeys/{journey['id']}").json()["journey"]["member_count"] == 5
    other = TestClient(app)
    html_login(other, "other@example.test")
    assert other.get(f"/journeys?edit={journey['id']}").status_code == 404
    assert other.put(url, json=body, headers={"X-CSRF-Token": session_csrf(other)}).status_code == 404
    admin = TestClient(app)
    html_login(admin, "admin@example.test")
    assert admin.get("/journeys", follow_redirects=False).headers["location"] == "/admin/users"
    assert client.delete(f"/api/journeys/{journey['id']}").status_code == 403
    assert client.delete(f"/api/journeys/{journey['id']}", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert repo.hidden_ids(owner) == {"MS2"}
    assert len(repo.latest_manuscripts(owner, visibility="all")) == 6


def test_update_status_explains_persistence_conflict_without_raw_details():
    status = _update_status_view(
        {
            "id": 1,
            "status": "failed",
            "result": "failed",
            "summary": {"error_code": "persistence_conflict", "raw_exception": "PRIVATE-SQL-DETAIL"},
        }
    )
    assert status["error_code"] == "persistence_conflict"
    assert status["message"] == "期刊数据保存冲突，本次更新未保存，原有数据已保留。"
    assert "PRIVATE" not in str(status)
    script = (Path(__file__).parents[1] / "src/manuscript_desk/static/ui/runs.js").read_text()
    assert "persistence_conflict: '期刊数据保存冲突，本次更新未保存，原有数据已保留'" in script


def test_regroup_merge_move_undo_owner_and_conflict(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    other = add_user(repo, "bob@example.test")

    def seed(user, ids):
        config = repo.create_journal_config(
            user, {"journal_name": "Example", "journal_url": "https://example.test", "username": "a"}
        )
        for n, mid in enumerate(ids):
            repo.save_manuscript(
                user,
                config,
                {
                    "original_id": mid,
                    "manuscript_id": mid,
                    "title": f"Record {mid}",
                    "submitted_date": f"2026-01-0{n + 1}",
                    "status": "Revision",
                },
            )

    seed(owner, "ABCDE")
    seed(other, "ABX")
    repo.toggle_star(owner, "A")
    repo.set_hidden(owner, "B", True)
    repo.acknowledge(owner, "C")
    a = repo.create_submission_journey(owner, ["A", "B"])
    b = repo.create_submission_journey(owner, ["C", "D"])
    client = TestClient(app)
    html_login(client, "alice@example.test")
    headers = {"X-CSRF-Token": session_csrf(client)}
    path = "/api/journey-regroup"

    def post(plan):
        return client.post(path, json=plan, headers=headers)

    def snap(group):
        return {"id": group["id"], "revision": group["revision"], "ids": [m["original_id"] for m in group["members"]]}

    def groups():
        return {tuple(m["original_id"] for m in j["members"]) for j in repo.list_submission_journeys(owner)}

    assert len(BeautifulSoup(client.get("/journeys").text, "html.parser").select("tbody tr")) == 2
    assert len(BeautifulSoup(client.get("/journeys?view=singles").text, "html.parser").select("tbody tr")) == 1
    plan = {"before": [snap(a), snap(b), {"ids": ["E"]}], "after": [list("DCBAE")]}
    assert client.post(path, json=plan).status_code == 403
    for invalid in (
        None,
        {},
        dict(plan, after=[["A"]]),
        dict(plan, after=[list("ABCDEE")]),
        dict(plan, before=[{"ids": [{}]}]),
    ):
        assert post(invalid).status_code == 400
    assert post({"before": [{"ids": ["E"]}, {"ids": ["X"]}], "after": [["E", "X"]]}).status_code == 404
    assert post({"before": [{"ids": ["E"]}, {"ids": ["A"]}], "after": [["E", "A"]]}).status_code == 409
    assert post({"before": [dict(snap(a), ids=["A"]), {"ids": ["E"]}], "after": [["A", "E"]]}).status_code == 409
    result = post(plan)
    assert result.status_code == 200
    assert groups() == {tuple("ABCDE")}
    assert post(plan).status_code in (409, 404)
    undo = result.json()["undo"]
    assert post(undo).status_code == 200
    assert groups() == {("A", "B"), ("C", "D")}
    assert post(undo).status_code == 409
    current = [snap(j) for j in repo.list_submission_journeys(owner)]
    result = post({"before": current, "after": [["A"], list("CDB")]})
    assert result.status_code == 200 and groups() == {tuple("BCD")}
    split = post({"before": result.json()["undo"]["before"], "after": [[i] for i in "ABCD"]})
    assert split.status_code == 200 and groups() == set()
    assert repo.hidden_ids(owner) == {"B"} and repo.starred_ids(owner) == {"A"}
    assert "C" not in repo.changed_status_ids(owner)
    assert len(repo.latest_manuscripts(owner, visibility="all")) == 5
    assert len(repo.latest_manuscripts(other, visibility="all")) == 3
    assert not repo.list_submission_journeys(other)


def test_row_star_targets_latest_visible_then_only_visible_stars(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "demo@example.test")
    journal = repo.create_journal_config(
        owner, {"journal_name": "Demo", "journal_url": "https://example.test", "username": "demo"}
    )
    ids = ["EARLY", "RECENT'&", "HIDDEN"]
    for i, key in enumerate(ids, 1):
        repo.save_manuscript(
            owner,
            journal,
            dict(original_id=key, manuscript_id=key, submitted_date=f"2026-0{i}-01", status="Under Review"),
        )
    repo.create_submission_journey(owner, ids)
    repo.set_hidden(owner, ids[-1], True)
    repo.toggle_star(owner, ids[-1])
    client = TestClient(app)
    html_login(client, "demo@example.test")
    headers = {"X-CSRF-Token": session_csrf(client)}

    def click(pressed, expected):
        page = BeautifulSoup(client.get("/?view=all").text, "html.parser")
        button = page.select_one('td[data-col="star"] button[data-do="star"]')
        assert button["aria-pressed"] == pressed
        targets = json.loads(button["data-star-ids"])
        assert targets == expected
        action = "unstar" if pressed == "true" else "star"
        assert client.post("/api/manuscript-batch", headers=headers, json={"action": action, "ids": targets}).is_success

    click("false", ids[1:2])
    assert repo.starred_ids(owner) == set(ids[1:])
    repo.toggle_star(owner, ids[0])
    click("true", ids[:2])
    assert repo.starred_ids(owner) == {ids[-1]}
    repo.toggle_star(owner, ids[0])
    click("true", ids[:1])
    assert repo.starred_ids(owner) == {ids[-1]}


def test_batch_and_regroup_roll_back_on_failure(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    config = repo.create_journal_config(
        owner, {"journal_name": "J", "journal_url": "https://example.test", "username": "a"}
    )
    for mid in "ABCD":
        repo.save_manuscript(owner, config, {"original_id": mid, "manuscript_id": mid})
    j = repo.create_submission_journey(owner, ["A", "B"])
    snapshot = {"id": j["id"], "ids": ["A", "B"], "revision": j["revision"]}
    with repo.connection() as conn:
        conn.execute(
            "CREATE TRIGGER synthetic_failure BEFORE INSERT ON submission_journey_members WHEN NEW.original_id='C' BEGIN SELECT RAISE(ABORT,'fixture'); END"
        )
    client = TestClient(app)
    html_login(client, "alice@example.test")
    headers = {"X-CSRF-Token": session_csrf(client)}
    plan = {"before": [snapshot, {"ids": ["C"]}], "after": [list("ABC")]}
    assert client.post("/api/journey-regroup", json=plan, headers=headers).status_code == 409
    assert repo.submission_journey(owner, j["id"]) == j
    path = "/api/manuscript-batch"

    def batch(action, ids, groups=None):
        return client.post(path, json={"action": action, "ids": list(ids), "groups": groups}, headers=headers)

    assert client.post(path, json={"action": "star", "ids": ["A"]}).status_code == 403
    assert batch("star", "AX").status_code == 404 and not repo.starred_ids(owner)
    assert batch("star", "AB").is_success and repo.starred_ids(owner) == set("AB")
    assert batch("unstar", "B").is_success and repo.starred_ids(owner) == {"A"}
    assert batch("hide", "AC").status_code == 409 and not repo.hidden_ids(owner)
    assert batch("hide", "ABC", [snapshot]).is_success
    assert repo.hidden_ids(owner) == {"C"} and repo.effectively_hidden_ids(owner) == set("ABC")
    assert client.post("/api/journey-regroup", json=plan, headers=headers).status_code == 409


def test_run_pages_nav_permissions_and_live_scheduler(tmp_path):
    from types import SimpleNamespace

    repo, _, _, app = build(tmp_path)
    add_user(repo, "alice@example.test")
    add_user(repo, "admin@example.test", admin=True)
    client = TestClient(app)
    admin = TestClient(app)
    html_login(admin, "admin@example.test")
    for path in ("/runs", "/runs/latest"):
        assert client.get(path, follow_redirects=False).headers["location"] == "/login"
        assert admin.get(path, follow_redirects=False).headers["location"] == "/admin/users"
    html_login(client, "alice@example.test")
    for path in ("/runs", "/runs/latest", "/automation"):
        response = client.get(path)
        assert response.status_code == 200
        page = BeautifulSoup(response.text, "html.parser")
        assert page.select_one('nav [aria-current="page"]')["href"] == path
        assert [x["href"] for x in page.select('[aria-labelledby="nav-runs"] a')] == ["/runs/latest", "/runs"]
        assert bool(page.select_one("#job-form")) == (path == "/automation")
        assert bool(page.select_one("#run-list")) == (path != "/automation")
        assert bool(page.select_one("#result")) == (path == "/runs")
    assert not client.get("/api/automation/jobs").json()["scheduler"]["available"]
    app.state.automation_runtime = SimpleNamespace(is_running=True)
    for live in (True, False):
        app.state.automation_runtime.is_running = live
        for path in ("/api/automation/jobs", "/api/scheduler/status"):
            state = client.get(path).json()["scheduler"]
            assert state["is_running"] is live and state["available"]


def test_retry_button_only_enqueues_owned_failures_and_rechecks_eligibility(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    bob = add_user(repo, "bob@example.test")

    def journal(user, n):
        return repo.create_journal_config(
            user, {"journal_name": f"Synthetic {n}", "journal_url": "https://example.test", "username": "a"}
        )

    good = journal(owner, 0)
    bad = [journal(owner, n) for n in range(1, 8)]
    foreign = journal(bob, 1)
    repo.enqueue_run(owner, "update", datetime.now(timezone.utc).replace(microsecond=0).isoformat())
    claimed = repo.claim_next_run(owner, "w")
    run = repo.start_claimed_run(owner, claimed["id"], "w")
    repo.finish_run(
        owner,
        run,
        "partial",
        {
            "result": "partial",
            "attempted_journals": 8,
            "failed_journals": 7,
            "successful_journals": 1,
            "journal_results": [{"journal_config_id": good, "success": True}]
            + [
                {
                    "journal_config_id": i,
                    "success": False,
                    "error_code": "browser_timeout",
                    "diagnostic_code": "provider_login_response_timeout",
                    "retry_count": 1,
                }
                for i in bad
            ],
        },
    )
    client = TestClient(app)
    html_login(client, "alice@example.test")
    row = client.get("/api/automation/runs?latest=true").json()["runs"][0]
    assert row["run_id"] == run and len(row["summary"]["failures"]) == 5
    assert row["summary"]["failures"][0]["retry_count"] == 1
    assert [t["config_id"] for t in row["retry_targets"]] == bad
    assert "failed_config_ids" not in row["summary"]
    url = f"/api/automation/runs/{run}/retry"
    headers = {"X-CSRF-Token": session_csrf(client)}
    assert client.post(url, json={"expected_ids": bad}).status_code == 403
    other = TestClient(app)
    html_login(other, "bob@example.test")
    assert not other.get("/api/automation/runs").json()["runs"]
    assert (
        other.post(url, json={"expected_ids": [foreign]}, headers={"X-CSRF-Token": session_csrf(other)}).status_code
        == 404
    )

    def retry(ids):
        return client.post(url, json={"expected_ids": ids}, headers=headers)

    for ids in ([good], bad + [foreign], [True], [], None):
        assert retry(ids).status_code == 409
    with repo.connection() as conn:
        conn.execute("UPDATE journal_configs SET enabled=0 WHERE id=?", (bad[0],))
        conn.execute(
            "INSERT INTO query_logs(owner_user_id,journal_config_id,journal,success,query_time) VALUES(?,?,'Recovered',1,datetime('now','+1 minute'))",
            (owner, bad[1]),
        )
    assert retry(bad).status_code == 409
    assert not repo.active_update_request(owner)
    assert retry(bad[2:]).status_code == 202
    duplicate = retry(bad[2:])
    assert duplicate.status_code == 200 and duplicate.json()["reused"] == len(bad[2:]) and not duplicate.json()["count"]
    queued = repo.active_update_request(owner)
    assert queued["source"] == "retry" and queued["payload"] == {
        "update_scope": "failed",
        "journal_config_ids": bad[2:],
    }
    assert (
        client.post(
            "/api/update", json={"update_scope": "failed", "journal_config_ids": [good]}, headers=headers
        ).status_code
        == 400
    )


def test_legacy_retry_uses_matching_logs_and_latest_is_per_kind(tmp_path):
    repo, _, _, app = build(tmp_path)
    owner = add_user(repo, "alice@example.test")
    config = repo.create_journal_config(
        owner, {"journal_name": "Journal", "journal_url": "https://example.test", "username": "a"}
    )
    summary = json.dumps(
        {
            "failed_journals": 1,
            "attempted_journals": 1,
            "failures": [{"code": "provider_login_failed", "journal_name": "Journal"}],
        }
    )
    with repo.connection() as conn:

        def run(kind):
            req = conn.execute(
                "INSERT INTO automation_run_requests(owner_user_id,kind,source,scheduled_for,status) VALUES(?,?,'manual',CURRENT_TIMESTAMP,'failed')",
                (owner, kind),
            ).lastrowid
            return conn.execute(
                "INSERT INTO automation_job_runs(owner_user_id,request_id,status,started_at,finished_at,summary_json) VALUES(?,?,'failed','2026-10-01 02:00:00','2026-10-01 02:01:00',?)",
                (owner, req, summary),
            ).lastrowid

        email = run("email")
        for _ in range(51):
            update = run("update")
    assert not repo.list_automation_runs(owner, latest=True)[0]["retry_targets"]
    with repo.connection() as conn:
        conn.execute(
            "INSERT INTO query_logs(owner_user_id,journal_config_id,journal,success,query_time) VALUES(?,?,'Journal',0,'2026-10-01 02:00:52')",
            (owner, config),
        )
    client = TestClient(app)
    html_login(client, "alice@example.test")
    latest = client.get("/api/automation/runs?latest=true").json()["runs"]
    assert [r["run_id"] for r in latest] == [update, email]
    assert latest[0]["retry_targets"] == [{"config_id": config, "name": "Journal"}]
    assert latest[1]["retry_targets"] == []
    assert len(client.get("/api/automation/runs").json()["runs"]) == 50
    with repo.connection() as conn:
        conn.execute(
            "INSERT INTO query_logs(owner_user_id,journal_config_id,journal,success,query_time) VALUES(?,?,'Journal',1,'2026-10-01 02:00:59')",
            (owner, config),
        )
    assert not repo.list_automation_runs(owner, latest=True)[0]["retry_targets"]


def test_selected_updates_overlap_and_public_queue(tmp_path):
    repo, _, _, app = build(tmp_path)
    alice = add_user(repo, "alice@example.test")
    bob = add_user(repo, "bob@example.test")

    def create(name, owner=alice):
        return repo.create_journal_config(
            owner,
            {
                "journal_name": name,
                "journal_url": "https://example.test",
                "username": "private-user",
                "credential_ref": "private-ref",
            },
        )

    a, b, c = [create(n) for n in "ABC"]
    foreign = create("A", bob)
    client = TestClient(app)
    html_login(client, "alice@example.test")
    headers = {"X-CSRF-Token": session_csrf(client)}

    def post(ids):
        return client.post("/api/update", json={"update_scope": "selected", "journal_config_ids": ids}, headers=headers)

    assert post([a, foreign]).status_code == 404 and not repo.active_update_request(alice)
    for ids in ([], [True], [a, 2**64], ["1"]):
        assert post(ids).status_code == 400
    assert post([a, b, b]).json()["added"] == 2
    more = post([b, c]).json()
    assert (more["added"], more["reused"]) == (1, 1)
    assert post([c]).status_code == 200
    assert client.post("/api/update", headers=headers).json()["reused"] == 3
    claim = repo.claim_next_run(alice, "worker")
    run = repo.start_claimed_run(alice, claim["id"], "worker", claim["claim_token"])
    repo.dispatch_journal(alice, claim["id"], claim["claim_token"], run)
    status = client.get("/api/update/status").json()
    assert status["running"] == 1 and status["queued"] == 2 and len(status["journals"]) == 3
    assert all(s not in str(status) for s in ("private-user", "private-ref", claim["claim_token"], "scopes"))
    assert claim["claim_token"] not in client.get("/api/automation/jobs").text
    assert not repo.active_update_request(bob)


@pytest.mark.parametrize("paused", [True, False])
def test_shortcut_joins_all_and_finishes_only_its_scope(tmp_path, paused):
    repo, _, _, app = build(tmp_path, shortcut_wait_seconds=0.04, shortcut_poll_seconds=0.01)
    owner = add_user(repo, "alice@example.test")
    a, b = [
        repo.create_journal_config(
            owner, {"journal_name": n, "journal_url": "https://example.test", "username": "sample"}
        )
        for n in ["A", "B"]
    ]
    repo.save_manuscript(
        owner,
        a,
        {
            "original_id": "a",
            "manuscript_id": "a",
            "title": "Starred paper",
            "status": "Revision",
            "recorded_at": "2025-01-01 01:00:00",
        },
    )
    repo.toggle_star(owner, "a")
    repo.create_api_token(owner, "synthetic-token", "test", ["starred:update", "starred:read"])
    rid = repo.enqueue_run(owner, "update", datetime.now(timezone.utc).isoformat())["request"]["id"]
    fresh = TestClient(app)
    pending = fresh.get("/update_starred?api=synthetic-token")
    continuation = BeautifulSoup(pending.text, "html.parser").select_one('a[href*="continue="]')["href"]
    assert fresh.get(continuation.replace("update_starred", "update_working")).status_code == 401
    token = repo.claim_next_run(owner, "worker")["claim_token"]
    run = repo.start_claimed_run(owner, rid, "worker", token)
    if paused:
        # Reconstruct an old batch; historical rows must remain readable after upgrade.
        with repo.connection(immediate=True) as conn:
            payload = repo._claimed_queue(conn, owner, rid, token)
            for row in payload["queue"]:
                row.update(state="paused", paused_until="2025-01-01T00:00:00+00:00")
            repo._save_queue(conn, owner, rid, payload)
        assert repo.dispatch_journal(owner, rid, token, run)[0] == "finished"
        result = fresh.get(continuation)
        assert result.status_code == 200 and "1 刊因账号暂停未查询" in result.text
        client = TestClient(app)
        html_login(client, "alice@example.test")
        status = client.get("/api/update/status").json()
        assert status["provider_limits"] == {"scholarone": 3, "editorial_manager": 3} and status["max_workers"] == 6
        assert status["scholarone_gap"] == 4
        assert status["paused_journals"] == 2 and status["attempted_journals"] == 0
        assert all(j["state"] == "paused" and j["paused_until"] for j in status["journals"])
        assert all(v not in str(status) for v in ("sample", token))
        return
    assert repo.dispatch_journal(owner, rid, token, run)[1]["id"] == a
    repo.checkpoint_journal(
        owner,
        rid,
        token,
        a,
        {"success": True, "manuscripts": [{"original_id": "a", "manuscript_id": "a", "title": "Starred paper"}]},
    )
    result = fresh.get(continuation)
    assert result.status_code == 200 and "已更新 1/1 个标星期刊" in result.text
    assert repo.active_update_request(owner)["queue"][-1]["journal_config_id"] == b
    assert "1/2" not in result.text


def test_changes_only_mail_button_consumes_only_sent_state(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from manuscript_desk.automation_runtime import AutomationRuntime

    repo, store, _, app = build(tmp_path)
    owner = add_user(repo, "demo@example.test")
    cfg = repo.create_journal_config(
        owner, dict(journal_name="Journal", journal_url="https://example.test", username="sample")
    )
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
    smtp = MagicMock()
    monkeypatch.setattr("manuscript_desk.automation_runtime.smtplib.SMTP_SSL", smtp)

    def snapshot(key, detail, n):
        repo.save_manuscript(
            owner,
            cfg,
            dict(
                original_id=key,
                manuscript_id=key,
                title="Sample",
                status="Under Review",
                detailed_status=detail,
                recorded_at=f"2026-01-0{n} 00:00:00",
            ),
        )

    for k in "AB":
        snapshot(k, "Review", 1)
        repo.acknowledge(owner, k)
    job = repo.save_automation_job(
        owner,
        dict(
            kind="email",
            name="Daily",
            cron_expression="30 6 * * *",
            payload=dict(manuscript_scope="working", delivery_policy="changes_only"),
            recipients=["demo@example.test"],
        ),
    )
    for k in "AB":
        snapshot(k, "Pending", 2)
    runtime = AutomationRuntime(repo, store, "http://testserver")
    with repo.connection() as conn:
        run = conn.execute(
            "INSERT INTO automation_job_runs(owner_user_id,job_id,status) VALUES(?,?,'running')", (owner, job)
        ).lastrowid
    assert runtime._run_email(owner, job, run)[1]["new_status_count"] == 2
    message = smtp.return_value.send_message.call_args.args[0]
    doc = BeautifulSoup(message.get_body(preferencelist=("html",)).get_content(), "html.parser")
    link = doc.find("a", string=lambda s: s and "标记为已读" in s)["href"]
    url, token = link.split("#token=")
    client = TestClient(app)
    page = client.get(url)
    assert page.status_code == 200 and token not in page.text
    js = BeautifulSoup(page.text, "html.parser").find("script")["src"]
    assert "/starred/email-ack/consume" in client.get(js).text
    snapshot("B", "Later", 3)
    result = client.post("/starred/email-ack/consume", json={"token": token})
    assert result.json() == {"acknowledged": 1, "skipped_newer": 1}
    assert repo.changed_status_ids(owner) == {"B"}
    assert client.post("/starred/email-ack/consume", json={"token": token}).status_code == 400
