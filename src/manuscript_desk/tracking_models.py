from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum

from .tracking_policy import is_scholarone_draft


class TrackingErrorCode(str, Enum):
    BROWSER_START_FAILED = "browser_start_failed"
    BROWSER_TAB_CRASHED = "browser_tab_crashed"
    BROWSER_TIMEOUT = "browser_timeout"
    CREDENTIALS_UNAVAILABLE = "credentials_unavailable"
    EMPTY_RESULT_ANOMALY = "empty_result_anomaly"
    PROVIDER_LOGIN_FAILED = "provider_login_failed"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    UNSAFE_PROVIDER_REDIRECT = "unsafe_provider_redirect"
    TRACKING_FAILED = "tracking_failed"
    PERSISTENCE_CONFLICT = "persistence_conflict"


# Fixed, non-sensitive troubleshooting categories. These never carry provider
# markup, selector text, URLs, credentials, or exception detail; they only name
# a stable failure shape so operators can tell availability, authentication, and
# provider-layout regressions apart.
class TrackingDiagnosticCode(str, Enum):
    PROVIDER_ENTRY_DENIED = "provider_entry_denied"
    PROVIDER_LOGIN_DENIED = "provider_login_denied"
    PROVIDER_ACCESS_DENIED = "provider_access_denied"
    PROVIDER_RATE_LIMITED = "provider_rate_limited"
    PROVIDER_LOGIN_VERIFICATION = "provider_login_verification"
    PROVIDER_LOGIN_REJECTED = "provider_login_rejected"
    PROVIDER_LOGIN_FORM_TIMEOUT = "provider_login_form_timeout"
    PROVIDER_LOGIN_RESPONSE_TIMEOUT = "provider_login_response_timeout"
    PROVIDER_LOGIN_PAGE_UNAVAILABLE = "provider_login_page_unavailable"
    PROVIDER_AUTHOR_DASHBOARD_UNAVAILABLE = "provider_author_dashboard_unavailable"
    PROVIDER_AUTHOR_MENU_CHANGED = "provider_author_menu_changed"
    PROVIDER_FOLDER_STRUCTURE_CHANGED = "provider_folder_structure_changed"
    PROVIDER_TABLE_HEADERS_CHANGED = "provider_table_headers_changed"
    PROVIDER_ROW_DATA_INCOMPLETE = "provider_row_data_incomplete"


class SafeTrackingError(RuntimeError):
    """Tracking failure whose public representation is a fixed, non-sensitive code."""

    error_code: TrackingErrorCode = TrackingErrorCode.TRACKING_FAILED

    def __init__(self, diagnostic_code: TrackingDiagnosticCode | str | None = None) -> None:
        super().__init__(self.error_code.value)
        self.diagnostic_code = (
            diagnostic_code.value if isinstance(diagnostic_code, TrackingDiagnosticCode) else (diagnostic_code or "")
        )


class BrowserTabCrashedError(SafeTrackingError):
    error_code = TrackingErrorCode.BROWSER_TAB_CRASHED


class BrowserTimeoutError(SafeTrackingError):
    error_code = TrackingErrorCode.BROWSER_TIMEOUT


class CredentialsUnavailableError(SafeTrackingError):
    error_code = TrackingErrorCode.CREDENTIALS_UNAVAILABLE


class ProviderLoginError(SafeTrackingError):
    error_code = TrackingErrorCode.PROVIDER_LOGIN_FAILED


class ProviderUnavailableError(SafeTrackingError):
    error_code = TrackingErrorCode.PROVIDER_UNAVAILABLE


class ProviderContractError(SafeTrackingError):
    """Deterministic provider layout/data-contract regression; never retried."""

    error_code = TrackingErrorCode.TRACKING_FAILED


_BROWSER_CRASH_SIGNATURES = (
    "tab crashed",
    "session deleted because of page crash",
    "session deleted as the browser has closed the connection",
    "invalid session id",
    "chrome not reachable",
    "disconnected: not connected to devtools",
    "disconnected: unable to receive message from renderer",
    "target frame detached",
)


def is_browser_tab_crash(exc: BaseException) -> bool:
    """Recognize Selenium/Chrome terminal tab and session failures."""

    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        detail = str(current).casefold()
        if any(signature in detail for signature in _BROWSER_CRASH_SIGNATURES):
            return True
        current = current.__cause__ or current.__context__
    return False


def raise_if_browser_tab_crashed(exc: BaseException) -> None:
    if isinstance(exc, BrowserTabCrashedError):
        raise exc
    if is_browser_tab_crash(exc):
        raise BrowserTabCrashedError() from exc


@dataclass
class ManuscriptSnapshot:
    """Provider-neutral manuscript snapshot returned by a tracker."""

    provider: str
    journal_config_id: int | None
    journal: str
    manuscript_id: str
    original_id: str
    source_original_id: str
    version_number: int
    title: str
    author_role: str = "unknown"
    authorship: str = ""
    status_text: str = ""
    status: str = ""
    detailed_status: str = ""
    submitted_date: str = ""
    decision_date: str = ""
    status_date: str = ""
    final_disposition: str = ""
    workflow_folder: str = ""
    SE_or_DE: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def unique_manuscript_snapshots(records: list[dict], *, provider: str | None = None) -> list[dict]:
    """Validate a journal batch and retain its first observation of each revision."""
    unique = {}
    for record in records:
        if not isinstance(record, dict) or any(
            not isinstance(record.get(key), str) or not record[key].strip() for key in ("original_id", "manuscript_id")
        ):
            raise ValueError("invalid manuscript result")
        # Filter before deduplication: an unsubmitted row must not win over
        # a real submission returned by another author queue.
        if (provider or record.get("provider")) == "scholarone" and is_scholarone_draft(
            record["manuscript_id"], record.get("status", "")
        ):
            continue
        key = (record["original_id"], record["manuscript_id"])
        unique.setdefault(key, record)
    return list(unique.values())


@dataclass
class JournalTrackResult:
    """Outcome for one configured journal."""

    journal_name: str
    provider: str
    journal_config_id: int | None
    success: bool
    manuscripts: list[dict] = field(default_factory=list)
    outcome: str = ""
    error_code: str = ""
    error_message: str = ""
    diagnostic_code: str = ""
    elapsed_seconds: float = 0.0
    retry_count: int = 0

    @property
    def manuscripts_found(self) -> int:
        return len(self.manuscripts)

    def to_dict(self) -> dict:
        return {
            "journal_name": self.journal_name,
            "provider": self.provider,
            "journal_config_id": self.journal_config_id,
            "success": self.success,
            "manuscripts": self.manuscripts,
            "manuscripts_found": self.manuscripts_found,
            "outcome": self.outcome,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "diagnostic_code": self.diagnostic_code,
            "elapsed_seconds": self.elapsed_seconds,
            "retry_count": self.retry_count,
        }
