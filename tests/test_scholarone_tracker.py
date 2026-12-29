import pytest
from selenium.common.exceptions import WebDriverException

from manuscript_desk.credentials import Credentials
from manuscript_desk.provider_origins import UnsafeNavigationError
from manuscript_desk.scholarone_tracker import ManuscriptStatus, ScholarOneTracker
from manuscript_desk.tracking_models import BrowserTabCrashedError, ProviderLoginError


class Field:
    def __init__(self):
        self.values = []

    def clear(self):
        pass

    def send_keys(self, value):
        self.values.append(value)


class LoginButton:
    def __init__(self, driver, redirect=None):
        self.driver = driver
        self.redirect = redirect

    def click(self):
        if self.redirect:
            self.driver.current_url = self.redirect


class FakeDriver:
    def __init__(self, redirect_after_submit=None):
        self.current_url = ""
        self.redirect_after_submit = redirect_after_submit
        self.username = Field()
        self.password = Field()

    def execute_script(self, script, *elements):
        if elements:
            return [self.current_url] + [None] * len(elements)
        return getattr(self, "outcome", None) if self.username.values else None

    def get(self, value):
        self.current_url = value

    def find_element(self, _by, value):
        if value == "PASSWORD":
            return self.password
        if value == "logInButton":
            return LoginButton(self, self.redirect_after_submit)
        raise AssertionError(value)


class ImmediateWait:
    def __init__(self, driver, _timeout):
        self.driver = driver

    def until(self, _condition):
        if not self.driver.username.values:
            return self.driver.username
        return object()


def tracker_with_driver(driver):
    tracker = ScholarOneTracker.__new__(ScholarOneTracker)
    tracker.driver = driver
    tracker.headless = True
    tracker.db_manager = None
    return tracker


def test_login_canonicalizes_legacy_http_and_validates_before_credentials(monkeypatch):
    driver = FakeDriver()
    tracker = tracker_with_driver(driver)
    monkeypatch.setattr("manuscript_desk.scholarone_tracker.WebDriverWait", ImmediateWait)

    assert tracker.login_to_journal("http://MC.manuscriptcentral.com/JOURNAL", "user", "secret") is True
    assert driver.current_url == "https://mc.manuscriptcentral.com/JOURNAL"
    assert driver.username.values == ["user"]
    assert driver.password.values == ["secret"]


def test_login_rejects_unsafe_redirect_before_password_submission(monkeypatch):
    driver = FakeDriver(redirect_after_submit="https://evil.example.test/login")
    tracker = tracker_with_driver(driver)
    monkeypatch.setattr("manuscript_desk.scholarone_tracker.WebDriverWait", ImmediateWait)

    with pytest.raises(UnsafeNavigationError, match="unsafe_provider_redirect"):
        tracker.login_to_journal("https://mc.manuscriptcentral.com/JOURNAL", "user", "secret")


def test_login_does_not_swallow_browser_tab_crash(monkeypatch):
    class CrashedDriver(FakeDriver):
        def get(self, _value):
            raise WebDriverException("session deleted because of page crash")

    tracker = tracker_with_driver(CrashedDriver())
    monkeypatch.setattr("manuscript_desk.scholarone_tracker.WebDriverWait", ImmediateWait)

    with pytest.raises(BrowserTabCrashedError, match="browser_tab_crashed"):
        tracker.login_to_journal("https://mc.manuscriptcentral.com/JOURNAL", "user", "secret")


def test_fetch_uses_typed_safe_login_error(monkeypatch):
    tracker = tracker_with_driver(FakeDriver())
    monkeypatch.setattr(tracker, "login_to_journal", lambda *_args: False)

    with pytest.raises(ProviderLoginError, match="provider_login_failed"):
        tracker.fetch(
            {"journal_url": "https://mc.manuscriptcentral.com/JOURNAL", "journal_name": "Journal"},
            Credentials("user", "secret"),
        )


@pytest.mark.parametrize("landing", ["Submitted Manuscripts", "Manuscripts with Decisions"])
def test_primary_dashboard_collects_both_queues(monkeypatch, landing):
    class Link:
        def __init__(self, text):
            self.text = text

        def is_displayed(self):
            return True

        def get_attribute(self, name):
            return None

    class Dashboard:
        current_url = "https://mc.manuscriptcentral.com/demo"
        page_source = "authorDashboardQueue Submitted Manuscripts Manuscripts with Decisions"
        table = Link(landing)

        def find_elements(self, by, selector):
            if selector == "authorDashboardQueue":
                return [self.table]
            if selector.startswith("//a["):
                return [
                    Link(label)
                    for label in ("Submitted Manuscripts", "Manuscripts with Decisions")
                    if label in selector
                ]
            return [self.table] if selector == "h1, h2, h3" else []

        def execute_script(self, script, link):
            if isinstance(link, list):
                if link[0] == "changed":
                    return "rows"
                return "submitted" if self.table.text == "Submitted Manuscripts" else "decisions"
            self.table = Link(link.text)

    driver = Dashboard()
    tracker = tracker_with_driver(driver)
    monkeypatch.setattr(tracker, "_parse_manuscripts_table", lambda submitted_by_me: [driver.table.text])
    assert sorted(tracker.get_manuscripts_submitted_by_me()) == ["Manuscripts with Decisions", "Submitted Manuscripts"]
    driver.current_url = "https://evil.example.test/"
    with pytest.raises(UnsafeNavigationError):
        tracker.get_manuscripts_submitted_by_me()


def test_fetch_deduplicates_overlapping_lists_without_mutating_roles(monkeypatch):
    tracker = tracker_with_driver(FakeDriver())
    monkeypatch.setattr(tracker, "login_to_journal", lambda *_args: True)
    monkeypatch.setattr(tracker, "navigate_to_author_dashboard", lambda: True)

    def row(identifier, title):
        return ManuscriptStatus(
            journal="Journal",
            manuscript_id=identifier,
            title=title,
            submitted_date="01-Jan-2026",
            decision_date="",
            status_text="Under Review",
            status="Under Review",
            SE_or_DE="Editor",
            author_role="unchanged",
        )

    placeholder = row("draft", "Unsubmitted")
    shared = row("PAPER", "Primary title")
    revision = row("PAPER.R1", "Revision title")
    coauthor = row("OTHER", "Coauthor title")
    monkeypatch.setattr(tracker, "get_manuscripts_submitted_by_me", lambda: [placeholder, shared, shared, revision])
    monkeypatch.setattr(
        tracker,
        "get_manuscripts_submitted_by_coauthors",
        lambda: [row("draft", "Coauthor draft"), shared, row("PAPER", "Duplicate title"), coauthor, coauthor],
    )
    snapshots = tracker.fetch(
        {"journal_url": "https://mc.manuscriptcentral.com/JOURNAL", "journal_name": "Journal"},
        Credentials("user", "secret"),
    )
    assert [s["manuscript_id"] for s in snapshots] == ["PAPER", "PAPER.R1", "OTHER"]
    assert [s["author_role"] for s in snapshots] == ["primary", "primary", "coauthor"]
    assert snapshots[0]["title"] == "Primary title"
    assert snapshots[1]["original_id"] == snapshots[0]["original_id"]
    assert shared.author_role == revision.author_role == coauthor.author_role == "unchanged"


@pytest.mark.parametrize(
    "raw,expected", [("Awaiting Reviewer Score(s)", ""), ("Major Revision (24-Oct-2026)", "24-Oct-2026")]
)
def test_parenthesis_is_not_necessarily_a_decision_date(raw, expected):
    class Cell:
        def __init__(self, label, text):
            self.label, self.text = label, text

        def get_attribute(self, name):
            return self.label if name == "data-label" else ""

        def find_elements(self, *args):
            return []

    class Row:
        def find_elements(self, *args):
            return [Cell("ID", "TEST"), Cell("Title", "Test"), Cell("Status", raw)]

    record = tracker_with_driver(FakeDriver())._parse_manuscript_row_simple(Row(), True)
    assert record.decision_date == expected
    if expected:
        assert record.status == "Major Revision"


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("rejected", "provider_login_rejected"),
        ("verification", "provider_login_verification"),
        ("timeout", "provider_login_response_timeout"),
        ("unavailable", "provider_login_page_unavailable"),
    ],
)
def test_scholarone_login_outcome_and_wait_limit(monkeypatch, outcome, expected):
    from selenium.common.exceptions import TimeoutException

    from manuscript_desk.tracking_models import ProviderUnavailableError

    class Wait(ImmediateWait):
        def __init__(self, driver, timeout):
            assert timeout == 30
            self.driver = driver

        def until(self, condition):
            if outcome == "unavailable":
                raise TimeoutException()
            if not self.driver.username.values:
                return self.driver.username
            if outcome == "timeout":
                raise TimeoutException()
            return condition(self.driver)

    driver = FakeDriver()
    driver.outcome = outcome
    monkeypatch.setattr("manuscript_desk.scholarone_tracker.WebDriverWait", Wait)
    error = {"timeout": ProviderLoginError, "unavailable": ProviderUnavailableError}.get(outcome, ProviderLoginError)
    with pytest.raises(error) as exc:
        tracker_with_driver(driver).login_to_journal("https://mc.manuscriptcentral.com/JOURNAL", "user", "secret")
    assert exc.value.diagnostic_code == expected and "secret" not in str(exc.value)


@pytest.mark.parametrize(
    "status,code", [(401, "provider_login_rejected"), (403, "provider_entry_denied"), (429, "provider_rate_limited")]
)
def test_entry_denial_never_fills_credentials(status, code):
    driver = FakeDriver()
    driver.execute_script = lambda script: status
    with pytest.raises(ProviderLoginError) as exc:
        tracker_with_driver(driver).login_to_journal("https://mc.manuscriptcentral.com/demo", "user", "fake")
    assert exc.value.diagnostic_code == code
    assert not driver.username.values and not driver.password.values


def test_coauthor_waits_for_new_table_not_session_digit(monkeypatch):
    from types import SimpleNamespace

    def link(text, href):
        return SimpleNamespace(
            text=text, is_displayed=lambda: True, get_attribute=lambda name: href if name == "href" else None
        )

    target = link("Manuscripts I Have Co-Authored (1)", "/co")
    old = SimpleNamespace(text="Primary")
    new = SimpleNamespace(text="Coauthor")

    class Page:
        current_url = "https://mc.manuscriptcentral.com/demo"
        clicked = False
        table = old

        def find_elements(self, by, selector):
            if selector == "a":
                return [link("Other", "/a?session=5&MS_LIST_TO_DISPLAY=2"), target]
            assert selector == "authorDashboardQueue"
            return [self.table]

        def execute_script(self, script, item):
            if isinstance(item, list):
                if item[0] == "mark":
                    return "submitted"
                return "rows" if self.table is new else False
            assert item is target
            self.clicked = True

    class Wait:
        def __init__(self, driver, timeout):
            self.driver = driver

        def until(self, condition):
            assert self.driver.clicked and not condition(self.driver)
            self.driver.table = new
            assert condition(self.driver)
            return condition(self.driver)

    monkeypatch.setattr("manuscript_desk.scholarone_tracker.WebDriverWait", Wait)
    page = Page()
    tracker = tracker_with_driver(page)
    monkeypatch.setattr(tracker, "_parse_manuscripts_table", lambda submitted_by_me: [page.table.text])
    assert tracker.get_manuscripts_submitted_by_coauthors() == ["Coauthor"]


@pytest.mark.parametrize("late", ["success", "verification", "rejected", 403, 429])
def test_scholarone_recheck_at_timeout_does_not_click_twice(monkeypatch, late):
    from selenium.common.exceptions import TimeoutException

    driver = FakeDriver()
    clicks = []
    monkeypatch.setattr(LoginButton, "click", lambda _: clicks.append(1))

    class Timeout(ImmediateWait):
        def until(self, condition):
            if not clicks:
                return self.driver.username
            self.driver.outcome = late
            raise TimeoutException()

    monkeypatch.setattr("manuscript_desk.scholarone_tracker.WebDriverWait", Timeout)
    login = tracker_with_driver(driver).login_to_journal
    args = ("https://mc.manuscriptcentral.com/demo", "demo", "synthetic")
    if late == "success":
        assert login(*args)
    else:
        with pytest.raises(ProviderLoginError) as exc:
            login(*args)
        assert (
            exc.value.diagnostic_code
            == {
                "verification": "provider_login_verification",
                "rejected": "provider_login_rejected",
                403: "provider_login_denied",
                429: "provider_rate_limited",
            }[late]
        )
    assert clicks == [1]
