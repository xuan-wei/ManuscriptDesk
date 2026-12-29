from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from manuscript_desk.automation_runtime import AutomationRuntime
from manuscript_desk.digest import format_transition
from test_tracking_automation import RecordingSMTP, config, setup


def test_changes_only_mail_shows_last_distinct_status_and_editor(monkeypatch, tmp_path):
    repo, store, owner, other = setup(tmp_path)
    journal = config(repo, store, owner, "Example")
    alternate = config(repo, store, owner, "Alternate")
    foreign = config(repo, store, other, "Foreign")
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
    runtime = AutomationRuntime(repo, store, "https://example.test")
    monkeypatch.setattr(RecordingSMTP, "messages", [])
    monkeypatch.setattr("manuscript_desk.automation_runtime.smtplib.SMTP_SSL", RecordingSMTP)

    def snapshot(day, detail, name, account=owner, jid=journal):
        repo.save_manuscript(
            account,
            jid,
            dict(
                original_id="EX",
                manuscript_id="EX",
                status="Under Review",
                detailed_status=detail,
                editor=name,
                status_text=f"SE: {name}\nEIC: Not for email\n{detail}",
                recorded_at=f"2026-01-{day:02d} 22:04:00",
            ),
        )

    snapshot(1, "Awaiting SE Assignment", "Not Assigned")
    repo.acknowledge(owner, "EX")
    job = repo.save_automation_job(
        owner,
        dict(
            kind="email",
            name="Digest",
            cron_expression="30 6 * * *",
            timezone="Asia/Shanghai",
            payload=dict(manuscript_scope="working", delivery_policy="changes_only"),
            recipients=["demo@example.test"],
        ),
    )

    def send():
        with repo.connection() as conn:
            run = conn.execute(
                "INSERT INTO automation_job_runs(owner_user_id,job_id,status) VALUES(?,?,'running')", (owner, job)
            ).lastrowid
        return runtime._run_email(owner, job, run)

    snapshot(2, "Awaiting SE Assignment", "Not Assigned")
    snapshot(3, "Foreign state", "Other", other, foreign)
    snapshot(4, "Wrong journal", "Another", owner, alternate)
    snapshot(5, "Awaiting AE Assignment", "A <B> & C")
    snapshot(6, "Awaiting AE Assignment", "A <B> & C")
    assert send()[0] == "success"
    message = RecordingSMTP.messages[0]
    assert message["Subject"] == "Manuscript Desk · 1 篇稿件有新状态"
    plain = message.get_body(preferencelist=("plain",)).get_content()
    html = message.get_body(preferencelist=("html",)).get_content()
    assert "A &lt;B&gt; &amp; C" in html
    for body in (plain, BeautifulSoup(html, "html.parser").get_text()):
        assert body.index("Awaiting SE Assignment") < body.index("Awaiting AE Assignment")
        assert "SE：未分配 → A <B> & C" in body and "首次发现当前状态：2026-01-06 06:04（Asia/Shanghai）" in body
        assert all(s not in body for s in ("Foreign state", "Wrong journal", "Not for email", "1/1"))
        assert "标记为已读" in body
    snapshot(7, "Awaiting AE Assignment", "Replacement")
    assert send()[0] == "no_changes" and len(RecordingSMTP.messages) == 1
    snapshot(8, "Awaiting SE Assignment", "Other editor")
    items = repo.email_items(owner)
    snapshot(9, "Later", "Late")
    state = repo.digest_transitions(owner, items)["EX"]
    assert state["previous"]["editor"] == "Replacement" and state["observed"] == "2026-01-08 22:04:00"


def test_digest_handles_missing_editor_and_revision_without_guessing_roles():
    prior = dict(manuscript_id="EX", detailed_status="Major Revision", editor="Example", status_text="DE: Example")
    current = dict(manuscript_id="EX.R1", detailed_status="Awaiting Reviewer Assignment", editor="")

    def render(change):
        return format_transition(current, change, ZoneInfo("UTC"), ("#111", "#fff"))[0]

    assert render({}) == ["当前状态：Awaiting Reviewer Assignment"]
    lines = render({"previous": prior})
    assert "上一状态：Major Revision（EX）" in lines and "上一状态的DE：Example（当前未显示）" in lines
    current["editor"] = "Demo"
    assert "负责编辑：Demo" in render({})
    current["status_text"] = "DE: Demo"
    assert "DE：Example → Demo" in render({"previous": prior})
    assert "DE：Demo" in render({"previous": current})
