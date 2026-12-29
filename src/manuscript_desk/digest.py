"""Email presentation only. Snapshot annotations never participate in delivery or read state."""

import html
import re
from zoneinfo import ZoneInfo

from .submission_dates import parse_submission_date


def digest_heading(total: int, changed: int) -> tuple[str, str]:
    if changed == total:
        summary = f"{changed} 篇稿件有新状态"
        return summary, f"本次有 {changed} 篇稿件出现未读新状态。"
    if not changed:
        return f"{total} 篇稿件，暂无新状态", f"本次共 {total} 篇稿件，暂无未读新状态。"
    return f"{total} 篇稿件，{changed} 篇有新状态", f"本次共 {total} 篇稿件，其中 {changed} 篇有未读新状态。"


def _editor(row):
    # The trackers store one editor name without a role. Only label it SE/DE
    # when the original status cell associates that exact name with the role.
    name = " ".join((row.get("editor") or "").split())
    if not name or name.casefold() in {"n/a", "none", "unknown", "-", "—"}:
        return None
    raw = " ".join((row.get("status_text") or "").split())
    match = re.search(r"\b(SE|DE)\s*[:：]\s*" + re.escape(name) + r"(?=\s|$)", raw, re.I)
    role = match[1].upper() if match else "负责编辑"
    if name.casefold() in {"not assigned", "unassigned", "未分配"}:
        name = "未分配"
    return role, name


def _editor_line(item, previous):
    current = _editor(item)
    prior = _editor(previous) if previous else None
    if not current:
        if prior and prior[1] != "未分配":
            return f"上一状态的{prior[0]}：{prior[1]}（当前未显示）"
        return ""
    role, name = current
    if prior and prior != current:
        if prior[0] == role:
            return f"{role}：{prior[1]} → {name}"
        return f"此前 {prior[0]}：{prior[1]} → 当前 {role}：{name}"
    return f"{role}：{name}" if name != "未分配" else ""


def _label(row):
    return row.get("detailed_status") or row.get("status") or "未知状态"


def format_transition(item, transition, zone: ZoneInfo, colors: tuple[str, str]) -> tuple[list[str], str]:
    """Use identical observations in the plain-text and HTML parts."""
    previous = transition.get("previous")
    status = _label(item)
    lines = []
    fragments = []
    if previous:
        prior = _label(previous)
        if previous["manuscript_id"] != item["manuscript_id"]:
            prior = f"{prior}（{previous['manuscript_id']}）"
        lines.append(f"上一状态：{prior}")
        fragments.append(f'<span style="color:#57534e;">{html.escape(prior)}&nbsp; → </span>')
    lines.append(f"当前状态：{status}")
    fg, bg = colors
    fragments.append(
        f'<span style="display:inline-block;padding:5px 10px;border-radius:999px;background:{bg};color:{fg};font-weight:700;">{html.escape(status)}</span>'
    )
    editor = _editor_line(item, previous)
    if editor:
        lines.append(editor)
        fragments.append(f'<div style="margin-top:9px;font-weight:600;color:#352d63;">{html.escape(editor)}</div>')
    seen = parse_submission_date(transition.get("observed"))
    if seen:
        when = f"首次发现当前状态：{seen.astimezone(zone):%Y-%m-%d %H:%M}（{zone.key}）"
        lines.append(when)
        fragments.append(f'<div style="margin-top:5px;font-size:12px;color:#78716c;">{html.escape(when)}</div>')
    return lines, "".join(fragments)
