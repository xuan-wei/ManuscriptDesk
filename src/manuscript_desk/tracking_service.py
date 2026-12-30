import logging
import os
import random
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass

from .automation_summaries import safe_stage
from .browser_engines import MAX_WORKERS, PROVIDERS, environment_engine, resolve_engine
from .browser_factory import BrowserLaunchError
from .browser_pool import BROWSERS, CONTEXTS, BrowserPool, PoolStopped
from .credentials import resolve_tenant_credentials
from .playwright_trackers import PooledTracker
from .provider_pacing import ProviderPacing
from .repository import Repository
from .secrets_store import SecretStore
from .tracking_models import (
    BrowserTimeoutError,
    CredentialsUnavailableError,
    JournalTrackResult,
    ProviderContractError,
    SafeTrackingError,
    TrackingDiagnosticCode,
    TrackingErrorCode,
    is_browser_tab_crash,
    unique_manuscript_snapshots,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TenantRunContext:
    owner_user_id: int
    requested_by_user_id: int
    request_id: int | None = None
    run_id: int | None = None

    def __post_init__(self):
        if self.owner_user_id <= 0 or self.requested_by_user_id != self.owner_user_id:
            raise PermissionError("tenant run context must be owner-scoped")


def _safe_config(config: Mapping) -> dict:
    return {
        key: config.get(key)
        for key in (
            "id",
            "provider",
            "journal_name",
            "journal_url",
            "short_name",
            "username",
            "site_key",
            "credential_ref",
        )
    }


def _tracking_error_code(exc: Exception) -> str:
    if isinstance(exc, BrowserLaunchError):
        return TrackingErrorCode.BROWSER_START_FAILED.value
    if isinstance(exc, SafeTrackingError):
        return exc.error_code.value
    if is_browser_tab_crash(exc):
        return TrackingErrorCode.BROWSER_TAB_CRASHED.value
    return TrackingErrorCode.TRACKING_FAILED.value


def _tracking_diagnostic_code(exc: Exception) -> str:
    if isinstance(exc, SafeTrackingError):
        return getattr(exc, "diagnostic_code", "") or ""
    return ""


_TEMPORARY_LOGIN_DIAGNOSTICS = {
    TrackingDiagnosticCode.PROVIDER_LOGIN_PAGE_UNAVAILABLE.value,
    TrackingDiagnosticCode.PROVIDER_LOGIN_FORM_TIMEOUT.value,
    TrackingDiagnosticCode.PROVIDER_LOGIN_RESPONSE_TIMEOUT.value,
}


def _retryable_tracking_failure(exc: Exception, error_code: str) -> bool:
    """Retry transient transport/login waits, never credential or access decisions."""
    diagnostic = _tracking_diagnostic_code(exc)
    if diagnostic in {
        TrackingDiagnosticCode.PROVIDER_LOGIN_REJECTED.value,
        TrackingDiagnosticCode.PROVIDER_LOGIN_VERIFICATION.value,
        TrackingDiagnosticCode.PROVIDER_LOGIN_DENIED.value,
        TrackingDiagnosticCode.PROVIDER_ACCESS_DENIED.value,
        TrackingDiagnosticCode.PROVIDER_ENTRY_DENIED.value,
        TrackingDiagnosticCode.PROVIDER_RATE_LIMITED.value,
    }:
        return False
    if error_code in {
        TrackingErrorCode.BROWSER_START_FAILED.value,
        TrackingErrorCode.BROWSER_TAB_CRASHED.value,
        TrackingErrorCode.BROWSER_TIMEOUT.value,
        TrackingErrorCode.PROVIDER_UNAVAILABLE.value,
    }:
        return True
    return error_code == TrackingErrorCode.PROVIDER_LOGIN_FAILED.value and diagnostic in _TEMPORARY_LOGIN_DIAGNOSTICS


def _integrity_category(exc: sqlite3.IntegrityError) -> str:
    return {
        "SQLITE_CONSTRAINT_UNIQUE": "unique",
        "SQLITE_CONSTRAINT_PRIMARYKEY": "unique",
        "SQLITE_CONSTRAINT_FOREIGNKEY": "foreign_key",
        "SQLITE_CONSTRAINT_NOTNULL": "not_null",
        "SQLITE_CONSTRAINT_CHECK": "check",
    }.get(getattr(exc, "sqlite_errorname", None), "other_integrity")


def _configured_max_workers(value: int | None, engine=None) -> int:
    engine = engine or environment_engine()
    # The executor serves both engines. Playwright has its own admission limit.
    ceiling = MAX_WORKERS
    default = 6 if engine == "playwright" else 2
    if value is None:
        try:
            value = int(os.getenv("MANUSCRIPT_DESK_MAX_BROWSER_WORKERS", str(default)))
        except ValueError:
            value = default
    return max(1, min(default if isinstance(value, bool) else int(value), ceiling))


class TrackingService:
    """Owner-bound queries; the service, not individual trackers, owns the browser pool."""

    def __init__(
        self,
        repository: Repository,
        secret_store: SecretStore,
        max_workers: int | None = None,
        provider_factory: Callable[[str, bool], object] | None = None,
    ):
        self.repository = repository
        self.secret_store = secret_store
        self._stop = threading.Event()
        self.engine = "custom" if provider_factory is not None else environment_engine()
        self.max_workers = _configured_max_workers(max_workers, self.engine)
        # BrowserPool starts lazily. A Selenium default must not disable per-journal Playwright.
        self.pool = self._new_pool()
        self.provider_factory = provider_factory
        self.pacing = ProviderPacing(self._stop, self.max_workers)

    def _new_pool(self):
        return BrowserPool(min(self.max_workers, BROWSERS * CONTEXTS)) if self.engine != "custom" else None

    def _provider(self, provider, engine, headless):
        if self.provider_factory:
            return self.provider_factory(provider, headless)
        adapter = PROVIDERS[provider].adapters[engine]
        if engine == "playwright":
            return PooledTracker(self.pool, adapter, headless)
        return adapter(headless=headless)

    def close(self):
        self._stop.set()
        if self.pool:
            self.pool.close()

    def restart(self):
        if self._stop.is_set():
            self.pool = self._new_pool()
            self._stop.clear()

    def _track_one(self, context: TenantRunContext, config: Mapping, headless: bool) -> dict:
        provider = config.get("provider") or "scholarone"
        with self.pacing.slot(context.owner_user_id, provider, config["rule"], config["effective_engine"]):
            result = self._attempt_journal(context, config, headless)
            result["engine"] = config["effective_engine"]
            return result

    def _attempt_journal(self, context, config, headless):
        started = time.monotonic()
        safe = _safe_config(config)
        provider = safe.get("provider") or "scholarone"
        try:
            credentials = resolve_tenant_credentials(safe, context.owner_user_id, self.secret_store)
        except Exception as exc:
            return self._failed_result(context, safe, provider, CredentialsUnavailableError(), started)

        primary = []
        for attempt in range(2):
            if self._stop.is_set():
                raise PoolStopped()
            if attempt and self.engine != "custom":
                delay = random.uniform(3, 5) if provider == "scholarone" else random.uniform(5, 10)
                if self._stop.wait(delay):
                    raise PoolStopped()
            tracker = None
            try:
                tracker = self._provider(provider, config["effective_engine"], headless)
                manuscripts = unique_manuscript_snapshots(tracker.fetch(safe, credentials), provider=provider)
                verified_empty = not manuscripts and bool(getattr(tracker, "verified_empty", False))
                has_existing = (
                    verified_empty
                    and safe.get("id") is not None
                    and self.repository.has_journal_manuscripts(context.owner_user_id, int(safe["id"]))
                )
                ok = bool(manuscripts) or (verified_empty and not has_existing)
                outcome = "complete" if manuscripts else ("verified_empty" if ok else "anomalous_empty")
                return JournalTrackResult(
                    safe.get("journal_name") or "",
                    provider,
                    safe.get("id"),
                    ok,
                    manuscripts,
                    outcome=outcome,
                    error_code="" if ok else TrackingErrorCode.EMPTY_RESULT_ANOMALY.value,
                    retry_count=attempt,
                    elapsed_seconds=time.monotonic() - started,
                ).to_dict()
            except PoolStopped:
                raise
            except Exception as exc:
                error_code = _tracking_error_code(exc)
                stage = safe_stage(getattr(tracker, "stage", None))
                if (
                    provider == "scholarone"
                    and stage in ("coauthor_switch", "coauthor_list")
                    and isinstance(exc, (BrowserTimeoutError, ProviderContractError))
                ):
                    # Keep only confirmed primary observations, never a partial coauthor table.
                    primary = getattr(tracker, "primary_snapshots", []) or primary
                if attempt == 0 and _retryable_tracking_failure(exc, error_code):
                    logger.warning(
                        "tenant %s journal %s attempt %s failed with %s stage=%s; retrying with a fresh session",
                        context.owner_user_id,
                        safe.get("id"),
                        attempt + 1,
                        error_code,
                        stage or "unknown",
                    )
                    continue
                result = self._failed_result(context, safe, provider, exc, started, attempt, stage)
                if primary and error_code not in ("unsafe_provider_redirect", "provider_login_failed"):
                    result.update(outcome="primary_only", manuscripts=primary, manuscripts_found=len(primary))
                return result
            finally:
                if tracker:
                    try:
                        tracker.close()
                    except Exception:
                        logger.warning("provider close failed for tenant %s", context.owner_user_id)
        raise AssertionError("unreachable")

    @staticmethod
    def _failed_result(
        context: TenantRunContext,
        safe: Mapping,
        provider: str,
        exc: Exception,
        started: float,
        retry_count: int = 0,
        stage: str = "",
    ) -> dict:
        error_code = _tracking_error_code(exc)
        logger.error(
            "tenant %s journal %s tracking failed: type=%s code=%s stage=%s",
            context.owner_user_id,
            safe.get("id"),
            type(exc).__name__,
            error_code,
            stage or "unknown",
        )
        result = JournalTrackResult(
            safe.get("journal_name") or "",
            provider,
            safe.get("id"),
            False,
            error_code=error_code,
            diagnostic_code=_tracking_diagnostic_code(exc),
            retry_count=retry_count,
            elapsed_seconds=time.monotonic() - started,
        ).to_dict()
        if stage:
            result["failure_stage"] = stage
        return result

    def _persist(self, context: TenantRunContext, config: Mapping, result: Mapping) -> None:
        config_id = int(config["id"])
        if result.get("success") or result.get("outcome") == "primary_only":
            manuscripts = list(result.get("manuscripts", []))
            outcome = str(result.get("outcome") or ("complete" if manuscripts else "anomalous_empty"))
        else:
            manuscripts = []
            outcome = "failed"
        self.repository.persist_journal_result(
            context.owner_user_id,
            config_id,
            {
                "success": bool(result.get("success")),
                "outcome": outcome,
                "manuscripts": manuscripts,
                "error_code": result.get("error_code") or ("tracking_failed" if not result.get("success") else ""),
            },
        )

    def _batch_results(self, executor, context, configs, headless):
        # Do not fill the executor with workers waiting behind the same provider.
        pending = {}
        while configs or pending:
            policy = self.repository.update_policy(context.owner_user_id, self.max_workers)
            counts = Counter(c["provider"] for c in pending.values())
            engines = Counter(c["effective_engine"] for c in pending.values())
            for config in configs.copy():
                if len(pending) >= policy["max_workers"]:
                    break
                name = config["provider"]
                rule = policy["providers"][name]
                engine = resolve_engine(config, policy)
                if not self.pacing.available(
                    context.owner_user_id,
                    name,
                    rule,
                    counts[name],
                    len(pending),
                    counts[name],
                    engine,
                    engines[engine],
                    len(pending),
                ):
                    continue
                configs.remove(config)
                target = dict(config, rule=rule, effective_engine=engine)
                pending[executor.submit(self._track_one, context, target, headless)] = target
                self.pacing.dispatched(name)
                counts[name] += 1
                engines[engine] += 1
            if not pending:
                if self._stop.wait(0.1):
                    raise PoolStopped()
                continue
            done, _ = wait(pending, timeout=0.4, return_when=FIRST_COMPLETED)
            for future in done:
                yield pending.pop(future), future.result()

    def track_journals(
        self, context: TenantRunContext, journal_configs: Sequence[Mapping] | None = None, headless: bool = True
    ) -> dict:
        configs = list(
            journal_configs
            if journal_configs is not None
            else self.repository.list_journal_configs(context.owner_user_id, enabled_only=True)
        )
        # Reject injected/cross-tenant IDs before workers or secret resolution run.
        owned = {row["id"]: row for row in self.repository.list_journal_configs(context.owner_user_id)}
        if any(config.get("id") not in owned for config in configs):
            raise PermissionError("journal configuration does not belong to tenant")
        if not configs:
            return {
                "success": False,
                "result": "failed",
                "error": "no_enabled_journals",
                "total_manuscripts": 0,
                "attempted_journals": 0,
                "successful_journals": 0,
                "failed_journals": 0,
                "results": {},
                "journal_results": [],
            }
        results = []
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(configs))) as executor:
            targets = [owned[c["id"]] for c in configs]
            for config, result in self._batch_results(executor, context, targets, headless):
                try:
                    self._persist(context, config, result)
                except (sqlite3.IntegrityError, LookupError) as exc:
                    # The journal transaction has rolled back. Keep collecting
                    # other journals rather than losing their completed results.
                    logger.error(
                        "tenant %s journal %s persistence failed: code=persistence_conflict category=%s",
                        context.owner_user_id,
                        config["id"],
                        _integrity_category(exc) if isinstance(exc, sqlite3.IntegrityError) else "config_unavailable",
                    )
                    result = JournalTrackResult(
                        config.get("journal_name") or "",
                        config.get("provider") or "scholarone",
                        config["id"],
                        False,
                        error_code=TrackingErrorCode.PERSISTENCE_CONFLICT.value,
                        elapsed_seconds=result.get("elapsed_seconds", 0.0),
                        retry_count=result.get("retry_count", 0),
                    ).to_dict()
                    try:
                        self._persist(context, config, result)
                    except (sqlite3.IntegrityError, LookupError):
                        logger.error(
                            "tenant %s journal %s persistence failure log unavailable",
                            context.owner_user_id,
                            config["id"],
                        )
                results.append(result)
        successful = sum(bool(result.get("success")) for result in results)
        attempted = len(results)
        failed = attempted - successful
        total_manuscripts = sum(len(result.get("manuscripts", [])) for result in results)
        if successful == 0 and not total_manuscripts:
            outcome = "failed"
        elif failed:
            outcome = "partial"
        elif total_manuscripts == 0:
            outcome = "no_changes"
        else:
            outcome = "success"
        return {
            "success": successful > 0,
            "result": outcome,
            "error": next((r.get("error_code") for r in results if not r.get("success")), None),
            "total_manuscripts": total_manuscripts,
            "attempted_journals": attempted,
            "successful_journals": successful,
            "failed_journals": failed,
            "results": {r["journal_name"]: r.get("manuscripts", []) for r in results},
            "journal_results": results,
            "automatic_retries": sum(r.get("retry_count", 0) for r in results),
            "recovered_journals": sum(1 for r in results if r.get("retry_count") and r.get("success")),
        }
