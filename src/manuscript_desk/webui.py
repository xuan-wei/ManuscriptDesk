"""HTML/UI and owner-scoped application routes for the multi-tenant Manuscript Desk.

This module turns the JSON account/auth core in :mod:`manuscript_desk.web` into a
full, runnable FastAPI/Jinja application:

* mounts the overlay + legacy Jinja templates and static assets,
* serves session-based HTML pages (login/register/recovery/profile/admin/config
  /automation/manuscripts) with CSRF-protected forms,
* wires tenant-scoped manuscript, journal-config and automation APIs so every
  read and write is bound to the authenticated owner,
* exposes a manual update enqueue/status surface (a real queue worker runs
  separately), and
* authenticates the public scoped-token API while failing closed on the legacy
  Shortcut "renew" webview that requires a live scraper worker.

Nothing here can be reached without an authenticated session except the auth
pages themselves and the scoped-token public API.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import ChoiceLoader, FileSystemLoader

from . import update_queue
from .accounts import AccountService, InvitationConflict
from .automation_summaries import STAGE_LABELS, safe_stage
from .browser_engines import ENGINES, MAX_GAP, MAX_PARALLEL, PROVIDERS, validate_choice
from .captcha import CaptchaService
from .provider_origins import get_provider_origin, normalize_provider_url, safe_provider_login_url
from .repository import Repository, journal_tags
from .schema import assert_schema
from .security import (
    csrf_token,
    hash_password,
    normalize_email,
    normalize_username,
    random_token,
    token_hash,
    verify_csrf,
    verify_password,
)
from .timezones import DEFAULT_TIMEZONE, profile_timezone_choices, validate_timezone
from .tracking_service import _configured_max_workers

SESSION_COOKIE = "session_token"
ANON_CSRF_COOKIE = "anon_csrf"
PENDING_EMAIL_COOKIE = "pending_email_change"
SYSTEM_SECRET_UUID = "0"  # SecretStore accepts hex/dash identifiers; system scope uses "0".
TOKEN_SCOPES = {"starred:read", "starred:update", "working:read", "working:update"}
logger = logging.getLogger(__name__)


def _smtp_test_error_code(exc: Exception) -> str:
    name = type(exc).__name__.casefold()
    if "auth" in name:
        return "smtp_authentication_failed"
    if "ssl" in name or "tls" in name:
        return "smtp_tls_failed"
    if "connect" in name or "timeout" in name or "gaierror" in name:
        return "smtp_connection_failed"
    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return "smtp_secret_unavailable"
    return "smtp_delivery_failed"


def normalize_shortcut_base_url(value: object) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > 2048 or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise ValueError("invalid shortcut base URL")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid shortcut base URL") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("invalid shortcut base URL")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("invalid shortcut base URL")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("invalid shortcut base URL")
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, path, "", ""))


def tag_choices(journals):
    return sorted({tag for journal in journals for tag in journal["tags"]}, key=lambda tag: (tag.casefold(), tag))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_UPDATE_MESSAGES = {
    "no_enabled_journals": "尚未启用期刊配置，请先在期刊配置页面添加或启用期刊。",
    "no_enabled_journal": "该期刊当前未启用，请先在期刊配置页面启用后再更新。",
    "browser_start_failed": "自动化浏览器无法启动，请联系管理员检查运行环境。",
    "browser_tab_crashed": "期刊页面的浏览器会话崩溃，请稍后再试。",
    "browser_timeout": "期刊页面响应超时，请稍后重试。",
    "credentials_unavailable": "该期刊的登录凭据不可用，请检查期刊配置。",
    "provider_login_failed": "未能确认期刊登录，请查看运行日志。",
    "provider_paused": "该轮因账号暂停未查询，可手动重试。",
    "provider_unavailable": "期刊系统当前不可用，请稍后重试。",
    "unsafe_provider_redirect": "期刊页面跳转到了不受信任的地址，本次更新已停止。",
    "empty_result_anomaly": "期刊返回了异常的空结果，原有稿件数据已保留。",
    "tracking_failed": "期刊数据更新失败，请稍后重试或联系管理员。",
    "persistence_conflict": "期刊数据保存冲突，本次更新未保存，原有数据已保留。",
    "automation_failed": "后台更新任务失败，请稍后重试或联系管理员。",
}


_LOGIN_MESSAGES = {
    "provider_login_rejected": "期刊系统拒绝登录，请检查账号密码。",
    "provider_login_verification": "登录遇到验证或访问限制，请到期刊网站确认。",
    "provider_rate_limited": "期刊网站限制请求频率（HTTP 429），请稍后重试。",
    "provider_entry_denied": "打开期刊入口时被拒绝（HTTP 403），未提交登录表单。",
    "provider_login_denied": "登录过程中收到 HTTP 403，已停止尝试，请到期刊网站确认。",
    "provider_access_denied": "期刊网站拒绝访问（HTTP 403），请到网站确认。",
    "provider_login_page_unavailable": "期刊登录页面暂时不可用。",
    "provider_login_form_timeout": "等待或操作登录表单超时，未确认是否已提交。",
    "provider_login_response_timeout": "等待期刊登录结果超时。",
    "provider_author_dashboard_unavailable": "期刊作者工作台暂时不可用。",
}


def _parse_utc(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _update_status_view(request_item: dict | None, last_db_update: str | None = None) -> dict:
    now = datetime.now(timezone.utc)
    if not request_item:
        return {
            "active": False,
            "phase": "idle",
            "outcome": None,
            "request_id": None,
            "started_at": None,
            "finished_at": None,
            "server_time": now.isoformat(),
            "elapsed_seconds": 0,
            "total_manuscripts": 0,
            "attempted_journals": 0,
            "successful_journals": 0,
            "failed_journals": 0,
            "error_code": None,
            "message": "",
            "last_db_update": last_db_update,
        }
    status = str(request_item.get("status") or "")
    summary = request_item.get("summary") or {}
    result = str(request_item.get("result") or summary.get("result") or "") or None
    active = status in {"queued", "claimed", "running"}
    phase = status if active or status in {"failed", "cancelled"} else "finished"
    if status == "finished" and result == "failed":
        phase = "failed"
    error_code = str(summary.get("error_code") or summary.get("error") or "").strip() or None
    if error_code not in _UPDATE_MESSAGES:
        error_code = "tracking_failed" if phase == "failed" else None
    started = _parse_utc(request_item.get("started_at"))
    finished = _parse_utc(request_item.get("finished_at"))
    base = started or _parse_utc(request_item.get("updated_at")) or _parse_utc(request_item.get("created_at"))
    end = finished or now
    elapsed = max(0, int((end - base).total_seconds())) if base else 0
    if phase == "queued":
        message = "更新已排队，等待后台任务处理。"
    elif phase == "claimed":
        message = "后台任务已领取，正在启动浏览器。"
    elif phase == "running":
        message = "正在抓取期刊数据。"
    elif phase == "cancelled":
        message = "更新已取消。"
    elif phase == "failed":
        message = _UPDATE_MESSAGES.get(error_code, _UPDATE_MESSAGES["tracking_failed"])
        failures = summary.get("failures") or []
        if len(failures) == 1:
            message = _LOGIN_MESSAGES.get(failures[0].get("diagnostic_code"), message)
            if stage := safe_stage(failures[0].get("failure_stage")):
                message = f"{STAGE_LABELS[stage]}：{message}"
            if failures[0].get("retry_count") == 1:
                message += "已自动重试 1 次。"
    elif result == "success":
        message = f"更新完成，找到 {int(summary.get('total_manuscripts') or 0)} 篇稿件。"
    elif result == "partial":
        message = "更新部分完成。"
        failures = summary.get("failures") or []
        if summary.get("attempted_journals") == 1 and failures and failures[0].get("primary_saved"):
            failure = failures[0]
            stage = safe_stage(failure.get("failure_stage"))
            reason = _LOGIN_MESSAGES.get(failure.get("diagnostic_code"), _UPDATE_MESSAGES.get(error_code, "更新失败。"))
            message = f"查询不完整，已保存主作者稿件 {failure['primary_saved']} 篇。{STAGE_LABELS.get(stage, '查询')}：{reason}"
            if failure.get("retry_count") == 1:
                message += "已自动重试 1 次。"
    elif result == "no_changes":
        message = "更新完成，未发现新的稿件数据。"
    else:
        message = "更新已结束。"
    paused = int(summary.get("paused_journals") or 0)
    if not active and paused and (result == "partial" or error_code != "provider_paused"):
        message += f" 另有 {paused} 刊因同一账号暂停，本轮未查询。"
    return {
        "paused_journals": paused,
        "active": active,
        "phase": phase,
        "outcome": result,
        "request_id": request_item.get("id"),
        "started_at": request_item.get("started_at"),
        "finished_at": request_item.get("finished_at"),
        "server_time": now.isoformat(),
        "elapsed_seconds": elapsed,
        "total_manuscripts": int(summary.get("total_manuscripts") or 0),
        "attempted_journals": int(summary.get("attempted_journals") or 0),
        "successful_journals": int(summary.get("successful_journals") or 0),
        "failed_journals": int(summary.get("failed_journals") or 0),
        "error_code": error_code,
        "message": message,
        "last_db_update": last_db_update,
    }


def _time_ago(value: str | None, *, subday: bool = False) -> str:
    """Keep date-only status ages in days; show finer ages for successful checks."""
    if not value:
        return ""
    text = str(value).strip()
    parsed = None
    for candidate in (text, text.replace(" ", "T", 1)):
        try:
            parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
            break
        except ValueError:
            continue
    if parsed is None:
        for fmt in (
            "%d-%b-%Y",
            "%d-%b-%y",
            "%Y-%m-%d",
            "%b %d, %Y",
            "%B %d, %Y",
        ):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    seconds = max(0, int((datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds()))
    if subday and seconds < 86400:
        if seconds < 60:
            return "just now"
        count, unit = (seconds // 60, "minute") if seconds < 3600 else (seconds // 3600, "hour")
        return f"{count} {unit}{'s' if count != 1 else ''} ago"
    days = seconds // 86400
    if days == 0:
        return "today"
    if days == 1:
        return "1 day ago"
    return f"{days} days ago"


# ---------------------------------------------------------------------------
# Cron preview (used by the automation editor). Standard 5-field cron, evaluated
# in the job timezone. Day-of-month and day-of-week are ANDed which is adequate
# for a "next N runs" preview.
# ---------------------------------------------------------------------------


def _cron_field(expr: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in str(expr).split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, raw_step = part.split("/", 1)
            step = int(raw_step)
            if step <= 0:
                raise ValueError("invalid cron step")
        if part in ("*", ""):
            start, end = low, high
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = end = int(part)
        for value in range(start, end + 1, step):
            if low <= value <= high:
                values.add(value)
    if not values:
        raise ValueError("empty cron field")
    return values


def _cron_next_datetimes(expression: str, tz_name: str, count: int = 5) -> list[datetime]:
    fields = str(expression).split()
    if len(fields) != 5:
        raise ValueError("cron expression must have 5 fields")
    minutes = _cron_field(fields[0], 0, 59)
    hours = _cron_field(fields[1], 0, 23)
    doms = _cron_field(fields[2], 1, 31)
    months = _cron_field(fields[3], 1, 12)
    dows = _cron_field(fields[4], 0, 6)
    timezone_name = validate_timezone(tz_name)
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(timezone_name)
    cursor = datetime.now(zone).replace(second=0, microsecond=0) + timedelta(minutes=1)
    runs: list[datetime] = []
    guard = 0
    while len(runs) < count and guard < 527040:  # ~1 year of minutes
        guard += 1
        if (
            cursor.minute in minutes
            and cursor.hour in hours
            and cursor.month in months
            and cursor.day in doms
            and (cursor.weekday() + 1) % 7 in dows
        ):
            runs.append(cursor)
        cursor += timedelta(minutes=1)
    return runs


def cron_next_runs(expression: str, tz_name: str, count: int = 5) -> list[str]:
    return [item.strftime("%Y-%m-%d %H:%M") for item in _cron_next_datetimes(expression, tz_name, count)]


def _is_nav_active(request: Request, target: str) -> bool:
    path = request.url.path
    view = request.query_params.get("view", "")
    if target == "manuscripts":
        return path == "/" and view == "all"
    if target in {"starred", "changed", "hidden"}:
        return path == "/" and view == target
    if target == "ongoing":
        return path == "/" and view in {"", "ongoing"}
    return path == target


def install_ui(
    app: FastAPI,
    *,
    repository: Repository,
    accounts: AccountService,
    captcha: CaptchaService,
    account_mailer: Any | None,
    secret_store: Any | None,
    cookie_secure: bool,
    public_base_url: str,
    overlay_dir: Path,
    legacy_template_dir: Path,
    app_static_dir: Path | None,
    tracking_service: Any | None = None,
    shortcut_continuation_key: bytes | None = None,
    shortcut_wait_seconds: float = 110.0,
    shortcut_poll_seconds: float = 0.5,
    shortcut_continuation_ttl_seconds: int = 10800,
) -> None:
    overlay_templates = overlay_dir / "templates"
    overlay_static = overlay_dir / "static"
    ui_static = overlay_static / "ui"

    templates = Jinja2Templates(directory=str(overlay_templates))
    loaders = [FileSystemLoader(str(overlay_templates))]
    if legacy_template_dir.exists():
        loaders.append(FileSystemLoader(str(legacy_template_dir)))
    templates.env.loader = ChoiceLoader(loaders)
    templates.env.globals["is_nav_active"] = _is_nav_active
    templates.env.globals["engine_names"] = ENGINES
    templates.env.globals["app_name"] = "Manuscript Desk"

    # Static mounts. Overlay UI + automation assets; legacy /static kept for the
    # image's bundled assets when present.
    if ui_static.exists():
        app.mount("/static/ui", StaticFiles(directory=str(ui_static)), name="ui-static")
    if overlay_static.exists():
        app.mount("/static/automation", StaticFiles(directory=str(overlay_static)), name="automation-static")
    if app_static_dir and app_static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(app_static_dir)), name="legacy-static")

    # ------------------------------------------------------------------ helpers
    def get_session(request: Request) -> dict | None:
        raw = request.cookies.get(SESSION_COOKIE, "")
        session = repository.get_active_session(raw) if raw else None
        if session:
            request.state.session_token = raw
        return session

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def session_csrf(request: Request, session: dict) -> str:
        return csrf_token(request.state.session_token, session["csrf_secret"])

    def form_csrf_ok(request: Request, session: dict | None, form) -> bool:
        presented = str(form.get("csrf_token") or "")
        if session:
            return verify_csrf(request.state.session_token, session["csrf_secret"], presented)
        cookie = request.cookies.get(ANON_CSRF_COOKIE, "")
        return bool(cookie) and bool(presented) and hmac.compare_digest(cookie, presented)

    def header_csrf_ok(request: Request, session: dict) -> bool:
        presented = request.headers.get("X-CSRF-Token") or request.headers.get("X-Automation-CSRF") or ""
        return verify_csrf(request.state.session_token, session["csrf_secret"], presented)

    def redirect(location: str, status: int = 303) -> RedirectResponse:
        return RedirectResponse(location, status_code=status)

    def api_guard(request: Request, *, write: bool = False):
        """Return (session, error_response). error_response is None when allowed."""
        session = get_session(request)
        if not session:
            return None, JSONResponse({"detail": "authentication required"}, status_code=401)
        if write and not header_csrf_ok(request, session):
            return None, JSONResponse({"detail": "invalid csrf token"}, status_code=403)
        return session, None

    def render(template: str, request: Request, session: dict, *, status_code: int = 200, **ctx) -> HTMLResponse:
        user = repository.get_user(session["user_id"]) or {}
        context = {
            "request": request,
            "current_user": user,
            "csrf_token": session_csrf(request, session),
        }
        if not session["is_admin"] and "nav_changed_count" not in ctx:
            context["nav_changed_count"] = repository.visible_changed_count(session["user_id"])
        context.update(ctx)
        return templates.TemplateResponse(template, context, status_code=status_code)

    def render_anon(template: str, request: Request, *, http_status: int = 200, **ctx) -> HTMLResponse:
        token = ctx.pop("csrf_token", None) or random_token()
        context = {"request": request, "current_user": None, "csrf_token": token}
        context.update(ctx)
        response = templates.TemplateResponse(template, context, status_code=http_status)
        response.set_cookie(
            ANON_CSRF_COOKIE,
            token,
            httponly=True,
            samesite="lax",
            secure=cookie_secure,
            path="/",
            max_age=3600,
        )
        return response

    def set_session_cookie(response, raw_token: str) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            raw_token,
            secure=cookie_secure,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=7 * 86400,
        )

    def start_session(user_id: int, response) -> None:
        raw_token, csrf_secret = random_token(), random_token()
        repository.create_session(user_id, raw_token, csrf_secret)
        set_session_cookie(response, raw_token)

    def changed_ids_for(owner: int, manuscripts: list[dict]) -> set[str]:
        with repository.connection() as conn:
            acks = {
                row["original_id"]: row
                for row in conn.execute(
                    "SELECT original_id,ack_status,ack_detailed_status FROM manuscript_acks WHERE owner_user_id=?",
                    (owner,),
                )
            }
        changed = set()
        for item in manuscripts:
            ack = acks.get(item["original_id"])
            if (
                not ack
                or ack["ack_status"] != item.get("status", "")
                or ack["ack_detailed_status"] != item.get("detailed_status", "")
            ):
                changed.add(item["original_id"])
        return changed

    def validate_provider_url(provider: str, journal_url: str) -> str:
        return normalize_provider_url(provider, journal_url)

    # ===================================================================
    # Authentication pages
    # ===================================================================
    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        if get_session(request):
            return redirect("/")
        return render_anon(
            "login.html",
            request,
            registration_enabled=repository.registration_enabled(),
        )

    @app.post("/login")
    async def login_submit(request: Request):
        form = await request.form()
        if not form_csrf_ok(request, None, form):
            return render_anon(
                "login.html",
                request,
                http_status=403,
                error="会话已过期，请重试。",
                registration_enabled=repository.registration_enabled(),
            )
        identifier = str(form.get("identifier") or form.get("email") or "").strip()
        password = str(form.get("password") or "")
        try:
            accounts.check_rate_limit("login_ip", client_ip(request), 50, 900)
            accounts.check_rate_limit("login_email", identifier.casefold(), 10, 900)
        except PermissionError:
            return render_anon(
                "login.html",
                request,
                http_status=429,
                error="尝试过于频繁，请稍后再试。",
                identifier=identifier,
                registration_enabled=repository.registration_enabled(),
            )
        user = repository.get_user_for_login(identifier)
        check = verify_password(password, user["password_hash"], user["password_scheme"]) if user else None
        if not user or not user["is_active"] or not check or not check.valid:
            repository.audit("login", "failure", target_user_id=user["id"] if user else None)
            return render_anon(
                "login.html",
                request,
                http_status=401,
                error="用户名、邮箱或密码错误。",
                identifier=identifier,
                registration_enabled=repository.registration_enabled(),
            )
        if check.upgraded_hash:
            repository.update_password(user["id"], check.upgraded_hash)
        response = redirect("/admin/users" if user["is_admin"] else "/")
        start_session(user["id"], response)
        repository.audit("login", "success", actor_user_id=user["id"])
        response.delete_cookie(ANON_CSRF_COOKIE, path="/")
        return response

    @app.post("/logout")
    async def logout_submit(request: Request):
        session = get_session(request)
        response = redirect("/login")
        if session:
            form = await request.form()
            if form_csrf_ok(request, session, form):
                repository.revoke_session(request.state.session_token)
                repository.audit("logout", "success", actor_user_id=session["user_id"])
        response.delete_cookie(SESSION_COOKIE, path="/", secure=cookie_secure, httponly=True, samesite="lax")
        return response

    @app.get("/register", response_class=HTMLResponse)
    async def register_page(request: Request):
        if not repository.registration_enabled():
            return redirect("/login")
        token, _answer, svg = captcha.issue()
        return render_anon("register.html", request, captcha_token=token, captcha_svg=svg)

    @app.post("/register")
    async def register_submit(request: Request):
        form = await request.form()
        token, _answer, svg = captcha.issue()
        rerender = lambda **kw: render_anon(
            "register.html", request, captcha_token=token, captcha_svg=svg, form_data=dict(form), **kw
        )
        if not repository.registration_enabled():
            return redirect("/login")
        if not form_csrf_ok(request, None, form):
            return rerender(status=403, error="会话已过期，请重试。")
        password = str(form.get("password") or "")
        if password != str(form.get("confirm_password") or ""):
            return rerender(status=400, error="两次输入的密码不一致。")
        try:
            email = normalize_email(str(form.get("email") or ""))
            username = normalize_username(str(form.get("username") or ""))
            password_hash = hash_password(password)
        except ValueError:
            return rerender(status=400, error="请输入有效的邮箱；密码至少 8 位，并且至少包含一个字母和一个数字。")
        try:
            accounts.check_rate_limit("register_complete_ip", client_ip(request), 20, 3600)
        except PermissionError:
            return rerender(status=429, error="尝试过于频繁，请稍后再试。")
        code = str(form.get("code") or "")
        if repository.get_user_by_email(email) or not accounts.consume_challenge(email, "register", code):
            return rerender(status=400, error="验证码无效或已过期，请重新获取。")
        user_id = repository.create_user(
            email, str(form.get("display_name") or ""), password_hash, username=username, verified=True
        )
        repository.audit("register", "success", target_user_id=user_id)
        response = render_anon(
            "login.html",
            request,
            success="账号已创建，请登录。",
            registration_enabled=repository.registration_enabled(),
        )
        return response

    @app.get("/forgot-password", response_class=HTMLResponse)
    async def forgot_page(request: Request):
        return render_anon("forgot_password.html", request)

    @app.post("/forgot-password")
    async def forgot_submit(request: Request):
        form = await request.form()
        if not form_csrf_ok(request, None, form):
            return render_anon("forgot_password.html", request, http_status=403, error="会话已过期，请重试。")
        try:
            email = normalize_email(str(form.get("email") or ""))
        except ValueError:
            return render_anon("forgot_password.html", request, submitted=True, email="")
        try:
            accounts.check_rate_limit("password_forgot_ip", client_ip(request), 10, 3600)
            accounts.check_rate_limit("password_forgot_email", email, 5, 3600)
        except PermissionError:
            return render_anon("forgot_password.html", request, submitted=True, email=email)
        user = repository.get_user_by_email(email)
        if user and user["is_active"] and account_mailer is not None:
            try:
                challenge = accounts.issue_challenge(email, "password_reset")
                account_mailer.send_code(email, user["display_name"], challenge.code, "password_reset")
            except Exception:
                pass
        return render_anon("forgot_password.html", request, submitted=True, email=email)

    @app.get("/reset-password", response_class=HTMLResponse)
    async def reset_page(request: Request):
        return render_anon("reset_password.html", request, email=request.query_params.get("email", ""))

    @app.post("/reset-password")
    async def reset_submit(request: Request):
        form = await request.form()
        email_raw = str(form.get("email") or "")
        if not form_csrf_ok(request, None, form):
            return render_anon(
                "reset_password.html", request, http_status=403, error="会话已过期，请重试。", email=email_raw
            )
        password = str(form.get("password") or "")
        if password != str(form.get("confirm_password") or ""):
            return render_anon(
                "reset_password.html", request, http_status=400, error="两次输入的密码不一致。", email=email_raw
            )
        try:
            email = normalize_email(email_raw)
            password_hash = hash_password(password)
        except ValueError:
            return render_anon(
                "reset_password.html", request, http_status=400, error="请输入有效的邮箱和密码。", email=email_raw
            )
        try:
            accounts.check_rate_limit("password_reset_ip", client_ip(request), 20, 3600)
        except PermissionError:
            return render_anon(
                "reset_password.html", request, http_status=429, error="尝试过于频繁，请稍后再试。", email=email_raw
            )
        user = repository.get_user_by_email(email)
        code = str(form.get("code") or "")
        if not user or not user["is_active"] or not accounts.consume_challenge(email, "password_reset", code):
            return render_anon(
                "reset_password.html", request, http_status=400, error="验证码无效或已过期。", email=email_raw
            )
        repository.update_password(user["id"], password_hash)
        repository.revoke_sessions(user["id"])
        repository.audit("password_reset", "success", target_user_id=user["id"])
        return render_anon(
            "login.html",
            request,
            success="密码已更新，请重新登录。",
            registration_enabled=repository.registration_enabled(),
        )

    @app.get("/accept-invite", response_class=HTMLResponse)
    async def accept_invite_bridge(request: Request):
        # The invitation email carries the token in the URL fragment (never sent to
        # the server); bridge it to the path-based activation form client-side.
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>接受邀请</title>"
            "<script>var t=(location.hash.match(/token=([^&]+)/)||[])[1];"
            "location.replace(t?'/invite/'+encodeURIComponent(t):'/login');</script>"
            "<noscript>请在支持 JavaScript 的浏览器中打开邀请链接。</noscript>"
        )

    @app.get("/invite/{token}", response_class=HTMLResponse)
    async def invite_page(request: Request, token: str):
        return render_anon("invitation_accept.html", request, token=token)

    @app.post("/invite/{token}")
    async def invite_submit(request: Request, token: str):
        form = await request.form()
        if not form_csrf_ok(request, None, form):
            return render_anon(
                "invitation_accept.html", request, http_status=403, token=token, error="会话已过期，请重试。"
            )
        password = str(form.get("password") or "")
        if password != str(form.get("confirm_password") or ""):
            return render_anon(
                "invitation_accept.html", request, http_status=400, token=token, error="两次输入的密码不一致。"
            )
        try:
            password_hash = hash_password(password)
        except ValueError:
            return render_anon(
                "invitation_accept.html",
                request,
                http_status=400,
                token=token,
                error="密码至少 8 位，并且至少包含一个字母和一个数字。",
            )
        user_id = accounts.activate_invitation(token, password_hash)
        if not user_id:
            return render_anon("invitation_accept.html", request, http_status=400, token=token, invitation_valid=False)
        repository.audit("activate_invitation", "success", target_user_id=user_id)
        response = redirect("/")
        start_session(user_id, response)
        return response

    @app.get("/verify-email", response_class=HTMLResponse)
    async def verify_email_page(request: Request):
        # Email verification for this build happens inline via one-time codes during
        # registration/change; a standalone link is informational only.
        return render_anon(
            "email_verification.html", request, status="already_verified", message="邮箱已在注册或变更流程中完成验证。"
        )

    @app.get("/email-change/confirm", response_class=HTMLResponse)
    async def email_change_page(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        new_email = request.cookies.get(PENDING_EMAIL_COOKIE, "")
        return render("email_change.html", request, session, new_email=new_email)

    @app.post("/email-change/confirm")
    async def email_change_submit(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        form = await request.form()
        new_email = request.cookies.get(PENDING_EMAIL_COOKIE, "")
        if not form_csrf_ok(request, session, form):
            return render(
                "email_change.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                new_email=new_email,
            )
        try:
            email = normalize_email(new_email)
        except ValueError:
            return render("email_change.html", request, session, error="没有待确认的邮箱变更。", new_email=new_email)
        code = str(form.get("code") or "")
        if repository.get_user_by_email(email) or not accounts.consume_challenge(email, "email_change", code):
            return render("email_change.html", request, session, error="验证码无效或已过期。", new_email=new_email)
        with repository.connection() as conn:
            conn.execute(
                "UPDATE users SET email=?,email_verified_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (email, session["user_id"]),
            )
        repository.revoke_sessions(session["user_id"])
        repository.audit("email_change", "success", actor_user_id=session["user_id"], target_user_id=session["user_id"])
        response = templates.TemplateResponse(
            "email_change.html", {"request": request, "current_user": None, "csrf_token": "", "completed": True}
        )
        response.delete_cookie(SESSION_COOKIE, path="/", secure=cookie_secure, httponly=True, samesite="lax")
        response.delete_cookie(PENDING_EMAIL_COOKIE, path="/")
        return response

    # ===================================================================
    # Profile (tenant self-service)
    # ===================================================================
    def profile_context(session: dict) -> dict:
        selected = repository.get_user(session["user_id"]).get("timezone") or DEFAULT_TIMEZONE
        choices = list(profile_timezone_choices())
        choice_values = {value for value, _ in choices}
        if selected not in choice_values:
            choices.append((selected, f"{selected}（当前已保存）"))
        return {"timezone_choices": choices}

    @app.get("/profile", response_class=HTMLResponse)
    async def profile_page(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        return render("profile.html", request, session, **profile_context(session))

    @app.post("/profile")
    async def profile_update(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "profile.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **profile_context(session),
            )
        display_name = str(form.get("display_name") or "").strip()[:100]
        try:
            tz = validate_timezone(form.get("timezone") or DEFAULT_TIMEZONE)
        except ValueError:
            return render(
                "profile.html",
                request,
                session,
                status_code=400,
                error="请选择有效的 IANA 时区。",
                profile_display_name=display_name,
                profile_timezone=str(form.get("timezone") or ""),
                **profile_context(session),
            )
        with repository.connection() as conn:
            conn.execute(
                "UPDATE users SET display_name=?,timezone=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (display_name, tz, session["user_id"]),
            )
        return render("profile.html", request, session, success="资料已保存。", **profile_context(session))

    @app.post("/profile/password")
    async def profile_password(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "profile.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **profile_context(session),
            )
        user = repository.get_user(session["user_id"])
        check = verify_password(str(form.get("current_password") or ""), user["password_hash"], user["password_scheme"])
        if not check.valid:
            return render("profile.html", request, session, error="当前密码不正确。", **profile_context(session))
        new_password = str(form.get("new_password") or "")
        if new_password != str(form.get("confirm_password") or ""):
            return render(
                "profile.html", request, session, error="两次输入的新密码不一致。", **profile_context(session)
            )
        try:
            new_hash = hash_password(new_password)
        except ValueError:
            return render(
                "profile.html",
                request,
                session,
                error="新密码至少 8 位，并且至少包含一个字母和一个数字。",
                **profile_context(session),
            )
        repository.update_password(session["user_id"], new_hash)
        if form.get("revoke_other_sessions"):
            with repository.connection() as conn:
                conn.execute(
                    "UPDATE user_sessions SET revoked_at=CURRENT_TIMESTAMP WHERE user_id=? AND token_hash<>? AND revoked_at IS NULL",
                    (session["user_id"], token_hash(request.state.session_token)),
                )
        repository.audit("password_change", "success", actor_user_id=session["user_id"])
        return render("profile.html", request, session, success="密码已更新。", **profile_context(session))

    @app.post("/profile/email/send-code")
    async def profile_email_send(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "profile.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **profile_context(session),
            )
        if account_mailer is None:
            return render(
                "profile.html", request, session, error="系统邮件未配置，暂时无法变更邮箱。", **profile_context(session)
            )
        user = repository.get_user(session["user_id"])
        check = verify_password(str(form.get("current_password") or ""), user["password_hash"], user["password_scheme"])
        if not check.valid:
            return render("profile.html", request, session, error="当前密码不正确。", **profile_context(session))
        try:
            email = normalize_email(str(form.get("new_email") or ""))
        except ValueError:
            return render("profile.html", request, session, error="请输入有效的新邮箱。", **profile_context(session))
        try:
            accounts.check_rate_limit("email_change_user", str(session["user_id"]), 5, 3600)
        except PermissionError:
            return render(
                "profile.html", request, session, error="尝试过于频繁，请稍后再试。", **profile_context(session)
            )
        if not repository.get_user_by_email(email):
            try:
                challenge = accounts.issue_challenge(email, "email_change")
                account_mailer.send_code(email, user["display_name"], challenge.code, "email_change")
            except Exception:
                return render(
                    "profile.html", request, session, error="验证码发送失败，请稍后再试。", **profile_context(session)
                )
        response = redirect("/email-change/confirm")
        response.set_cookie(
            PENDING_EMAIL_COOKIE, email, httponly=True, samesite="lax", secure=cookie_secure, path="/", max_age=900
        )
        return response

    @app.post("/profile/email/resend")
    async def profile_email_resend(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        return render("profile.html", request, session, success="邮箱已在注册流程中验证。", **profile_context(session))

    def shortcuts_context(session: dict) -> dict:
        settings = repository.get_shortcut_settings(session["user_id"])
        base_url = str((settings or {}).get("base_url") or "")
        with repository.connection() as conn:
            tokens = [
                dict(row)
                for row in conn.execute(
                    "SELECT id,label,token_prefix,secret_ref,scopes,created_at,last_used_at,expires_at "
                    "FROM api_tokens WHERE owner_user_id=? AND revoked_at IS NULL ORDER BY id DESC",
                    (session["user_id"],),
                )
            ]
        for token in tokens:
            scopes = set(str(token.get("scopes") or "").split())
            raw = ""
            if token.get("secret_ref") and secret_store is not None:
                try:
                    raw = secret_store.read(token["secret_ref"])
                except (OSError, ValueError, PermissionError):
                    raw = ""
            token["has_working_scopes"] = {"working:read", "working:update"} <= scopes
            token["starred_url"] = (
                f"{base_url}/starred?api={raw}" if raw and base_url and "starred:read" in scopes else ""
            )
            token["update_starred_url"] = (
                f"{base_url}/update_starred?api={raw}" if raw and base_url and "starred:update" in scopes else ""
            )
            token["working_url"] = (
                f"{base_url}/working?api={raw}" if raw and base_url and "working:read" in scopes else ""
            )
            token["update_working_url"] = (
                f"{base_url}/update_working?api={raw}" if raw and base_url and "working:update" in scopes else ""
            )
        return {"api_tokens": tokens, "shortcut_base_url": base_url}

    @app.get("/shortcuts", response_class=HTMLResponse)
    async def shortcuts_page(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        return render("shortcuts.html", request, session, **shortcuts_context(session))

    @app.post("/shortcuts/base-url")
    async def shortcuts_save_base_url(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "shortcuts.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **shortcuts_context(session),
            )
        try:
            base_url = normalize_shortcut_base_url(form.get("base_url"))
        except ValueError:
            context = shortcuts_context(session)
            context["shortcut_base_url"] = str(form.get("base_url") or "")
            return render(
                "shortcuts.html",
                request,
                session,
                status_code=400,
                error="请输入有效的 http 或 https 网站地址，不能包含账号密码、查询参数或片段。",
                **context,
            )
        repository.save_shortcut_base_url(session["user_id"], base_url)
        repository.audit(
            "shortcut_base_url_update",
            "success",
            actor_user_id=session["user_id"],
            metadata={"scheme": urlsplit(base_url).scheme},
        )
        return render("shortcuts.html", request, session, success="网站地址已保存。", **shortcuts_context(session))

    async def create_shortcut_token(request: Request, *, legacy_profile: bool = False):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        form = await request.form()
        template = "profile.html" if legacy_profile else "shortcuts.html"
        context = profile_context(session) if legacy_profile else shortcuts_context(session)
        if not form_csrf_ok(request, session, form):
            return render(template, request, session, status_code=403, error="会话已过期，请重试。", **context)
        if not legacy_profile and not repository.get_shortcut_settings(session["user_id"]):
            return render(template, request, session, status_code=400, error="请先保存网站地址。", **context)
        label = str(form.get("label") or "").strip()[:100] or "Shortcut Token"
        scopes = ["starred:read", "starred:update", "working:read", "working:update"]
        expires_raw = str(form.get("expires_at") or "").strip()
        expires_at = f"{expires_raw}T23:59:59+00:00" if expires_raw else None
        if secret_store is None:
            return render(template, request, session, error="密钥存储不可用，无法创建快捷指令 Token。", **context)
        raw_token = random_token()
        secret_ref = secret_store.write(str(session["user_id"]), "tokens", raw_token)
        try:
            repository.create_api_token(session["user_id"], raw_token, label, scopes, expires_at, secret_ref=secret_ref)
        except Exception:
            secret_store.delete(secret_ref)
            raise
        repository.audit(
            "api_token_create", "success", actor_user_id=session["user_id"], metadata={"scope_count": len(scopes)}
        )
        target_context = profile_context(session) if legacy_profile else shortcuts_context(session)
        return render(template, request, session, raw_token=raw_token, success="Token 已创建。", **target_context)

    async def revoke_shortcut_token(request: Request, token_id: int, *, legacy_profile: bool = False):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        form = await request.form()
        template = "profile.html" if legacy_profile else "shortcuts.html"
        context = profile_context(session) if legacy_profile else shortcuts_context(session)
        if not form_csrf_ok(request, session, form):
            return render(template, request, session, status_code=403, error="会话已过期，请重试。", **context)
        secret_ref = repository.revoke_api_token(session["user_id"], token_id)
        if secret_ref and secret_store is not None:
            secret_store.delete(secret_ref)
        return render(
            template,
            request,
            session,
            success="Token 已撤销。",
            **(profile_context(session) if legacy_profile else shortcuts_context(session)),
        )

    @app.post("/shortcuts/tokens")
    async def shortcuts_create_token(request: Request):
        return await create_shortcut_token(request)

    @app.post("/shortcuts/tokens/{token_id}/revoke")
    async def shortcuts_revoke_token(request: Request, token_id: int):
        return await revoke_shortcut_token(request, token_id)

    @app.post("/profile/tokens", include_in_schema=False)
    async def profile_create_token(request: Request):
        return await create_shortcut_token(request, legacy_profile=True)

    @app.post("/profile/tokens/{token_id}/revoke", include_in_schema=False)
    async def profile_revoke_token(request: Request, token_id: int):
        return await revoke_shortcut_token(request, token_id, legacy_profile=True)

    # ===================================================================
    # Admin control plane
    # ===================================================================
    def require_admin_page(request: Request):
        session = get_session(request)
        if not session:
            return None, redirect("/login")
        if not session["is_admin"]:
            return None, redirect("/")
        return session, None

    def admin_users_context() -> dict:
        now = _now_iso()
        with repository.connection() as conn:
            users = []
            for row in conn.execute("SELECT * FROM users ORDER BY id"):
                item = dict(row)
                item["purge_eligible"] = bool(item.get("purge_eligible_at") and item["purge_eligible_at"] <= now)
                users.append(item)
        return {"users": users}

    @app.get("/admin/users", response_class=HTMLResponse)
    async def admin_users_page(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        return render("admin_users.html", request, session, **admin_users_context())

    @app.post("/admin/users/invite")
    async def admin_invite(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "admin_users.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **admin_users_context(),
            )
        email = str(form.get("email") or "")
        display_name = str(form.get("display_name") or "")
        username = str(form.get("username") or "")
        try:
            invitation = accounts.create_invitation(session["user_id"], email, display_name, username)
        except InvitationConflict as exc:
            message = "该邮箱已有账号。" if exc.field == "email" else "该用户名已被使用，请更换用户名。"
            return render("admin_users.html", request, session, error=message, **admin_users_context())
        except ValueError:
            return render("admin_users.html", request, session, error="邮箱或用户名格式无效。", **admin_users_context())
        except PermissionError:
            return render(
                "admin_users.html", request, session, status_code=403, error="无权创建邀请。", **admin_users_context()
            )
        if invitation.status == "already_pending":
            return render(
                "admin_users.html",
                request,
                session,
                success="该用户的邀请已存在，无需重复创建。",
                **admin_users_context(),
            )
        try:
            if account_mailer is None:
                raise RuntimeError("mailer unavailable")
            account_mailer.send_invitation(normalize_email(email), display_name, invitation.token)
        except Exception:
            return render(
                "admin_users.html",
                request,
                session,
                error="邀请已创建，但邮件发送状态无法确认。请让收件人先检查邮箱；如需重发，请使用“重新发送邀请”。",
                **admin_users_context(),
            )
        return render("admin_users.html", request, session, success="邀请已发送。", **admin_users_context())

    @app.post("/admin/users/{user_id}/resend-invitation")
    async def admin_resend_invitation(request: Request, user_id: int):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "admin_users.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **admin_users_context(),
            )
        try:
            invitation = accounts.reissue_invitation(session["user_id"], user_id)
        except (LookupError, ValueError, PermissionError):
            return render("admin_users.html", request, session, error="无法重新发送该邀请。", **admin_users_context())
        try:
            if account_mailer is None:
                raise RuntimeError("mailer unavailable")
            account_mailer.send_invitation(invitation.email, invitation.display_name, invitation.token)
        except Exception:
            return render(
                "admin_users.html",
                request,
                session,
                error="新邀请已创建，但邮件发送状态无法确认。再次重发会使当前链接失效。",
                **admin_users_context(),
            )
        return render(
            "admin_users.html", request, session, success="邀请已重新发送，旧链接已失效。", **admin_users_context()
        )

    @app.post("/admin/users/{user_id}/disable")
    async def admin_disable(request: Request, user_id: int):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "admin_users.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **admin_users_context(),
            )
        try:
            accounts.disable_user(session["user_id"], user_id)
            message, error_message = "账号已停用。", None
        except (LookupError, ValueError, PermissionError) as exc:
            message, error_message = None, str(exc)
        return render(
            "admin_users.html", request, session, success=message, error=error_message, **admin_users_context()
        )

    @app.post("/admin/users/{user_id}/reactivate")
    async def admin_reactivate(request: Request, user_id: int):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "admin_users.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **admin_users_context(),
            )
        try:
            accounts.reactivate_user(session["user_id"], user_id)
            message, error_message = "账号已恢复。", None
        except (LookupError, ValueError, PermissionError) as exc:
            message, error_message = None, str(exc)
        return render(
            "admin_users.html", request, session, success=message, error=error_message, **admin_users_context()
        )

    @app.post("/admin/users/{user_id}/purge")
    async def admin_purge(request: Request, user_id: int):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "admin_users.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **admin_users_context(),
            )
        cleanup = secret_store.delete if secret_store is not None else None
        try:
            accounts.purge_user(session["user_id"], user_id, secret_cleanup=cleanup)
            message, error_message = "账号已永久清理。", None
        except (ValueError, PermissionError) as exc:
            message, error_message = None, str(exc)
        return render(
            "admin_users.html", request, session, success=message, error=error_message, **admin_users_context()
        )

    def admin_settings_context() -> dict:
        with repository.connection() as conn:
            settings = dict(conn.execute("SELECT * FROM app_settings WHERE singleton=1").fetchone())
        system_smtp = repository.get_system_smtp()
        return {
            "settings": settings,
            "browser_policy": repository.browser_settings(),
            "max_parallel": MAX_PARALLEL,
            "max_gap": MAX_GAP,
            "worker_limit": worker_ceiling(),
            "system_smtp": system_smtp,
            "system_smtp_health": repository.get_system_smtp_health(),
            "smtp_password_configured": bool(system_smtp and system_smtp.get("credential_ref")),
            "pending_admin_email": "",
        }

    @app.get("/admin/settings", response_class=HTMLResponse)
    async def admin_settings_page(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        return render("admin_settings.html", request, session, **admin_settings_context())

    @app.post("/admin/settings/engines", response_class=HTMLResponse)
    async def admin_engines(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "admin_settings.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **admin_settings_context(),
            )
        try:
            fields = {f"{key}_{field}" for key in PROVIDERS for field in ("engine", "parallel", "gap")} | {
                "default_engine",
                "csrf_token",
            }
            extended = {"system_total"} | {f"{key}_default_parallel" for key in PROVIDERS}
            if set(form) not in (fields, fields | extended) or any(len(form.getlist(field)) != 1 for field in form):
                raise ValueError("invalid form")
            policies = {
                key: dict(
                    engine=form[f"{key}_engine"], parallel=int(form[f"{key}_parallel"]), gap=int(form[f"{key}_gap"])
                )
                for key in PROVIDERS
            }
            # Older open forms do not carry the new capacity fields.
            if "system_total" in form:
                total = int(form["system_total"])
                if not 1 <= total <= worker_ceiling():
                    raise ValueError("invalid system total")
                for key in policies:
                    policies[key]["default_parallel"] = int(form[f"{key}_default_parallel"])
            else:
                total = repository.browser_settings()["total"]
            repository.set_browser_settings(session["user_id"], form["default_engine"], policies, total=total)
        except (TypeError, ValueError):
            return render(
                "admin_settings.html",
                request,
                session,
                status_code=400,
                error="引擎或并发、间隔设置无效，未保存。",
                **admin_settings_context(),
            )
        except PermissionError:
            return HTMLResponse("需要管理员权限", status_code=403)
        return render(
            "admin_settings.html",
            request,
            session,
            success="浏览器设置已保存，未开始的查询将使用新设置。",
            **admin_settings_context(),
        )

    @app.post("/admin/settings/email/send-code")
    async def admin_email_send_code(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        ctx = admin_settings_context()
        email_raw = str(form.get("email") or "")
        ctx["pending_admin_email"] = email_raw
        if not form_csrf_ok(request, session, form):
            return render("admin_settings.html", request, session, status_code=403, error="会话已过期，请重试。", **ctx)
        try:
            email = normalize_email(email_raw)
            existing = repository.get_user_by_email(email)
            if existing and existing["id"] != session["user_id"]:
                raise ValueError("email unavailable")
            accounts.check_rate_limit("admin_email_setup", str(session["user_id"]), 5, 3600)
            if account_mailer is None:
                raise RuntimeError("mailer unavailable")
            challenge = accounts.issue_challenge(email, "admin_email_setup")
            account_mailer.send_code(
                email, session.get("display_name") or "Administrator", challenge.code, "admin_email_setup"
            )
        except PermissionError:
            return render("admin_settings.html", request, session, error="发送过于频繁，请稍后再试。", **ctx)
        except Exception:
            return render(
                "admin_settings.html", request, session, error="验证码发送失败，请检查邮箱或系统 SMTP。", **ctx
            )
        return render("admin_settings.html", request, session, success="验证码已发送，请在 10 分钟内完成验证。", **ctx)

    @app.post("/admin/settings/email/complete")
    async def admin_email_complete(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        ctx = admin_settings_context()
        email_raw = str(form.get("email") or "")
        ctx["pending_admin_email"] = email_raw
        if not form_csrf_ok(request, session, form):
            return render("admin_settings.html", request, session, status_code=403, error="会话已过期，请重试。", **ctx)
        try:
            email = normalize_email(email_raw)
        except ValueError:
            return render("admin_settings.html", request, session, error="请输入有效的邮箱地址。", **ctx)
        existing = repository.get_user_by_email(email)
        if (existing and existing["id"] != session["user_id"]) or not accounts.consume_challenge(
            email, "admin_email_setup", str(form.get("code") or "")
        ):
            return render("admin_settings.html", request, session, error="验证码无效或已过期。", **ctx)
        with repository.connection() as conn:
            conn.execute(
                "UPDATE users SET email=?,email_verified_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=? AND is_admin=1",
                (email, session["user_id"]),
            )
        repository.audit(
            "admin_email_setup", "success", actor_user_id=session["user_id"], target_user_id=session["user_id"]
        )
        return render(
            "admin_settings.html",
            request,
            session,
            success="管理员邮箱已验证。以后请使用该邮箱登录。",
            **admin_settings_context(),
        )

    @app.post("/admin/settings/registration")
    async def admin_registration(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "admin_settings.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **admin_settings_context(),
            )
        enabled = bool(form.get("self_registration_enabled"))
        repository.set_registration_enabled(session["user_id"], enabled)
        repository.audit("set_registration", "success", actor_user_id=session["user_id"], metadata={"enabled": enabled})
        return render("admin_settings.html", request, session, success="注册设置已保存。", **admin_settings_context())

    @app.post("/admin/settings/smtp")
    async def admin_smtp_save(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "admin_settings.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **admin_settings_context(),
            )
        ctx = admin_settings_context()
        password = str(form.get("password") or "")
        if not ctx["smtp_password_configured"] and not password:
            return render("admin_settings.html", request, session, error="首次配置必须填写 SMTP 密码。", **ctx)
        if password and secret_store is None:
            return render("admin_settings.html", request, session, error="密钥存储不可用，无法保存密码。", **ctx)
        old_credential_ref = ctx["system_smtp"]["credential_ref"] if ctx["system_smtp"] else None
        credential_ref = old_credential_ref
        new_credential_ref = None
        if password:
            new_credential_ref = secret_store.write(SYSTEM_SECRET_UUID, "smtp", password)
            credential_ref = new_credential_ref
        try:
            port = int(str(form.get("port") or "587"))
        except ValueError:
            if new_credential_ref:
                secret_store.delete(new_credential_ref)
            return render("admin_settings.html", request, session, error="端口无效。", **ctx)
        security_mode = str(form.get("security_mode") or "starttls")
        if security_mode not in {"starttls", "ssl"}:
            security_mode = "starttls"
        try:
            repository.save_system_smtp(
                session["user_id"],
                {
                    "host": str(form.get("host") or "").strip(),
                    "port": port,
                    "security_mode": security_mode,
                    "username": str(form.get("username") or "").strip(),
                    "sender_address": str(form.get("sender_address") or "").strip(),
                    "sender_name": str(form.get("sender_name") or "Manuscript Desk").strip(),
                    "credential_ref": credential_ref,
                },
            )
        except Exception:
            if new_credential_ref:
                secret_store.delete(new_credential_ref)
            raise
        if new_credential_ref and old_credential_ref and old_credential_ref != new_credential_ref:
            try:
                secret_store.delete(old_credential_ref)
            except Exception:
                logger.warning("failed to remove replaced system SMTP secret")
        repository.audit("system_smtp_update", "success", actor_user_id=session["user_id"])
        return render("admin_settings.html", request, session, success="系统 SMTP 已保存。", **admin_settings_context())

    @app.post("/admin/settings/smtp/test")
    async def admin_smtp_test(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        form = await request.form()
        if not form_csrf_ok(request, session, form):
            return render(
                "admin_settings.html",
                request,
                session,
                status_code=403,
                error="会话已过期，请重试。",
                **admin_settings_context(),
            )
        user = repository.get_user(session["user_id"])
        smtp = repository.get_system_smtp()
        try:
            if account_mailer is None or not account_mailer.configured() or not smtp:
                raise RuntimeError("system SMTP unavailable")
            generation = int(smtp["config_generation"])
            account_mailer._send(user["email"], "Manuscript Desk · 测试邮件", "这是一封系统 SMTP 测试邮件。")
            repository.record_system_smtp_test(generation, "success")
            return render(
                "admin_settings.html",
                request,
                session,
                success=f"测试邮件已发送至 {user['email']}。",
                **admin_settings_context(),
            )
        except Exception as exc:
            error_code = _smtp_test_error_code(exc)
            if smtp:
                repository.record_system_smtp_test(int(smtp["config_generation"]), "failed", error_code)
            logger.error("system SMTP test failed type=%s code=%s", type(exc).__name__, error_code)
            return render(
                "admin_settings.html",
                request,
                session,
                error="测试邮件发送失败，请检查当前配置后重试。",
                **admin_settings_context(),
            )

    @app.get("/admin/audit", response_class=HTMLResponse)
    async def admin_audit_page(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        with repository.connection() as conn:
            events = [
                dict(row)
                for row in conn.execute(
                    """SELECT e.action,e.outcome,e.created_at,a.email AS actor_email,t.email AS target_email
                   FROM audit_events e LEFT JOIN users a ON a.id=e.actor_user_id
                   LEFT JOIN users t ON t.id=e.target_user_id ORDER BY e.id DESC LIMIT 200""",
                )
            ]
        return render("admin_audit.html", request, session, audit_events=events)

    @app.get("/admin/health", response_class=HTMLResponse)
    async def admin_health_page(request: Request):
        session, error = require_admin_page(request)
        if error:
            return error
        database_ok = True
        schema_version = None
        try:
            with repository.connection() as conn:
                assert_schema(conn)
                schema_version = conn.execute("SELECT version FROM app_schema WHERE singleton=1").fetchone()[0]
        except Exception:
            database_ok = False
        mail = "configured" if (account_mailer is not None and account_mailer.configured()) else "not configured"
        health = {
            "status": "healthy" if database_ok else "unhealthy",
            "database": "ok" if database_ok else "error",
            "schema": schema_version,
            "mail": mail,
            "scheduler": "运行中" if scheduler_state()["is_running"] else "未运行",
            "checked_at": _now_iso(),
        }
        return render("admin_health.html", request, session, health=health)

    # ===================================================================
    # Tenant manuscript workspace (HTML)
    # ===================================================================
    @app.get("/", response_class=HTMLResponse)
    async def index_page(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        return workspace(request, session, request.query_params.get("view", "ongoing"))

    def workspace(request: Request, session: dict, view: str):
        owner = session["user_id"]
        managing = request.url.path == "/journeys"
        if not managing and view not in {"all", "ongoing", "changed", "hidden", "starred"}:
            view = "ongoing"
        if managing and view not in {"groups", "singles", "all"}:
            view = "groups"
        cards = repository.manuscript_cards(
            owner, view="all" if managing else "hidden" if view == "hidden" else "visible"
        )
        counts = {
            "all": len(cards),
            "groups": sum(c["kind"] == "journey" for c in cards),
            "singles": sum(c["kind"] == "manuscript" for c in cards),
            "ongoing": sum(repository.is_ongoing_card(c) for c in cards),
            "starred": sum(bool(c["starred_count"]) for c in cards),
            "changed": sum(bool(c["unread_count"]) for c in cards),
        }
        if view == "starred":
            cards = [c for c in cards if c["starred_count"]]
        elif view == "ongoing":
            cards = [c for c in cards if repository.is_ongoing_card(c)]
        elif view == "changed":
            cards = [c for c in cards if c["unread_count"]]
        elif view in {"groups", "singles"}:
            cards = [c for c in cards if (c["kind"] == "journey") == (view == "groups")]
        journals = repository.list_journal_configs_for_browser(owner)
        return render(
            "index.html",
            request,
            session,
            cards=cards,
            counts=counts,
            nav_changed_count=(
                repository.visible_changed_count(owner) if managing or view == "hidden" else counts["changed"]
            ),
            managing=managing,
            journal_configs=journals,
            journal_tags=tag_choices(journals),
            workspace_view=view,
        )

    @app.get("/journeys", response_class=HTMLResponse)
    async def journeys_page(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        edit = request.query_params.get("edit")
        if edit is None:
            return workspace(request, session, request.query_params.get("view", "groups"))
        try:
            selected_id = int(edit)
        except ValueError:
            return HTMLResponse("submission journey not found", status_code=404)
        if selected_id <= 0 or not repository.submission_journey(session["user_id"], selected_id):
            return HTMLResponse("submission journey not found", status_code=404)
        return render(
            "journeys.html",
            request,
            session,
            journeys=repository.list_submission_journeys(session["user_id"]),
            candidates=repository.ungrouped_manuscripts(session["user_id"]),
            selected_id=selected_id,
        )

    @app.get("/config", response_class=HTMLResponse)
    async def config_page(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        configs = repository.list_journal_configs_for_browser(session["user_id"])
        return render(
            "config.html",
            request,
            session,
            journal_configs=configs,
            journal_tags=tag_choices(configs),
            providers=repository.browser_settings()["providers"],
        )

    @app.get("/updates", response_class=HTMLResponse)
    async def updates_page(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        owner = session["user_id"]
        journals = repository.journal_update_rows(owner)
        for journal in journals:
            journal["login_url"] = safe_provider_login_url(journal.get("provider"), journal.get("journal_url"))
        working = repository.working_update_target(owner)["enabled_journal_config_ids"]
        starred = repository.starred_update_target(owner)["enabled_journal_config_ids"]
        return render(
            "updates.html",
            request,
            session,
            journals=journals,
            journal_tags=tag_choices(journals),
            working=working,
            starred=starred,
            enabled_count=sum(j["enabled"] for j in journals),
            update=current_update_status(owner),
        )

    @app.get("/runs/latest", response_class=HTMLResponse)
    @app.get("/runs", response_class=HTMLResponse)
    async def runs_page(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        return render("runs.html", request, session, latest=request.url.path == "/runs/latest")

    @app.get("/automation", response_class=HTMLResponse)
    async def automation_page(request: Request):
        session = get_session(request)
        if not session:
            return redirect("/login")
        if session["is_admin"]:
            return redirect("/admin/users")
        return render(
            "automation.html",
            request,
            session,
            timezone_choices=profile_timezone_choices(),
            default_timezone=DEFAULT_TIMEZONE,
        )

    # ===================================================================
    # Tenant manuscript JSON API (owner-scoped)
    # ===================================================================
    @app.get("/api/manuscripts")
    async def api_manuscripts(request: Request):
        session, error = api_guard(request)
        if error:
            return error
        journal = request.query_params.get("journal")
        status = request.query_params.get("status")
        detailed = request.query_params.get("detailed_status")
        items = repository.latest_manuscripts(session["user_id"])
        if journal:
            items = [m for m in items if m.get("journal") == journal]
        if status:
            items = [m for m in items if status.lower() == (m.get("status") or "").lower()]
        if detailed:
            items = [m for m in items if detailed.lower() in (m.get("detailed_status") or "").lower()]
        return {"success": True, "count": len(items), "manuscripts": items}

    @app.get("/api/navigation/changes")
    def navigation_changes(request: Request):
        # Background checks must not extend the session's idle lifetime.
        raw = request.cookies.get(SESSION_COOKIE, "")
        session = repository.get_active_session(raw, touch=False) if raw else None
        if not session:
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        if session["is_admin"]:
            return JSONResponse({"detail": "tenant required"}, status_code=403)
        return {"count": repository.visible_changed_count(session["user_id"])}

    @app.get("/api/manuscript-cards")
    async def api_manuscript_cards(request: Request):
        session, error = api_guard(request)
        if error:
            return error
        view = request.query_params.get("view", "visible")
        try:
            cards = repository.manuscript_cards(session["user_id"], view=view)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        return {
            "success": True,
            "count": len(cards),
            "cards": cards,
            "statistics": repository.manuscript_card_statistics(session["user_id"], view=view),
        }

    @app.put("/api/manuscripts/{original_id}/hidden")
    async def api_hide_manuscript(request: Request, original_id: str):
        session, error = api_guard(request, write=True)
        if error:
            return error
        try:
            repository.set_hidden(session["user_id"], original_id, True)
        except LookupError:
            return JSONResponse({"detail": "manuscript not found"}, status_code=404)
        repository.audit(
            "manuscript_hide",
            "success",
            actor_user_id=session["user_id"],
            target_user_id=session["user_id"],
            metadata={"original_id": original_id},
        )
        return {"success": True, "hidden": True}

    @app.delete("/api/manuscripts/{original_id}/hidden")
    async def api_unhide_manuscript(request: Request, original_id: str):
        session, error = api_guard(request, write=True)
        if error:
            return error
        try:
            repository.set_hidden(session["user_id"], original_id, False)
        except LookupError:
            return JSONResponse({"detail": "manuscript not found"}, status_code=404)
        repository.audit(
            "manuscript_unhide",
            "success",
            actor_user_id=session["user_id"],
            target_user_id=session["user_id"],
            metadata={"original_id": original_id},
        )
        return {"success": True, "hidden": False}

    @app.post("/api/journey-regroup")
    @app.post("/api/manuscript-batch")
    async def workspace_change(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        if session["is_admin"]:
            return JSONResponse({"detail": "请使用普通用户账号。"}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("invalid request")
            if request.url.path.endswith("/journey-regroup"):
                inverse = repository.regroup_submissions(session["user_id"], body.get("before"), body.get("after"))
                return {"success": True, "undo": inverse}
            repository.batch_mark(session["user_id"], body.get("ids"), body.get("action"), body.get("groups"))
            return {"success": True}
        except ValueError:
            return JSONResponse({"detail": "请选择有效的投稿，单次最多 500 条。"}, status_code=400)
        except LookupError:
            return JSONResponse({"detail": "稿件或历程不存在，请刷新后重试。"}, status_code=404)
        except (RuntimeError, sqlite3.IntegrityError):
            return JSONResponse({"detail": "历程已变化或已隐藏，请刷新后重试。"}, status_code=409)

    @app.post("/api/journeys")
    async def api_create_journey(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        data = await request.json()
        try:
            journey = repository.create_submission_journey(
                session["user_id"], list(data.get("member_original_ids") or [])
            )
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except sqlite3.IntegrityError:
            return JSONResponse({"detail": "manuscript already belongs to a journey"}, status_code=409)
        return JSONResponse({"success": True, "journey": journey}, status_code=201)

    @app.get("/api/journeys/{journey_id}")
    async def api_get_journey(request: Request, journey_id: int):
        session, error = api_guard(request)
        if error:
            return error
        journey = repository.submission_journey(session["user_id"], journey_id)
        if not journey:
            return JSONResponse({"detail": "submission journey not found"}, status_code=404)
        return {"success": True, "journey": journey}

    @app.put("/api/journeys/{journey_id}/order")
    async def api_replace_journey_members(request: Request, journey_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        data = await request.json()
        try:
            journey = repository.replace_submission_journey_members(
                session["user_id"],
                journey_id,
                list(data.get("ordered_original_ids") or []),
                int(data.get("expected_revision") or 0),
            )
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except (RuntimeError, sqlite3.IntegrityError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        return {"success": True, "journey": journey}

    @app.delete("/api/journeys/{journey_id}/members/{original_id}")
    async def api_unlink_journey_member(request: Request, journey_id: int, original_id: str):
        session, error = api_guard(request, write=True)
        if error:
            return error
        try:
            journey = repository.unlink_submission_journey_member(session["user_id"], journey_id, original_id)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        return {"success": True, "journey": journey, "dissolved": journey is None}

    @app.delete("/api/journeys/{journey_id}")
    async def api_delete_journey(request: Request, journey_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        if not repository.delete_submission_journey(session["user_id"], journey_id):
            return JSONResponse({"detail": "submission journey not found"}, status_code=404)
        return {"success": True}

    @app.put("/api/journeys/{journey_id}/hidden")
    async def api_hide_journey(request: Request, journey_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        try:
            repository.set_submission_journey_hidden(session["user_id"], journey_id, True)
        except LookupError:
            return JSONResponse({"detail": "submission journey not found"}, status_code=404)
        return {"success": True, "hidden": True}

    @app.delete("/api/journeys/{journey_id}/hidden")
    async def api_unhide_journey(request: Request, journey_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        try:
            repository.set_submission_journey_hidden(session["user_id"], journey_id, False)
        except LookupError:
            return JSONResponse({"detail": "submission journey not found"}, status_code=404)
        return {"success": True, "hidden": False}

    @app.post("/api/journeys/{journey_id}/acknowledge")
    async def api_acknowledge_journey(request: Request, journey_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        journey = repository.submission_journey(session["user_id"], journey_id)
        if not journey:
            return JSONResponse({"detail": "submission journey not found"}, status_code=404)
        acknowledged = sum(
            repository.acknowledge(session["user_id"], member["original_id"])
            for member in journey["members"]
            if not member["is_hidden"]
        )
        return {"success": True, "acknowledged": acknowledged}

    @app.get("/api/manuscripts/{original_id}/history")
    async def api_history(request: Request, original_id: str):
        session, error = api_guard(request)
        if error:
            return error
        return {
            "success": True,
            "original_id": original_id,
            "history": repository.manuscript_history(session["user_id"], original_id),
        }

    @app.get("/api/manuscripts/versions/{original_id}")
    async def api_versions(request: Request, original_id: str):
        session, error = api_guard(request)
        if error:
            return error
        return {
            "success": True,
            "original_id": original_id,
            "versions": repository.manuscript_history(session["user_id"], original_id),
        }

    @app.post("/api/manuscripts/{original_id}/star")
    async def api_star(request: Request, original_id: str):
        session, error = api_guard(request, write=True)
        if error:
            return error
        try:
            starred = repository.toggle_star(session["user_id"], original_id)
        except LookupError:
            return JSONResponse({"detail": "manuscript not found"}, status_code=404)
        return {"success": True, "starred": starred}

    @app.post("/api/manuscripts/{original_id}/acknowledge")
    async def api_acknowledge(request: Request, original_id: str):
        session, error = api_guard(request, write=True)
        if error:
            return error
        return {"success": repository.acknowledge(session["user_id"], original_id)}

    @app.post("/api/manuscripts/acknowledge-all")
    async def api_acknowledge_all(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        owner = session["user_id"]
        scope = request.query_params.get("scope", "all")
        items = repository.email_items(owner, "starred" if scope == "starred" else "all")
        for item in items:
            repository.acknowledge(owner, item["original_id"])
        return {"success": True, "acknowledged": len(items)}

    @app.get("/api/statistics")
    async def api_statistics(request: Request):
        session, error = api_guard(request)
        if error:
            return error
        return {"success": True, "statistics": repository.statistics(session["user_id"])}

    # -------------------------------------------------- journal configs (owner)
    @app.get("/api/journal-configs")
    async def api_list_configs(request: Request):
        session, error = api_guard(request)
        if error:
            return error
        return {"success": True, "configs": repository.list_journal_configs_for_browser(session["user_id"])}

    @app.post("/api/journal-configs")
    async def api_create_config(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        data = await request.json()
        if not isinstance(data, dict):
            return JSONResponse({"detail": "期刊配置无效"}, status_code=400)
        provider = str(data.get("provider") or "scholarone")
        try:
            validate_choice(provider, data.get("browser_engine", ""))
        except ValueError:
            return JSONResponse({"detail": "投稿系统不支持所选引擎"}, status_code=400)
        try:
            journal_url = validate_provider_url(provider, str(data.get("journal_url") or ""))
        except ValueError:
            return JSONResponse({"detail": "期刊地址与投稿系统不匹配"}, status_code=400)
        password = str(data.get("password") or "")
        if not password:
            return JSONResponse({"detail": "请配置登录密码"}, status_code=400)
        if secret_store is None:
            return JSONResponse({"detail": "密钥存储不可用"}, status_code=503)
        try:
            tags = journal_tags(data.get("tags", []))
        except ValueError:
            return JSONResponse({"detail": "每刊最多 20 个标签，每个标签为 1–32 个字符。"}, status_code=400)
        credential_ref = secret_store.write(str(session["user_id"]), "credentials", password)
        payload = {
            "journal_name": str(data.get("journal_name") or "").strip(),
            "journal_url": journal_url,
            "short_name": str(data.get("short_name") or "").strip(),
            "description": str(data.get("description") or "").strip(),
            "username": str(data.get("username") or "").strip(),
            "provider": provider,
            "site_key": get_provider_origin(provider).derive_site_key(journal_url),
            **({"browser_engine": data["browser_engine"]} if "browser_engine" in data else {}),
            "credential_ref": credential_ref,
            "tags": tags,
            "enabled": bool(data.get("enabled", True)),
        }
        try:
            repository.create_journal_config(session["user_id"], payload)
        except sqlite3.IntegrityError:
            return JSONResponse({"detail": "同名期刊配置已存在"}, status_code=400)
        return {"success": True, "message": "保存成功"}

    @app.put("/api/journal-configs/{config_id}")
    async def api_update_config(request: Request, config_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        owner = session["user_id"]
        data = await request.json()
        if not isinstance(data, dict):
            return JSONResponse({"detail": "期刊配置无效"}, status_code=400)
        provider = str(data.get("provider") or "scholarone")
        try:
            validate_choice(provider, data.get("browser_engine", ""))
        except ValueError:
            return JSONResponse({"detail": "投稿系统不支持所选引擎"}, status_code=400)
        try:
            journal_url = validate_provider_url(provider, str(data.get("journal_url") or ""))
        except ValueError:
            return JSONResponse({"detail": "期刊地址与投稿系统不匹配"}, status_code=400)
        payload = {
            "journal_name": str(data.get("journal_name") or "").strip(),
            "journal_url": journal_url,
            "short_name": str(data.get("short_name") or "").strip(),
            "description": str(data.get("description") or "").strip(),
            "username": str(data.get("username") or "").strip(),
            "provider": provider,
            "site_key": get_provider_origin(provider).derive_site_key(journal_url),
            **({"browser_engine": data["browser_engine"]} if "browser_engine" in data else {}),
            "enabled": bool(data.get("enabled", True)),
        }
        if "tags" in data:
            try:
                payload["tags"] = journal_tags(data["tags"])
            except ValueError:
                return JSONResponse({"detail": "每刊最多 20 个标签，每个标签为 1–32 个字符。"}, status_code=400)
        try:
            updated = repository.update_journal_config(owner, config_id, payload)
        except (ValueError, sqlite3.IntegrityError):
            return JSONResponse({"detail": "请检查期刊名称和引擎设置"}, status_code=400)
        if not updated:
            return JSONResponse({"detail": "期刊配置不存在"}, status_code=404)
        password = str(data.get("password") or "")
        if password:
            if secret_store is None:
                return JSONResponse({"detail": "密钥存储不可用"}, status_code=503)
            credential_ref = secret_store.write(str(owner), "credentials", password)
            with repository.connection() as conn:
                conn.execute(
                    "UPDATE journal_configs SET credential_ref=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND owner_user_id=?",
                    (credential_ref, config_id, owner),
                )
        return {"success": True, "message": "更新成功"}

    @app.patch("/api/journal-configs/{config_id}/enabled")
    async def api_toggle_config(request: Request, config_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        data = await request.json()
        enabled = bool(data.get("enabled"))
        with repository.connection() as conn:
            result = conn.execute(
                "UPDATE journal_configs SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND owner_user_id=?",
                (int(enabled), config_id, session["user_id"]),
            )
        if result.rowcount != 1:
            return JSONResponse({"detail": "期刊配置不存在"}, status_code=404)
        return {"success": True, "enabled": enabled}

    @app.delete("/api/journal-configs/{config_id}")
    async def api_delete_config(request: Request, config_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        try:
            with repository.connection() as conn:
                result = conn.execute(
                    "DELETE FROM journal_configs WHERE id=? AND owner_user_id=?", (config_id, session["user_id"])
                )
        except sqlite3.IntegrityError:
            return JSONResponse({"detail": "该期刊仍有稿件记录，无法删除"}, status_code=400)
        if result.rowcount != 1:
            return JSONResponse({"detail": "期刊配置不存在"}, status_code=404)
        return {"success": True, "message": "删除成功"}

    # -------------------------------------------------- manual update queue
    @app.post("/api/update")
    async def api_manual_update(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        owner = session["user_id"]
        payload = None
        raw_body = await request.body()
        if raw_body.strip():
            try:
                payload = json.loads(raw_body)
            except json.JSONDecodeError:
                return JSONResponse({"detail": "更新请求格式无效"}, status_code=400)
            if not isinstance(payload, dict):
                return JSONResponse({"detail": "更新请求格式无效"}, status_code=400)
        if payload is None or payload == {"update_scope": "all"}:
            if not repository.list_journal_configs(owner, enabled_only=True):
                return JSONResponse(
                    {
                        "active": False,
                        "phase": "failed",
                        "outcome": "failed",
                        "error_code": "no_enabled_journals",
                        "message": _UPDATE_MESSAGES["no_enabled_journals"],
                    },
                    status_code=409,
                )
        elif payload.get("update_scope") in ("working", "starred"):
            if set(payload) != {"update_scope"}:
                return JSONResponse({"detail": "更新范围由系统按稿件确定，不能指定期刊。"}, status_code=400)
            scope = payload["update_scope"]
            target = (
                repository.working_update_target(owner)
                if scope == "working"
                else repository.starred_update_target(owner)
            )
            ids = target["enabled_journal_config_ids"]
            if not ids:
                label = "进行中" if scope == "working" else "标星"
                return JSONResponse({"detail": f"没有包含{label}稿件的已启用期刊。"}, status_code=409)
            payload = {"update_scope": scope, "journal_config_ids": ids}
        else:
            if payload.get("update_scope") not in ("journal", "selected"):
                return JSONResponse({"detail": "更新请求格式无效"}, status_code=400)
            try:
                normalized = repository._normalize_run_payload(owner, "update", payload)
            except PermissionError:
                return JSONResponse({"detail": "期刊配置不存在"}, status_code=404)
            except ValueError:
                return JSONResponse({"detail": "更新请求格式无效"}, status_code=400)
            enabled = repository.journal_configs_by_ids(owner, normalized["journal_config_ids"], enabled_only=True)
            if len(enabled) != len(normalized["journal_config_ids"]):
                return JSONResponse(
                    {
                        "active": False,
                        "phase": "failed",
                        "outcome": "failed",
                        "error_code": "no_enabled_journal",
                        "message": _UPDATE_MESSAGES["no_enabled_journal"],
                    },
                    status_code=409,
                )
            payload = normalized
        scheduled_for = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        enqueue = repository.enqueue_run(
            owner,
            "update",
            scheduled_for,
            source="manual",
            requested_by_user_id=owner,
            payload=payload,
        )
        item = repository.get_run_request(owner, enqueue["request"]["id"])
        response = queue_view(owner, item)
        response.update(created=enqueue["created"], added=enqueue["added"], reused=enqueue["reused"])
        return JSONResponse(response, status_code=202 if enqueue["added"] else 200)

    def worker_ceiling():
        tracking = getattr(getattr(app.state, "automation_runtime", None), "tracking", None)
        return tracking.max_workers if tracking else _configured_max_workers(None)

    @app.put("/api/update/limits")
    async def update_limits(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        if session["is_admin"]:
            return JSONResponse({"detail": "请使用普通用户账号。"}, status_code=403)
        owner = session["user_id"]
        try:
            repository.set_update_limits(owner, await request.json(), worker_ceiling())
        except ValueError:
            return JSONResponse({"detail": "并发数超出当前范围，请刷新后重试。"}, status_code=400)
        return current_update_status(owner)

    def queue_view(owner, item, last_update=None):
        response = _update_status_view(item, last_update)
        policy = repository.update_policy(owner, worker_ceiling())
        rules = policy["providers"]
        response["ceilings"] = policy["ceilings"]
        response["defaults"] = policy["defaults"]
        response["preferences"] = policy["preferences"]
        response["provider_limits"] = {k: v["owner_parallel"] for k, v in rules.items()}
        response["scholarone_gap"] = rules["scholarone"]["gap"]
        response["providers"] = rules
        response["max_workers"] = policy["max_workers"]
        now = datetime.now(timezone.utc)
        journals = []
        for row in (item or {}).get("queue", []):
            state = row["state"]
            if not response["active"] and state in ("running", "queued"):
                continue
            start = _parse_utc(row.get("started_at"))
            end = _parse_utc(row.get("finished_at")) or now
            entry = {
                "journal_config_id": row["journal_config_id"],
                "state": state,
                "elapsed_seconds": max(0, int((end - start).total_seconds())) if start else 0,
                "manuscripts_found": row.get("manuscripts_found", 0),
                "retry_count": row.get("retry_count", 0),
            }
            if row.get("engine") in ("selenium", "playwright"):
                entry["engine"] = row["engine"]
            if state == "paused":
                until = _parse_utc(row.get("paused_until"))
                entry["paused_until"] = until.isoformat() if until else None
            if state == "failed":
                entry["message"] = _LOGIN_MESSAGES.get(
                    row.get("diagnostic_code"),
                    _UPDATE_MESSAGES.get(row.get("error_code"), _UPDATE_MESSAGES["tracking_failed"]),
                )
                if stage := safe_stage(row.get("failure_stage")):
                    entry["failure_stage"] = stage
                    entry["message"] = f"{STAGE_LABELS[stage]}：{entry['message']}"
                if row.get("primary_saved"):
                    entry["primary_saved"] = row["primary_saved"]
                    entry["message"] += f"已保存主作者稿件 {row['primary_saved']} 篇。"
            journals.append(entry)
        response["journals"] = journals
        response["paused_journals"] = sum(j["state"] == "paused" for j in journals)
        response["running"] = sum(j["state"] == "running" for j in journals)
        response["queued"] = sum(j["state"] == "queued" for j in journals)
        if response["active"] and journals:
            response["successful_journals"] = sum(j["state"] == "success" for j in journals)
            response["failed_journals"] = sum(j["state"] == "failed" for j in journals)
            response["attempted_journals"] = response["successful_journals"] + response["failed_journals"]
            response["total_manuscripts"] = sum(j["manuscripts_found"] for j in journals)
            response["message"] = (
                f"正在更新 {response['running']} 刊，排队 {response['queued']} 刊，本轮共 {len(journals)} 刊。"
            )
        return response

    @app.get("/api/update/status")
    async def api_update_status(request: Request):
        session, error = api_guard(request)
        if error:
            return error
        return current_update_status(session["user_id"])

    def current_update_status(owner: int) -> dict:
        with repository.connection() as conn:
            row = conn.execute(
                """SELECT id FROM automation_run_requests WHERE owner_user_id=? AND kind='update'
                   ORDER BY (status IN ('queued','claimed','running')) DESC, id DESC LIMIT 1""",
                (owner,),
            ).fetchone()
            last_update = conn.execute(
                "SELECT MAX(recorded_at) FROM manuscript_records WHERE owner_user_id=?", (owner,)
            ).fetchone()[0]
        latest = repository.get_run_request(owner, row["id"]) if row else None
        return queue_view(owner, latest, last_update)

    def scheduler_state() -> dict:
        runtime = getattr(app.state, "automation_runtime", None)
        return {"is_running": bool(runtime and runtime.is_running), "available": runtime is not None}

    @app.get("/api/scheduler/status")
    async def api_scheduler_status(request: Request):
        session, error = api_guard(request)
        if error:
            return error
        return {"success": True, "scheduler": scheduler_state()}

    @app.post("/api/scheduler/start")
    async def api_scheduler_start(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        return {"success": True, "message": "调度器随服务启动和停止，不能从网页单独控制。"}

    @app.post("/api/scheduler/stop")
    async def api_scheduler_stop(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        return {"success": True, "message": "调度器随服务启动和停止，不能从网页单独控制。"}

    # ===================================================================
    # Tenant automation API (owner-scoped)
    # ===================================================================
    def job_view(job: dict, active_update: dict | None = None, active_emails: dict[int, dict] | None = None) -> dict:
        payload = job.get("payload") or {}
        active_emails = active_emails or {}
        with repository.connection() as conn:
            last = conn.execute(
                "SELECT status FROM automation_job_runs WHERE owner_user_id=? AND job_id=? ORDER BY id DESC LIMIT 1",
                (job["owner_user_id"], job["id"]),
            ).fetchone()
        next_run = ""
        next_run_iso = ""
        try:
            next_dt = (_cron_next_datetimes(job["cron_expression"], job["timezone"], 1) or [None])[0]
            if next_dt is not None:
                next_run = next_dt.strftime("%Y-%m-%d %H:%M")
                next_run_iso = next_dt.isoformat()
        except Exception:
            next_run = "无法解析"
        active_request = active_update if job["kind"] == "update" else active_emails.get(job["id"])
        return {
            "id": job["id"],
            "name": job["name"],
            "kind": job["kind"],
            "cron_expression": job["cron_expression"],
            "timezone": job["timezone"],
            "enabled": bool(job["enabled"]),
            "manuscript_scope": payload.get("manuscript_scope", "starred"),
            "delivery_policy": payload.get("delivery_policy", "changes_only"),
            "recipients": job.get("recipients", []),
            "last_status": last["status"] if last else None,
            "active_request": active_request,
            "next_run_time": next_run,
            "next_run_iso": next_run_iso,
        }

    @app.get("/api/automation/jobs")
    async def api_automation_jobs(request: Request):
        session, error = api_guard(request)
        if error:
            return error
        owner = session["user_id"]
        active_update = repository.active_update_request(owner)
        active_emails = repository.active_email_requests(owner)
        jobs = [job_view(job, active_update, active_emails) for job in repository.list_automation_jobs(owner)]
        return {
            "jobs": jobs,
            "active_update": active_update,
            "scheduler": {
                **scheduler_state(),
                "is_check_running": active_update is not None,
            },
        }

    def _job_payload(data: dict) -> dict:
        kind = str(data.get("kind") or "")
        payload = {}
        if kind == "email":
            manuscript_scope = data.get("manuscript_scope", "starred")
            if manuscript_scope not in {"all", "starred", "working"}:
                raise ValueError("invalid manuscript scope")
            payload = {
                "manuscript_scope": manuscript_scope,
                "delivery_policy": "always" if data.get("delivery_policy") == "always" else "changes_only",
            }
        return {
            "kind": kind,
            "name": str(data.get("name") or "").strip(),
            "cron_expression": str(data.get("cron_expression") or "").strip(),
            "timezone": str(data.get("timezone") or "Asia/Shanghai").strip(),
            "enabled": bool(data.get("enabled", True)),
            "payload": payload,
            "recipients": list(data.get("recipients") or []),
        }

    @app.post("/api/automation/jobs")
    async def api_create_job(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        data = await request.json()
        try:
            cron_next_runs(str(data.get("cron_expression") or ""), str(data.get("timezone") or "Asia/Shanghai"), 1)
        except Exception:
            return JSONResponse({"detail": "Cron 表达式或时区无效"}, status_code=400)
        try:
            job_id = repository.save_automation_job(session["user_id"], _job_payload(data))
        except (ValueError, KeyError):
            return JSONResponse({"detail": "任务参数无效"}, status_code=400)
        return {"success": True, "id": job_id}

    @app.put("/api/automation/jobs/{job_id}")
    async def api_update_job(request: Request, job_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        data = await request.json()
        try:
            cron_next_runs(str(data.get("cron_expression") or ""), str(data.get("timezone") or "Asia/Shanghai"), 1)
        except Exception:
            return JSONResponse({"detail": "Cron 表达式或时区无效"}, status_code=400)
        try:
            repository.save_automation_job(session["user_id"], _job_payload(data), job_id=job_id)
        except LookupError:
            return JSONResponse({"detail": "任务不存在"}, status_code=404)
        except (ValueError, KeyError):
            return JSONResponse({"detail": "任务参数无效"}, status_code=400)
        return {"success": True, "id": job_id}

    @app.patch("/api/automation/jobs/{job_id}/enabled")
    async def api_toggle_job(request: Request, job_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        owner = session["user_id"]
        job = repository.get_automation_job(owner, job_id)
        if not job:
            return JSONResponse({"detail": "任务不存在"}, status_code=404)
        data = await request.json()
        job_data = {
            "kind": job["kind"],
            "name": job["name"],
            "cron_expression": job["cron_expression"],
            "timezone": job["timezone"],
            "enabled": bool(data.get("enabled")),
            "payload": job.get("payload") or {},
            "recipients": job.get("recipients", []),
        }
        repository.save_automation_job(owner, job_data, job_id=job_id)
        return {"success": True, "enabled": bool(data.get("enabled"))}

    @app.post("/api/automation/jobs/{job_id}/run")
    async def api_run_job(request: Request, job_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        owner = session["user_id"]
        job = repository.get_automation_job(owner, job_id)
        if not job:
            return JSONResponse({"detail": "任务不存在"}, status_code=404)
        scheduled_for = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        enqueue = repository.enqueue_run(
            owner,
            job["kind"],
            scheduled_for,
            source="manual",
            job_id=job_id,
            requested_by_user_id=owner,
        )
        item = enqueue["request"]
        return {
            "success": True,
            "status": "queued" if enqueue["created"] or enqueue["added"] else "already_active",
            "added": enqueue["added"],
            "reused": enqueue["reused"],
            "request_id": item["id"],
            "request": repository.get_run_request(owner, item["id"]),
        }

    @app.get("/api/automation/requests/{request_id}")
    async def api_run_request(request: Request, request_id: int):
        session, error = api_guard(request)
        if error:
            return error
        item = repository.get_run_request(session["user_id"], request_id)
        if not item:
            return JSONResponse({"detail": "运行请求不存在"}, status_code=404)
        return {"request": item}

    @app.delete("/api/automation/jobs/{job_id}")
    async def api_delete_job(request: Request, job_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        try:
            deleted = repository.delete_automation_job(session["user_id"], job_id)
        except ValueError:
            return JSONResponse({"detail": "任务仍在运行，请在结束后删除。"}, status_code=409)
        if not deleted:
            return JSONResponse({"detail": "任务不存在"}, status_code=404)
        return {"success": True}

    @app.post("/api/automation/cron-preview")
    async def api_cron_preview(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        data = await request.json()
        try:
            runs = cron_next_runs(str(data.get("cron_expression") or ""), str(data.get("timezone") or "Asia/Shanghai"))
        except Exception:
            return JSONResponse({"detail": "Cron 表达式或时区无效"}, status_code=400)
        return {"next_runs": runs}

    @app.post("/api/automation/reload")
    async def api_reload(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        return {"success": True, "message": "任务列表已刷新；调度器每分钟同步一次设置。"}

    @app.get("/api/automation/runs")
    async def api_runs(request: Request, latest: bool = False):
        session, error = api_guard(request)
        if error:
            return error
        owner = session["user_id"]
        return {
            "runs": repository.list_automation_runs(owner, limit=50, latest=latest),
            "stage_labels": STAGE_LABELS,
            "update_active": bool(repository.active_update_request(owner)),
        }

    @app.post("/api/automation/runs/{run_id}/retry")
    async def retry_failed(request: Request, run_id: int):
        session, error = api_guard(request, write=True)
        if error:
            return error
        if session["is_admin"]:
            return JSONResponse({"detail": "请使用普通用户账号。"}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"expected_ids"}:
                raise ValueError("invalid request")
            queued = repository.retry_failed_update(session["user_id"], run_id, body["expected_ids"])
        except (LookupError, PermissionError):
            return JSONResponse({"detail": "运行记录或期刊已不存在。"}, status_code=404)
        except ValueError:
            return JSONResponse({"detail": "可重试的期刊已变化或无法确认，请刷新列表。"}, status_code=409)
        return JSONResponse(
            {"request_id": queued["request"]["id"], "count": queued["added"], "reused": queued["reused"]},
            status_code=202 if queued["added"] else 200,
        )

    @app.get("/api/automation/smtp")
    async def api_get_smtp(request: Request):
        session, error = api_guard(request)
        if error:
            return error
        smtp = repository.get_user_smtp(session["user_id"]) or {}
        return {
            "source": repository.get_user_smtp_source(session["user_id"]),
            "personal": {
                "host": smtp.get("host", ""),
                "port": smtp.get("port", 587),
                "security_mode": smtp.get("security_mode", "starttls"),
                "username": smtp.get("username", ""),
                "sender_address": smtp.get("sender_address", ""),
                "sender_name": smtp.get("sender_name", ""),
                "connect_timeout_seconds": 20,
                "password_configured": bool(smtp.get("credential_ref")),
                "readiness": "ready" if smtp.get("credential_ref") else "incomplete",
            },
            "system": repository.get_system_smtp_health(),
        }

    @app.put("/api/automation/smtp/source")
    async def api_put_smtp_source(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        data = await request.json()
        source = str(data.get("source") or "")
        old_source = repository.get_user_smtp_source(session["user_id"])
        try:
            repository.set_user_smtp_source(session["user_id"], source)
        except ValueError:
            return JSONResponse({"detail": "发送通道无效"}, status_code=400)
        except Exception as exc:
            if getattr(exc, "error_code", "") == "system_smtp_unavailable":
                return JSONResponse({"detail": "系统发送通道当前不可用，请等待管理员测试通过"}, status_code=409)
            raise
        repository.audit(
            "automation_smtp_source_update",
            "success",
            actor_user_id=session["user_id"],
            metadata={"old_source": old_source, "new_source": source},
        )
        return {"success": True, "source": source}

    @app.put("/api/automation/smtp")
    async def api_put_smtp(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        owner = session["user_id"]
        data = await request.json()
        existing = repository.get_user_smtp(owner) or {}
        try:
            port = int(data.get("port") or 587)
        except (TypeError, ValueError):
            return JSONResponse({"detail": "端口无效"}, status_code=400)
        security_mode = data.get("security_mode") if data.get("security_mode") in {"starttls", "ssl"} else "starttls"
        if not str(data.get("host") or "").strip() or not str(data.get("sender_address") or "").strip():
            return JSONResponse({"detail": "主机与发件地址必填"}, status_code=400)
        repository.save_user_smtp(
            owner,
            {
                "host": str(data.get("host")).strip(),
                "port": port,
                "security_mode": security_mode,
                "username": str(data.get("username") or "").strip(),
                "sender_address": str(data.get("sender_address")).strip(),
                "sender_name": str(data.get("sender_name") or "").strip(),
                "credential_ref": existing.get("credential_ref"),
            },
        )
        return {"success": True}

    @app.put("/api/automation/smtp/password")
    async def api_put_smtp_password(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        owner = session["user_id"]
        data = await request.json()
        password = str(data.get("password") or "")
        if not password:
            return JSONResponse({"detail": "密码不能为空"}, status_code=400)
        if secret_store is None:
            return JSONResponse({"detail": "密钥存储不可用"}, status_code=503)
        existing = repository.get_user_smtp(owner)
        if not existing:
            return JSONResponse({"detail": "请先保存 SMTP 基本设置"}, status_code=400)
        old_credential_ref = existing.get("credential_ref")
        credential_ref = secret_store.write(str(owner), "smtp", password)
        merged = dict(existing)
        merged["credential_ref"] = credential_ref
        try:
            repository.save_user_smtp(owner, merged)
        except Exception:
            secret_store.delete(credential_ref)
            raise
        if old_credential_ref and old_credential_ref != credential_ref:
            try:
                secret_store.delete(old_credential_ref)
            except Exception:
                logger.warning("failed to remove replaced personal SMTP secret")
        return {"success": True}

    @app.post("/api/automation/smtp/test")
    async def api_test_smtp(request: Request):
        session, error = api_guard(request, write=True)
        if error:
            return error
        # A live personal-SMTP send is performed by the automation worker, not this
        # web instance. Report configuration readiness so the UI can guide the user.
        smtp = repository.get_user_smtp(session["user_id"])
        if not smtp or not smtp.get("credential_ref"):
            return JSONResponse({"detail": "请先配置 SMTP 主机与密码"}, status_code=400)
        return {"success": True, "message": "配置有效，实际投递由自动化 worker 执行。"}

    # ===================================================================
    # Public scoped-token API + legacy Shortcut compatibility (fail closed)
    # ===================================================================
    def authenticate_token(request: Request, required_scope: str, *, query_only: bool = True) -> dict | None:
        raw = ""
        if not query_only:
            auth = request.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                raw = auth[7:].strip()
        if query_only and not raw:
            raw = request.query_params.get("api", "")
        if not raw:
            return None
        now = _now_iso()
        with repository.connection() as conn:
            row = conn.execute(
                """SELECT t.id,t.owner_user_id,t.scopes FROM api_tokens t JOIN users u ON u.id=t.owner_user_id
                   WHERE t.token_hash=? AND t.revoked_at IS NULL AND u.is_active=1
                     AND (t.expires_at IS NULL OR t.expires_at>?)""",
                (token_hash(raw), now),
            ).fetchone()
            if not row or required_scope not in set((row["scopes"] or "").split()):
                return None
            conn.execute("UPDATE api_tokens SET last_used_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
        return dict(row)

    @app.get("/starred/email-ack", response_class=HTMLResponse)
    async def email_ack_page(request: Request):
        return templates.TemplateResponse("email_ack.html", {"request": request})

    @app.post("/starred/email-ack/consume")
    async def consume_email_ack(request: Request):
        try:
            data = await request.json()
            raw = str(data.get("token") or "")
        except Exception:
            raw = ""
        if not raw:
            return JSONResponse({"detail": "链接无效或已过期"}, status_code=400)
        now = _now_iso()
        with repository.connection() as conn:
            row = conn.execute(
                "SELECT owner_user_id FROM automation_ack_tokens WHERE token_hash=? AND consumed_at IS NULL AND expires_at>?",
                (token_hash(raw), now),
            ).fetchone()
        if not row:
            return JSONResponse({"detail": "链接无效或已过期"}, status_code=400)
        result = repository.consume_ack_token(row["owner_user_id"], raw)
        if not result:
            return JSONResponse({"detail": "链接无效或已过期"}, status_code=400)
        return result

    continuation_key = hmac.new(
        shortcut_continuation_key or b"",
        b"manuscript-desk/shortcut-continuation/v1",
        hashlib.sha256,
    ).digest()

    def shortcut_response(request: Request, owner: int, manuscript_scope: str = "starred", update_message: str = ""):
        items = repository.email_items(owner, manuscript_scope)
        unread_ids = repository.unread_status_ids(owner, items)
        for item in items:
            item["status_changed"] = item["original_id"] in unread_ids
            first_seen = item.get("status_pair_first_seen_at") or ""
            item["status_pair_first_seen_ago"] = _time_ago(first_seen)
            item["last_checked_ago"] = _time_ago(item.get("recorded_at"), subday=True)
        label = "标星稿件" if manuscript_scope == "starred" else "进行中稿件"
        response = templates.TemplateResponse(
            "shortcut_starred.html",
            {
                "request": request,
                "manuscripts": items,
                "changed_count": len(unread_ids),
                "update_message": update_message,
                "waiting_timeout": False,
                "continuation_url": "",
                "shortcut_title": "Starred" if manuscript_scope == "starred" else "Working",
                "shortcut_label": label,
                "shortcut_empty_message": f"没有{label}",
            },
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def make_continuation(owner: int, request_id: int, token_id: int, update_scope: str) -> str:
        payload = {
            "v": 2,
            "o": owner,
            "r": request_id,
            "t": token_id,
            "s": update_scope,
            "e": int(time.time()) + shortcut_continuation_ttl_seconds,
        }
        encoded = base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ).rstrip(b"=")
        signature = hmac.new(continuation_key, encoded, hashlib.sha256).digest()
        return b".".join((encoded, base64.urlsafe_b64encode(signature).rstrip(b"="))).decode("ascii")

    def read_continuation(raw: str, expected_scope: str) -> tuple[int, int, int, str] | None:
        if not raw or len(raw) > 512 or "." not in raw:
            return None
        encoded_text, signature_text = raw.split(".", 1)
        try:
            encoded = encoded_text.encode("ascii")
            expected = hmac.new(continuation_key, encoded, hashlib.sha256).digest()
            signature = base64.urlsafe_b64decode(signature_text + "=" * (-len(signature_text) % 4))
            if not hmac.compare_digest(signature, expected):
                return None
            payload = json.loads(base64.urlsafe_b64decode(encoded_text + "=" * (-len(encoded_text) % 4)))
            version = payload.get("v")
            if int(payload.get("e", 0)) < int(time.time()):
                return None
            if version == 1:
                scope = "starred"
            elif version == 2 and payload.get("s") in {"starred", "working"}:
                scope = str(payload["s"])
            else:
                return None
            if scope != expected_scope:
                return None
            owner, request_id, token_id = int(payload["o"]), int(payload["r"]), int(payload["t"])
            if owner <= 0 or request_id <= 0 or token_id <= 0:
                return None
            return owner, request_id, token_id, scope
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    def shortcut_rows(item, scope):
        return [row for row in item.get("queue", []) if scope in row["scopes"]]

    async def wait_for_update(request: Request, owner: int, request_id: int, scope: str) -> tuple[dict | None, bool]:
        deadline = time.monotonic() + shortcut_wait_seconds
        while True:
            item = await asyncio.to_thread(repository.get_run_request, owner, request_id)
            if not item or item.get("kind") != "update":
                return None, False
            # Only report results from the authorized scope, even if other work
            # joins the batch. No need to wait for an unrelated slow journal.
            rows = shortcut_rows(item, scope)
            if rows and all(row["state"] not in ("queued", "running") for row in rows):
                summary = update_queue.summarize(rows, scope)
                return {"status": "finished", "result": summary["result"], "summary": summary}, False
            if not item.get("active"):
                if item["payload"].get("update_scope") != scope:
                    return {"status": "cancelled"}, False
                return item, False
            if time.monotonic() >= deadline:
                return item, True
            if await request.is_disconnected():
                return None, False
            await asyncio.sleep(shortcut_poll_seconds)

    def update_result_message(item: dict) -> str:
        status = str(item.get("status") or "")
        result = str(item.get("result") or "")
        summary = item.get("summary") if isinstance(item.get("summary"), dict) else {}

        def count(name: str) -> int:
            value = summary.get(name, 0)
            return value if isinstance(value, int) and value >= 0 else 0

        attempted = count("attempted_journals")
        successful = count("successful_journals")
        failed = count("failed_journals")
        update_scope = str(summary.get("update_scope") or "all")
        noun = (
            "个标星期刊"
            if update_scope == "starred"
            else ("个进行中稿件期刊" if update_scope == "working" else "个期刊")
        )
        if summary.get("reason") == "no_enabled_starred_journals":
            return "标星稿件所在期刊未启用"
        if summary.get("reason") == "no_enabled_working_journals":
            return "进行中稿件所在期刊未启用"
        if count("paused_journals"):
            return f"已更新 {successful} 刊，失败 {failed} 刊，另有 {count('paused_journals')} 刊因账号暂停未查询"
        if status == "cancelled":
            return "更新未完成"
        if status == "failed" or result == "failed":
            if attempted == 0:
                return (
                    "没有标星期刊需要更新"
                    if update_scope == "starred"
                    else ("没有进行中稿件期刊需要更新" if update_scope == "working" else "没有启用的期刊配置")
                )
            return f"更新失败，已完成 {successful}/{attempted} {noun}"
        if result == "partial":
            return f"已更新 {successful}/{attempted} {noun}，{failed} 个失败"
        if result == "no_changes":
            return f"已更新 {successful}/{attempted} {noun}，没有发现变化"
        if result == "success":
            return f"已更新 {successful}/{attempted} {noun}"
        return "更新已结束"

    def shortcut_waiting_response(request: Request, continuation: str, update_scope: str) -> HTMLResponse:
        label = "标星稿件" if update_scope == "starred" else "进行中稿件"
        response = templates.TemplateResponse(
            "shortcut_starred.html",
            {
                "request": request,
                "manuscripts": [],
                "changed_count": 0,
                "update_message": "更新仍在进行",
                "waiting_timeout": True,
                "continuation_url": f"/update_{update_scope}?continue={continuation}",
                "shortcut_title": "Update Starred" if update_scope == "starred" else "Update Working",
                "shortcut_label": label,
                "shortcut_empty_message": f"没有{label}",
            },
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/starred", response_class=HTMLResponse)
    async def shortcut_starred(request: Request):
        token = authenticate_token(request, "starred:read", query_only=True)
        if token is None:
            return HTMLResponse("<h3>链接无效或已失效</h3>", status_code=401)
        return shortcut_response(request, token["owner_user_id"])

    @app.get("/working", response_class=HTMLResponse)
    async def shortcut_working(request: Request):
        token = authenticate_token(request, "working:read", query_only=True)
        if token is None:
            return HTMLResponse("<h3>链接无效或已失效</h3>", status_code=401)
        return shortcut_response(request, token["owner_user_id"], "working")

    async def shortcut_update(request: Request, update_scope: str):
        required_scope = f"{update_scope}:update"
        raw_api = request.query_params.get("api", "")
        raw_continuation = request.query_params.get("continue", "")
        if bool(raw_api) == bool(raw_continuation):
            return HTMLResponse("<h3>链接无效或已失效</h3>", status_code=401)
        if raw_continuation:
            target = read_continuation(raw_continuation, update_scope)
            if target is None:
                return HTMLResponse("<h3>链接无效或已失效</h3>", status_code=401)
            owner, request_id, token_id, _ = target
            with repository.connection() as conn:
                token_row = conn.execute(
                    """SELECT 1 FROM api_tokens t JOIN users u ON u.id=t.owner_user_id
                       WHERE t.id=? AND t.owner_user_id=? AND t.revoked_at IS NULL
                         AND (t.expires_at IS NULL OR t.expires_at>?)
                         AND (' ' || t.scopes || ' ') LIKE ? AND u.is_active=1""",
                    (token_id, owner, _now_iso(), f"% {required_scope} %"),
                ).fetchone()
            current = await asyncio.to_thread(repository.get_run_request, owner, request_id)
            if (
                not token_row
                or not current
                or current.get("kind") != "update"
                or (current["payload"].get("update_scope") != update_scope and not shortcut_rows(current, update_scope))
            ):
                return HTMLResponse("<h3>链接无效或已失效</h3>", status_code=401)
        else:
            token = authenticate_token(request, required_scope, query_only=True)
            if token is None:
                return HTMLResponse("<h3>链接无效或已失效</h3>", status_code=401)
            owner = token["owner_user_id"]
            target_method = (
                repository.starred_update_target if update_scope == "starred" else repository.working_update_target
            )
            target = await asyncio.to_thread(target_method, owner)
            count_key = "starred_manuscript_count" if update_scope == "starred" else "working_manuscript_count"
            label = "标星" if update_scope == "starred" else "进行中"
            if target[count_key] == 0:
                return shortcut_response(request, owner, update_scope, f"没有{label}稿件需要更新")
            config_ids = target["enabled_journal_config_ids"]
            if not config_ids:
                return shortcut_response(request, owner, update_scope, f"{label}稿件所在期刊未启用")
            scheduled_for = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            enqueue = await asyncio.to_thread(
                repository.enqueue_run,
                owner,
                "update",
                scheduled_for,
                "manual",
                None,
                owner,
                payload={"update_scope": update_scope, "journal_config_ids": config_ids},
            )
            request_id = enqueue["request"]["id"]
            token_id = token["id"]
        item, timed_out = await wait_for_update(request, owner, request_id, update_scope)
        if item is None:
            return HTMLResponse("<h3>更新状态不可用</h3>", status_code=503)
        continuation = raw_continuation or make_continuation(owner, request_id, token_id, update_scope)
        if timed_out:
            return shortcut_waiting_response(request, continuation, update_scope)
        message = update_result_message(item)
        if not raw_continuation and "enqueue" in locals() and enqueue.get("coverage") == "superset":
            message = f"已复用本轮查询；{message}"
        return shortcut_response(request, owner, update_scope, message)

    @app.get("/update_starred", response_class=HTMLResponse)
    @app.get("/renew_starred", response_class=HTMLResponse, include_in_schema=False)
    async def shortcut_update_starred(request: Request):
        return await shortcut_update(request, "starred")

    @app.get("/update_working", response_class=HTMLResponse)
    async def shortcut_update_working(request: Request):
        return await shortcut_update(request, "working")

    # The dedicated Shortcut capability intentionally excludes acknowledgement.
    @app.get("/starred/ack", response_class=HTMLResponse)
    async def legacy_starred_ack(request: Request):
        return HTMLResponse("<h3>此快捷指令没有标记已读权限</h3>", status_code=403)

    @app.get("/starred/ack-all", response_class=HTMLResponse)
    async def legacy_starred_ack_all(request: Request):
        return HTMLResponse("<h3>此快捷指令没有标记已读权限</h3>", status_code=403)
