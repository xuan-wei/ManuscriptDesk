"""Compact journal checkpoints inside an owner-scoped update request.

Only config IDs, timestamps, scope tags, counts and allowlisted result codes
belong here. Credentials, manuscript data and provider text never enter the queue.
"""

from datetime import datetime, timezone

from .automation_summaries import _safe_diagnostic, _safe_error, safe_stage


def target_ids(conn, owner, payload):
    if payload["update_scope"] == "all":
        return [
            r[0]
            for r in conn.execute(
                "SELECT id FROM journal_configs WHERE owner_user_id=? AND enabled=1 ORDER BY id", (owner,)
            )
        ]
    return payload["journal_config_ids"]


def extend(payload, scope, ids):
    queue = payload.setdefault("queue", [])
    by_id = {row["journal_config_id"]: row for row in queue}
    added = 0
    for config_id in ids:
        row = by_id.get(config_id)
        if row is None:
            row = {"journal_config_id": config_id, "state": "queued", "scopes": []}
            queue.append(row)
            by_id[config_id] = row
            added += 1
        if scope not in row["scopes"]:
            row["scopes"].append(scope)
    if scope == "journal" and payload["update_scope"] == "journal" and len(queue) > 1:
        payload["update_scope"] = "selected"
    elif added and scope != payload["update_scope"]:
        payload["update_scope"] = "mixed"
    if payload["update_scope"] != "all":
        payload["journal_config_ids"] = sorted(by_id)
    return added


def ensure_queue(conn, owner, payload):
    # Upgrade older queued requests lazily, without re-expanding an existing snapshot.
    if "queue" not in payload:
        extend(payload, payload["update_scope"], target_ids(conn, owner, payload))
    return payload["queue"]


def complete(row, result, found):
    ok = bool(result.get("success"))
    row.update(
        state="success" if ok else "failed",
        success=ok,
        finished_at=datetime.now(timezone.utc).isoformat(),
        manuscripts_found=found,
        retry_count=int(result.get("retry_count") == 1),
    )
    if not ok:
        if found and result.get("outcome") == "primary_only":
            row["primary_saved"] = found
        row["error_code"] = _safe_error(result.get("error_code")) or "tracking_failed"
        row["diagnostic_code"] = _safe_diagnostic(result.get("diagnostic_code"))
        if stage := safe_stage(result.get("failure_stage")):
            row["failure_stage"] = stage


def summarize(queue, scope):
    results = [r for r in queue if r["state"] in ("success", "failed")]
    failed = [r for r in results if not r["success"]]
    successful = len(results) - len(failed)
    total = sum(r["manuscripts_found"] for r in results)
    paused = [r for r in queue if r["state"] == "paused"]
    if failed or paused:
        outcome = "partial" if successful or total else "failed"
    else:
        outcome = "success" if total else "no_changes"
    summary = {
        "result": outcome,
        "update_scope": scope,
        "requested_journals": len(queue),
        "attempted_journals": len(results),
        "skipped_disabled_journals": sum(r["state"] == "skipped" for r in queue),
        "successful_journals": successful,
        "failed_journals": len(failed),
        "total_manuscripts": total,
        "automatic_retries": sum(r["retry_count"] for r in results),
        "recovered_journals": sum(r["retry_count"] for r in results if r["success"]),
        "journal_results": results,
    }
    if paused:
        summary["paused_journals"] = len(paused)
        summary["paused_results"] = paused
    if failed:
        summary["error"] = failed[0]["error_code"]
    elif paused:
        summary["error"] = "provider_paused"
    elif not results:
        summary["reason"] = {"journal": "no_enabled_journal", "all": "no_enabled_journals"}.get(
            scope, f"no_enabled_{scope}_journals"
        )
    return summary
