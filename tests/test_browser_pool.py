import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from playwright.async_api import Error

from manuscript_desk import browser_pool as bp
from manuscript_desk.browser_factory import BrowserLaunchError
from manuscript_desk.playwright_trackers import PlaywrightScholarOne, scholar_row
from manuscript_desk.provider_origins import UnsafeNavigationError
from manuscript_desk.tracking_models import BrowserTabCrashedError, BrowserTimeoutError, ProviderLoginError
from manuscript_desk.tracking_service import TrackingService


class Context:
    def __init__(self, browser):
        self.browser = browser
        self.closed = False

    def set_default_timeout(self, value):
        pass

    def set_default_navigation_timeout(self, value):
        pass

    async def new_page(self):
        if self.browser.driver.fail == "page":
            raise Error("private page detail")
        return self

    def on(self, event, callback):
        self.crash = callback

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True
        if self.browser.driver.fail == "cleanup":
            raise Error("private close detail")


class Browser:
    def __init__(self, driver):
        self.driver = driver
        self.connected = True
        self.contexts = []

    def is_connected(self):
        return self.connected

    async def close(self):
        self.connected = False

    async def new_context(self, **kwargs):
        assert not kwargs["accept_downloads"] and kwargs["service_workers"] == "block"
        assert "storage_state" not in kwargs
        if self.driver.fail == "context":
            raise Error("private creation detail")
        context = Context(self)
        self.contexts.append(context)
        return context


@pytest.fixture
def driver(monkeypatch, tmp_path):
    driver = SimpleNamespace(browsers=[], fail=None, stopped=False)

    async def launch(**kwargs):
        assert "MANUSCRIPT_DESK_OTP_KEY" not in kwargs["env"]
        assert kwargs["ignore_default_args"] == ["--disable-dev-shm-usage"]
        if driver.fail == "launch":
            raise Error("private driver detail")
        b = Browser(driver)
        driver.browsers.append(b)
        return b

    async def start():
        return driver

    async def stop():
        driver.stopped = True

    driver.start = start
    driver.stop = stop
    driver.chromium = SimpleNamespace(launch=launch)
    monkeypatch.setattr(bp, "async_playwright", lambda: driver)
    monkeypatch.setattr(bp, "_chromium_path", lambda: "/usr/bin/chromium")
    monkeypatch.setattr(bp, "_session_root", lambda: tmp_path / "profile")
    monkeypatch.delenv("MANUSCRIPT_DESK_DISABLE_DEV_SHM_USAGE", raising=False)
    return driver


async def ok(page):
    return "ok"


@pytest.mark.parametrize("failure", ["launch", "context", "page", "cleanup", "timeout", "crash", "login"])
def test_release_after_failure(driver, failure):
    pool = bp.BrowserPool(1, timeout=0.2)

    async def attempt(page):
        if failure == "crash":
            page.crash(page)
        if failure == "timeout":
            await asyncio.sleep(2)
        if failure == "login":
            raise ProviderLoginError()
        return "ok"

    try:
        driver.fail = failure
        if failure == "cleanup":
            assert pool.run(attempt) == "ok"
            assert not driver.browsers[0].connected
        else:
            expected = {
                "crash": BrowserTabCrashedError,
                "timeout": BrowserTimeoutError,
                "login": ProviderLoginError,
            }.get(failure, BrowserLaunchError)
            with pytest.raises(expected) as exc:
                pool.run(attempt)
            assert "private" not in str(exc.value)
        driver.fail = None
        assert pool.run(ok) == "ok"
        assert all(c.closed for b in driver.browsers for c in b.contexts)
    finally:
        pool.close()
        pool.close()
    assert driver.stopped and not any(b.connected for b in driver.browsers)
    with pytest.raises(bp.PoolStopped):
        pool.run(ok)


def test_bound_cross_thread_calls_and_reuse(driver):
    pool = bp.BrowserPool(6)
    threads = set()
    high = {}

    async def attempt(page):
        threads.add(threading.get_ident())
        b = page.browser
        high[b] = max(high.get(b, 0), sum(not c.closed for c in b.contexts))
        await asyncio.sleep(0.03)

    try:
        with ThreadPoolExecutor(12) as workers:
            list(workers.map(pool.run, [attempt] * 24))
        assert len(threads) == 1 and threading.get_ident() not in threads
        assert len(driver.browsers) == 2 and sorted(high.values()) == [3, 3]
        assert sum(len(b.contexts) for b in driver.browsers) == 24
        assert all(c.closed for b in driver.browsers for c in b.contexts)
    finally:
        pool.close()


def test_unsafe_form_never_receives_password():
    page = SimpleNamespace(url="https://mc.manuscriptcentral.com/demo")

    async def evaluate(script):
        return "https://lookalike.example.test/login"

    async def field(*args, **kwargs):
        return SimpleNamespace(evaluate=evaluate)

    page.wait_for_selector = field
    with pytest.raises(UnsafeNavigationError):
        asyncio.run(
            PlaywrightScholarOne(page).login_form(
                page, ("user", "password", "button"), SimpleNamespace(username="demo", password="fake")
            )
        )


def test_shared_parser_handles_dates_and_roles():
    row = scholar_row(
        [
            {"label": "ID", "text": "DEMO.R1"},
            {"label": "Title", "text": "Research\nView Submission"},
            {"label": "Status", "text": "Awaiting Reviewer Score(s)", "editors": ["DE: Sample"]},
        ]
    )
    assert row.title == "Research" and row.decision_date == "" and row.SE_or_DE == "Sample"


def test_engine_restart_and_config(monkeypatch, driver):
    monkeypatch.setenv("MANUSCRIPT_DESK_BROWSER_ENGINE", "unknown")
    with pytest.raises(ValueError):
        TrackingService(None, None)
    monkeypatch.setenv("MANUSCRIPT_DESK_BROWSER_ENGINE", "playwright")
    svc = TrackingService(None, None)
    first = svc.pool
    try:
        assert first.run(ok) == "ok"
        svc.close()
        svc.restart()
        assert svc.pool is not first and svc.pool.run(ok) == "ok"
    finally:
        svc.close()


@pytest.mark.parametrize("value", [None, "", "  ", "Contact Journal"])
def test_unconfirmed_landing_row_is_not_a_review(value):
    from manuscript_desk.tracking_models import ProviderContractError

    row = [{"label": "ID", "text": "SAMPLE"}, {"label": "Title", "text": "Synthetic study"}]
    if value is not None:
        row.append({"label": "Status", "text": value})
    assert scholar_row(row, landing=True) is None
    with pytest.raises(ProviderContractError):
        scholar_row(row)
    for label in ("Submitted", "Decisioned"):
        with pytest.raises(ProviderContractError):
            scholar_row([*row, {"label": label, "text": "01-Jan-2026"}], landing=True)


@pytest.mark.parametrize(
    "bad",
    [
        [("ID", "SAMPLE"), ("Title", "Sample")],
        [("ID", "SAMPLE"), ("Status", "")],
        [("Title", "Sample"), ("Status", "")],
    ],
)
def test_scholarone_missing_fields_still_fail_closed(bad):
    from manuscript_desk.tracking_models import ProviderContractError

    with pytest.raises(ProviderContractError) as exc:
        scholar_row([{"label": key, "text": value} for key, value in bad])
    assert exc.value.diagnostic_code == "provider_row_data_incomplete"


@pytest.mark.parametrize(
    "identifier,detail", [("draft", ""), (" DRAFT ", "Draft"), ("Draft (SAMPLE-2026)", "Draft"), ("SAMPLE", "Draft")]
)
def test_scholarone_drafts_ignored_on_any_author_list(identifier, detail):
    cells = [{"label": "ID", "text": identifier}, {"label": "Title", "text": "Example study"}]
    if detail:
        cells.append({"label": "Status", "text": detail})
    assert scholar_row(cells, landing=True) is None
    assert scholar_row(cells) is None


def test_scholarone_unconfirmed_login_does_not_resubmit():
    from unittest.mock import AsyncMock, Mock

    from playwright.async_api import TimeoutError as PlaywrightTimeout

    page = SimpleNamespace(
        url="https://mc.manuscriptcentral.com/demo",
        main_frame=object(),
        on=Mock(),
        remove_listener=Mock(),
        evaluate=AsyncMock(return_value=None),
        wait_for_function=AsyncMock(side_effect=PlaywrightTimeout("synthetic")),
    )
    tracker = PlaywrightScholarOne(page)
    tracker.open = AsyncMock()
    tracker.login_form = AsyncMock()
    with pytest.raises(ProviderLoginError) as failure:
        asyncio.run(tracker.login(page.url, object()))
    assert failure.value.diagnostic_code == "provider_login_response_timeout"
    tracker.login_form.assert_awaited_once()
    page.remove_listener.assert_called_once()


@pytest.mark.parametrize(
    "final,code",
    [
        (None, "provider_login_form_timeout"),
        ("success", None),
        ("verification", "provider_login_verification"),
        ("rejected", "provider_login_rejected"),
    ],
)
def test_scholarone_timeout_rechecks_without_resubmitting(final, code):
    from unittest.mock import AsyncMock, Mock

    from playwright.async_api import TimeoutError as PlaywrightTimeout

    page = SimpleNamespace(
        url="https://mc.manuscriptcentral.com/demo",
        main_frame=object(),
        on=Mock(),
        remove_listener=Mock(),
        evaluate=AsyncMock(side_effect=[None, final]),
    )
    tracker = PlaywrightScholarOne(page)
    tracker.open = AsyncMock()
    tracker.login_form = AsyncMock(side_effect=PlaywrightTimeout("synthetic"))
    if code:
        with pytest.raises(ProviderLoginError) as failure:
            asyncio.run(tracker.login(page.url, object()))
        assert failure.value.diagnostic_code == code
    else:
        asyncio.run(tracker.login(page.url, object()))
    tracker.login_form.assert_awaited_once()
    page.remove_listener.assert_called_once()
