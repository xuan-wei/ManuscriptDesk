import atexit
import html
import logging
import smtplib
import ssl
import threading
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import make_msgid
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from .browser_pool import PoolStopped
from .digest import digest_heading, format_transition
from .repository import Repository, SmtpUnavailableError
from .secrets_store import SecretStore
from .security import random_token, token_hash
from .tracking_service import TenantRunContext, TrackingService

logger = logging.getLogger(__name__)


def _automation_error_code(exc: Exception) -> str:
    if isinstance(exc, SmtpUnavailableError):
        return exc.error_code
    if str(exc) == "email_delivery_failed":
        return "email_delivery_failed"
    return "automation_failed"


@dataclass
class _Batch:
    owner: int
    request_id: int
    token: str
    run_id: int
    heartbeat_due: float


class AutomationRuntime:
    """One scheduler, one bounded browser pool, and a separate serial mail lane."""

    def __init__(self, repository: Repository, secret_store: SecretStore, public_base_url: str):
        self.repository = repository
        self.secret_store = secret_store
        self.public_base_url = public_base_url.rstrip("/")
        self.tracking = TrackingService(repository, secret_store)
        self.scheduler = BackgroundScheduler(timezone="UTC")
        self.worker_id = f"automation-{random_token(12)}"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        return bool(self.scheduler.running and self._thread and self._thread.is_alive() and not self._stop.is_set())

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self.tracking.restart()
            self._stop.clear()
            self._reload_jobs()
            self.scheduler.add_job(
                self._reload_jobs,
                "interval",
                seconds=60,
                id="reload-automation-jobs",
                replace_existing=True,
                max_instances=1,
            )
            self.scheduler.start()
            self._thread = threading.Thread(target=self._worker_loop, name="tenant-automation-worker", daemon=True)
            self._thread.start()
            atexit.register(self.stop)
            logger.info("tenant automation runtime started")

    def stop(self) -> None:
        self._stop.set()
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        self.tracking.close()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=10)
        if not thread or not thread.is_alive():
            self._thread = None

    def _reload_jobs(self) -> None:
        expected = {"reload-automation-jobs"}
        with self.repository.connection() as conn:
            rows = conn.execute(
                "SELECT id,owner_user_id,kind,cron_expression,timezone FROM automation_jobs WHERE enabled=1"
            ).fetchall()
        for row in rows:
            scheduler_id = f"tenant-{row['owner_user_id']}-job-{row['id']}"
            expected.add(scheduler_id)
            try:
                trigger = CronTrigger.from_crontab(row["cron_expression"], timezone=row["timezone"])
                self.scheduler.add_job(
                    self._enqueue_scheduled,
                    trigger,
                    id=scheduler_id,
                    args=[row["owner_user_id"], row["id"], row["kind"]],
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=900,
                )
            except Exception:
                logger.error("invalid automation schedule owner=%s job=%s", row["owner_user_id"], row["id"])
        for job in self.scheduler.get_jobs():
            if job.id.startswith("tenant-") and job.id not in expected:
                self.scheduler.remove_job(job.id)

    def _enqueue_scheduled(self, owner_user_id: int, job_id: int, kind: str) -> None:
        scheduled_for = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        try:
            enqueue = self.repository.enqueue_run(owner_user_id, kind, scheduled_for, source="schedule", job_id=job_id)
            if not enqueue["created"]:
                logger.info("automation request already active owner=%s job=%s", owner_user_id, job_id)
        except Exception:
            logger.exception("failed to enqueue owner=%s job=%s", owner_user_id, job_id)

    def _due_requests(self):
        now = datetime.now(timezone.utc).isoformat()
        with self.repository.connection() as conn:
            return conn.execute(
                """SELECT id,owner_user_id,kind FROM automation_run_requests
                WHERE scheduled_for<=? AND (status='queued' OR
                (status IN ('claimed','running') AND lease_expires_at<=?))
                AND NOT EXISTS (
                    SELECT 1 FROM automation_run_requests AS live
                    WHERE live.owner_user_id=automation_run_requests.owner_user_id
                    AND live.status IN ('claimed','running') AND live.lease_expires_at>?
                )
                AND (kind!='email' OR NOT EXISTS (
                    SELECT 1 FROM automation_run_requests AS updating
                    WHERE updating.owner_user_id=automation_run_requests.owner_user_id
                    AND updating.kind='update' AND updating.status IN ('queued','claimed','running')
                    AND updating.scheduled_for<=?
                ))
                ORDER BY scheduled_for,id""",
                (now, now, now, now),
            ).fetchall()

    def _claim(self, row):
        owner = row["owner_user_id"]
        claimed = self.repository.claim_next_run(
            owner, self.worker_id, lease_seconds=90 if row["kind"] == "update" else 7200, request_id=row["id"]
        )
        if not claimed:
            return None
        try:
            run_id = self.repository.start_claimed_run(owner, claimed["id"], self.worker_id, claimed["claim_token"])
        except Exception:
            self.repository.fail_run_request(
                owner, claimed["id"], {"error": "automation_failed"}, claim_token=claimed["claim_token"]
            )
            raise
        return _Batch(owner, claimed["id"], claimed["claim_token"], run_id, time.monotonic() + 20), claimed["job_id"]

    def _deliver(self, batch, job_id):
        try:
            status, summary = self._run_email(batch.owner, job_id, batch.run_id)
        except Exception as exc:
            status, summary = "failed", {"error": _automation_error_code(exc)}
        self.repository.finish_run(batch.owner, batch.run_id, status, summary, claim_token=batch.token)

    def _query(self, batch, config):
        context = TenantRunContext(batch.owner, batch.owner, batch.request_id, batch.run_id)
        try:
            result = self.tracking._track_one(context, config, True)
        except PoolStopped:
            # Do not turn a service shutdown into a failed query or a terminal checkpoint.
            if self._stop.is_set():
                return
            raise
        except Exception:
            result = {"success": False, "error_code": "tracking_failed"}
        self.repository.checkpoint_journal(batch.owner, batch.request_id, batch.token, config["id"], result)

    def _worker_loop(self):
        limit = self.tracking.max_workers
        batches = deque()
        pending = {}
        providers = {}
        engines = {}
        mail = None
        with (
            ThreadPoolExecutor(max_workers=limit, thread_name_prefix="journal") as pool,
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="mail") as mail_pool,
        ):
            while not self._stop.is_set():
                try:
                    completed = []
                    for future in list(pending):
                        if future.done():
                            batch = pending.pop(future)
                            providers.pop(future, None)
                            engines.pop(future, None)
                            if future is mail:
                                mail = None
                            try:
                                future.result()
                                if batch in batches and batch not in completed:
                                    completed.append(batch)
                            except Exception as exc:
                                # Stop renewing a broken claim. A new generation recovers
                                # only the uncommitted journals after lease expiry.
                                logger.error(
                                    "automation checkpoint failed owner=%s request=%s type=%s",
                                    batch.owner,
                                    batch.request_id,
                                    type(exc).__name__,
                                )
                                if batch in batches:
                                    batches.remove(batch)
                    busy = {b.owner for b in batches} | {b.owner for b in pending.values()}
                    for row in self._due_requests():
                        owner = row["owner_user_id"]
                        if owner in busy:
                            continue
                        busy.add(owner)
                        if row["kind"] == "email" and mail is not None:
                            continue
                        if row["kind"] == "update" and len(batches) >= limit:
                            continue
                        claim = self._claim(row)
                        if claim:
                            batch, job_id = claim
                            if row["kind"] == "email":
                                mail = mail_pool.submit(self._deliver, batch, job_id)
                                pending[mail] = batch
                            else:
                                batches.append(batch)
                    for batch in list(batches):
                        if time.monotonic() >= batch.heartbeat_due:
                            if not self.repository.heartbeat_run_claim(
                                batch.owner, batch.request_id, self.worker_id, batch.token, lease_seconds=90
                            ):
                                batches.remove(batch)
                            batch.heartbeat_due = time.monotonic() + 20
                    # Seal just-completed batches before another owner fills the last slot.
                    for batch in completed:
                        if batch in batches and batch not in pending.values():
                            try:
                                state, _ = self.repository.dispatch_journal(
                                    batch.owner, batch.request_id, batch.token, batch.run_id, reserve=False
                                )
                            except LookupError:
                                state = "lost"
                            if state != "waiting":
                                batches.remove(batch)
                    # Only reserve when a browser slot is free. Rotate after each
                    # dispatch, and poll even when no existing browser has finished.
                    remaining = len(batches)
                    while remaining and not self._stop.is_set():
                        capacity = len(pending) - int(mail is not None) < limit
                        batch = batches[0]
                        if not capacity:
                            break
                        try:
                            # Decide eligibility before marking a journal running. A busy
                            # ScholarOne lane must not hide a later available EM journal.
                            counts = Counter(providers.values())
                            engine_counts = Counter(engines.values())
                            own = Counter(name for job, name in providers.items() if pending[job].owner == batch.owner)
                            action, config = self.repository.dispatch_journal(
                                batch.owner,
                                batch.request_id,
                                batch.token,
                                batch.run_id,
                                ceiling=limit,
                                admission=lambda name, rule, engine: self.tracking.pacing.available(
                                    batch.owner,
                                    name,
                                    rule,
                                    counts[name],
                                    sum(own.values()),
                                    own[name],
                                    engine,
                                    engine_counts[engine],
                                    len(providers),
                                ),
                            )
                        except LookupError:
                            action = "lost"
                        batches.popleft()
                        remaining -= 1
                        if action == "dispatch":
                            future = pool.submit(self._query, batch, config)
                            pending[future] = batch
                            providers[future] = config["provider"]
                            engines[future] = config["effective_engine"]
                            self.tracking.pacing.dispatched(config["provider"])
                            remaining = len(batches)
                        if action in ("dispatch", "waiting"):
                            batches.append(batch)
                except Exception as exc:
                    logger.error("automation dispatcher error type=%s", type(exc).__name__)
                if pending:
                    wait(pending, timeout=0.4, return_when=FIRST_COMPLETED)
                else:
                    self._stop.wait(0.4)

    def _run_email(self, owner: int, job_id: int | None, run_id: int) -> tuple[str, dict]:
        if job_id is None:
            raise ValueError("email run requires a job")
        job = self.repository.get_automation_job(owner, job_id)
        if not job or job["kind"] != "email":
            raise LookupError("email job not found")
        recipients = job.get("recipients") or []
        if not recipients:
            raise RuntimeError("email recipients are not configured")
        payload = job.get("payload") or {}
        scope = payload.get("manuscript_scope", "all")
        items = self.repository.email_items(owner, scope)
        if payload.get("delivery_policy") == "changes_only":
            items = self.repository.digest_changes(owner, job_id, items)
            new_items = items
        else:
            unread_ids = self.repository.unread_status_ids(owner, items)
            new_items = [item for item in items if item["original_id"] in unread_ids]
        if not items:
            return "no_changes", {"item_count": 0}

        transitions = self.repository.digest_transitions(owner, new_items)
        zone = ZoneInfo(job["timezone"])
        smtp = self.repository.resolve_automation_smtp(owner)
        raw_ack = random_token() if new_items else None
        expires_at = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat() if raw_ack else None
        message_id = make_msgid(domain="manuscript-desk.local")
        delivery_id = self.repository.create_email_delivery(
            owner,
            job_id,
            new_items,
            message_id,
            token_hash(raw_ack) if raw_ack else None,
            expires_at,
            run_id,
        )
        try:
            self._send_digest(smtp, recipients, items, new_items, raw_ack, message_id, transitions, zone)
        except Exception as exc:
            self.repository.mark_email_delivery(owner, delivery_id, "failed")
            logger.error(
                "email delivery failed owner=%s job=%s source=%s type=%s",
                owner,
                job_id,
                smtp.get("smtp_source"),
                type(exc).__name__,
            )
            raise RuntimeError("email_delivery_failed") from exc
        self.repository.mark_email_delivery(owner, delivery_id, "sent")
        with self.repository.connection(immediate=True) as conn:
            self.repository.save_digest_state(conn, owner, job_id, items)
        return "success", {
            "item_count": len(items),
            "new_status_count": len(new_items),
            "recipient_count": len(recipients),
        }

    @staticmethod
    def _status_color(status: str) -> tuple[str, str]:
        normalized = (status or "").casefold()
        if "accept" in normalized:
            return "#166534", "#dcfce7"
        if "reject" in normalized or normalized == "submission transferred":
            return "#991b1b", "#fee2e2"
        if "revision" in normalized or "revise" in normalized:
            return "#92400e", "#fef3c7"
        return "#4338ca", "#e0e7ff"

    def _send_digest(
        self,
        config: dict,
        recipients: list[str],
        items: list[dict],
        new_items: list[dict],
        ack_token: str | None,
        message_id: str,
        transitions: dict,
        zone: ZoneInfo,
    ) -> None:
        password = self.secret_store.read(config["credential_ref"])
        message = EmailMessage()
        subject, intro = digest_heading(len(items), len(new_items))
        message["Subject"] = f"Manuscript Desk · {subject}"
        message["From"] = (
            f"{config['sender_name']} <{config['sender_address']}>"
            if config.get("sender_name")
            else config["sender_address"]
        )
        message["To"] = ", ".join(recipients)
        message["Message-ID"] = message_id

        new_ids = {item["original_id"] for item in new_items}
        lines = ["Manuscript Desk 稿件状态摘要", intro, ""]
        status_blocks = {}
        for item in items:
            key = item["original_id"]
            marker = "[新状态] " if key in new_ids else ""
            status_lines, status_blocks[key] = format_transition(
                item,
                transitions.get(key, {}),
                zone,
                self._status_color(item.get("detailed_status") or item.get("status")),
            )
            lines.extend(
                [
                    f"{marker}{item.get('title') or item.get('manuscript_id') or key}",
                    f"期刊：{item.get('journal', '')}",
                    f"稿件编号：{item.get('manuscript_id') or key}",
                    *status_lines,
                    "",
                ]
            )
        if ack_token:
            lines.extend(
                [
                    "邮件中有未读新状态。点击以下链接，将这些新状态标记为已读：",
                    f"{self.public_base_url}/starred/email-ack#token={ack_token}",
                    "链接有效期为一周，且只能使用一次。",
                ]
            )
        message.set_content("\n".join(lines))

        cards = []
        for item in items:
            is_new = item["original_id"] in new_ids
            new_badge = (
                '<span style="display:inline-block;margin-left:8px;padding:3px 8px;'
                "border-radius:999px;background:#7c3aed;color:#ffffff;font-size:12px;"
                'font-weight:700;vertical-align:middle;">新状态</span>'
                if is_new
                else ""
            )
            cards.append(f"""
              <tr><td style="padding:0 0 12px;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0"
                       style="border:1px solid {"#c4b5fd" if is_new else "#e7e1d7"};border-radius:14px;background:{"#faf8ff" if is_new else "#ffffff"};">
                  <tr><td style="padding:18px 20px;">
                    <div style="font-size:16px;line-height:1.45;font-weight:700;color:#292524;">
                      {html.escape(str(item.get("title") or item.get("manuscript_id") or item["original_id"]))}{new_badge}
                    </div>
                    <div style="margin-top:9px;font-size:13px;line-height:1.6;color:#78716c;">
                      {html.escape(str(item.get("journal") or ""))}<br>
                      {html.escape(str(item.get("manuscript_id") or item["original_id"]))}
                    </div>
                    <div style="margin-top:13px;font-size:14px;line-height:1.6;">
                      {status_blocks[item["original_id"]]}
                    </div>
                  </td></tr>
                </table>
              </td></tr>""")

        ack_block = ""
        if ack_token:
            ack_url = f"{self.public_base_url}/starred/email-ack#token={ack_token}"
            ack_block = f"""
              <tr><td style="padding:8px 28px 30px;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0"
                       style="border-radius:14px;background:#f2efff;">
                  <tr><td style="padding:22px;text-align:center;">
                    <div style="font-size:15px;line-height:1.7;color:#4c4668;">
                      邮件中有 <strong>{len(new_items)}</strong> 篇稿件出现未读新状态。<br>
                      点击下方按钮，将这些新状态标记为已读。
                    </div>
                    <div style="margin-top:18px;">
                      <a href="{html.escape(ack_url, quote=True)}"
                         style="display:inline-block;padding:12px 22px;border-radius:10px;background:#5d4fc4;color:#ffffff;text-decoration:none;font-size:15px;font-weight:700;">
                        标记为已读
                      </a>
                    </div>
                    <div style="margin-top:13px;font-size:12px;line-height:1.6;color:#78716c;">
                      链接有效期为一周，且只能使用一次。若稿件状态之后再次变化，新状态不会被误标记为已读。
                    </div>
                  </td></tr>
                </table>
              </td></tr>"""

        html_body = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f5f1e8;color:#292524;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',Arial,sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f5f1e8;">
    <tr><td align="center" style="padding:28px 12px;">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:680px;background:#fffdf8;border:1px solid #e7e1d7;border-radius:20px;overflow:hidden;">
        <tr><td style="padding:30px 28px 22px;background:#352d63;color:#ffffff;">
          <div style="font-size:12px;font-weight:800;letter-spacing:.14em;color:#d8d1ff;">MANUSCRIPT DESK</div>
          <div style="margin-top:8px;font-size:26px;line-height:1.25;font-weight:800;">稿件状态摘要</div>
          <div style="margin-top:10px;font-size:14px;line-height:1.7;color:#eeeaff;">
            {html.escape(intro)}
          </div>
        </td></tr>
        <tr><td style="padding:24px 28px 12px;">
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0">{"".join(cards)}</table>
        </td></tr>
        {ack_block}
        <tr><td style="padding:18px 28px 24px;border-top:1px solid #ebe5da;font-size:12px;line-height:1.7;color:#8a8175;text-align:center;">
          此邮件由 Manuscript Desk 自动发送。
        </td></tr>
      </table>
    </td></tr>
  </table>
</body></html>"""
        message.add_alternative(html_body, subtype="html")
        context = ssl.create_default_context()
        if config["security_mode"] == "ssl":
            client = smtplib.SMTP_SSL(config["host"], int(config["port"]), timeout=20, context=context)
        else:
            client = smtplib.SMTP(config["host"], int(config["port"]), timeout=20)
        try:
            if config["security_mode"] == "starttls":
                client.ehlo()
                client.starttls(context=context)
                client.ehlo()
            if config.get("username"):
                client.login(config["username"], password)
            client.send_message(message, to_addrs=recipients)
        finally:
            try:
                client.quit()
            except Exception:
                client.close()
