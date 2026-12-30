"""Read-only Playwright navigation. No browser objects escape the pool's loop."""

import re
from urllib.parse import urljoin

from playwright.async_api import Error, Page
from playwright.async_api import TimeoutError as PlaywrightTimeout

from .editorial_manager_tracker import EditorialManagerTracker as EM
from .provider_origins import UnsafeNavigationError, canonicalize_legacy_scholarone_url, get_provider_origin
from .scholarone_queue import QUEUE_STATE
from .scholarone_tracker import LOGIN_RESULT_JS, ManuscriptStatus, scholarone_snapshot
from .submission_dates import parse_submission_date
from .tracking_models import (
    BrowserTimeoutError,
    ProviderContractError,
    ProviderLoginError,
    ProviderUnavailableError,
    unique_manuscript_snapshots,
)
from .tracking_models import (
    TrackingDiagnosticCode as Code,
)
from .tracking_policy import is_scholarone_draft

_RESTRICTIONS = {401: Code.PROVIDER_LOGIN_REJECTED, 403: Code.PROVIDER_ACCESS_DENIED, 429: Code.PROVIDER_RATE_LIMITED}


class Navigation:
    provider: str

    def __init__(self, page: Page):
        self.page = page
        self.origin = get_provider_origin(self.provider)

    def trusted(self, url):
        try:
            return self.origin.normalize_url(url)
        except ValueError:
            raise UnsafeNavigationError() from None

    def check(self, frame=None):
        self.trusted(self.page.url)
        if frame is not None:
            self.trusted(frame.url)

    async def open(self, url):
        response = await self.page.goto(self.trusted(url), wait_until="domcontentloaded")
        self.check()
        if response and response.status in _RESTRICTIONS:
            if self.provider == "scholarone" and response.status == 403:
                raise ProviderLoginError(Code.PROVIDER_ENTRY_DENIED)
            raise ProviderLoginError(_RESTRICTIONS[response.status])
        if response and not response.ok:
            raise ProviderUnavailableError(Code.PROVIDER_LOGIN_PAGE_UNAVAILABLE)

    async def click(self, frame, link):
        href = await link.get_attribute("href")
        self.check(frame)
        if href and not href.lower().startswith(("javascript:", "#")):
            self.trusted(urljoin(frame.url, href))
        await link.click()
        self.check()
        if not frame.is_detached():
            self.check(frame)

    async def login_form(self, frame, selectors, credentials):
        # Pin the elements to this document. Locator auto-retries must never
        # fill fields in a new document after an intervening redirect.
        for selector, value in zip(selectors, (credentials.username, credentials.password, None)):
            self.check(frame)
            field = await frame.wait_for_selector(selector, state="visible", timeout=30000)
            action = await field.evaluate('el => el.getAttribute("formaction") ? el.formAction : el.form?.action')
            self.check(frame)
            if action:
                self.trusted(action)
            if value is None:
                await field.click(timeout=30000)
            else:
                await field.fill(value)
        self.check()

    async def fetch(self, config, credentials):
        self.stage = "login_page"
        self.verified_empty = False
        submitted = False
        try:
            await self.login(config["journal_url"], credentials)
            submitted = True
            rows = await self.collect(config)
            self.check()
            self.verified_empty = not rows
            return rows
        except PlaywrightTimeout:
            if self.page.url not in ("about:blank", "chrome-error://chromewebdata/"):
                self.check()
            if not submitted:
                raise ProviderUnavailableError(Code.PROVIDER_LOGIN_PAGE_UNAVAILABLE) from None
            raise BrowserTimeoutError() from None
        except Error:
            # BrowserPool distinguishes crash/disconnect from ordinary errors.
            if self.page.url not in ("about:blank", "chrome-error://chromewebdata/"):
                self.check()
            raise


async def _wait_changed(frame, selector, click, *, allow_noop=False):
    # A locator resolves afresh; compare the actual table node and its text.
    # A full navigation also discards the marker in the previous document.
    await frame.evaluate(
        """selector => {
        const table=document.querySelector(selector);
        window.__mdPrior={table,text:table?.innerText};
    }""",
        selector,
    )
    await click()
    try:
        await frame.wait_for_function(
            """selector => {
          const t=document.querySelector(selector), old=window.__mdPrior;
          return !!t && (!old || old.table!==t || old.text!==t.innerText);
        }""",
            arg=selector,
            timeout=10000,
        )
    except PlaywrightTimeout:
        if not allow_noop or not await frame.locator(selector).count():
            raise


def scholar_row(cells, *, landing=False):
    data = {c["label"].strip().lower(): c for c in cells}

    def text(key):
        return data.get(key, {}).get("text", "").strip()

    mid = text("id")
    if is_scholarone_draft(mid):
        return None
    if not mid:
        if text("title") or text("status"):
            raise ProviderContractError(Code.PROVIDER_ROW_DATA_INCOMPLETE)
        return None
    status = text("status").removeprefix("Contact Journal").strip()
    # Skip incomplete landing rows only; other numbered rows require a status.
    if not status:
        if (
            landing
            and text("title")
            and not any(text(key) for key in ("submitted", "decisioned", "decision", "date submitted", "status date"))
        ):
            return None
        raise ProviderContractError(Code.PROVIDER_ROW_DATA_INCOMPLETE)
    subrows = [r.strip() for r in data["status"].get("rows", []) if r.strip()]
    current = next((r for r in subrows if "(" in r), subrows[-1] if subrows else status)
    if is_scholarone_draft(mid, current):
        return None
    decision = text("decisioned") if parse_submission_date(text("decisioned")) else ""
    match = re.search(r"\(([^()]*)\)\s*$", current)
    if match and parse_submission_date(match[1]):
        current = current[: match.start()].strip()
        decision = decision or match[1].strip()
    editor = next(
        (
            v.partition(":")[2].strip()
            for v in data["status"].get("editors", [])
            if v.strip().startswith(("SE:", "DE:"))
        ),
        "",
    )
    return ManuscriptStatus(
        "", mid, text("title").split("\n")[0].strip() or mid, text("submitted"), decision, status, current, editor
    )


class PlaywrightScholarOne(Navigation):
    provider = "scholarone"
    table = "#authorDashboardQueue"

    async def login(self, url, credentials):
        try:
            url = canonicalize_legacy_scholarone_url(url)
        except ValueError:
            raise UnsafeNavigationError() from None
        await self.open(url)
        # Stop before filling credentials when a challenge replaces the login form.
        initial = await self.page.evaluate("() => {" + LOGIN_RESULT_JS + "}")
        self.check()
        if initial == "success":
            return
        if initial == "rejected":
            raise ProviderLoginError(Code.PROVIDER_LOGIN_REJECTED)
        if initial == "verification":
            raise ProviderLoginError(Code.PROVIDER_LOGIN_VERIFICATION)
        # A form POST may return a blank denial page. Only consider trusted main-frame
        # navigation and login POSTs, never a failed image, analytics script or iframe.
        restriction = None

        def observe(response):
            nonlocal restriction
            if response.status not in _RESTRICTIONS:
                return
            request = response.request
            if not (
                request.is_navigation_request()
                or (request.method == "POST" and request.resource_type in ("xhr", "fetch"))
            ):
                return
            try:
                if request.frame != self.page.main_frame:
                    return
                self.trusted(response.url)
            except (Error, UnsafeNavigationError):
                return
            restriction = Code.PROVIDER_LOGIN_DENIED if response.status == 403 else _RESTRICTIONS[response.status]

        self.page.on("response", observe)
        self.stage = "login_form"
        form_ready = False
        try:
            await self.login_form(
                self.page.main_frame, ("[name=USERID]", "[name=PASSWORD]", "#logInButton"), credentials
            )
            if restriction:
                raise ProviderLoginError(restriction)
            self.stage = "login_response"
            form_ready = True
            outcome = await self.page.wait_for_function("() => {" + LOGIN_RESULT_JS + "}", timeout=30000, polling=250)
        except Error as exc:
            if restriction:
                raise ProviderLoginError(restriction) from None
            if isinstance(exc, PlaywrightTimeout):
                self.check()
                # A click can time out during navigation, even after the site processed it.
                # Recheck the same document once. Do not resubmit an ambiguous login.
                try:
                    final = await self.page.evaluate("() => {" + LOGIN_RESULT_JS + "}")
                except Error:
                    # An unreadable document may be a challenge or a denial.
                    raise ProviderLoginError(restriction) from None
                self.check()
                if restriction:
                    raise ProviderLoginError(restriction) from None
                if final == "verification":
                    raise ProviderLoginError(Code.PROVIDER_LOGIN_VERIFICATION) from None
                if final == "rejected":
                    raise ProviderLoginError(Code.PROVIDER_LOGIN_REJECTED) from None
                if final == "success":
                    return
                code = Code.PROVIDER_LOGIN_RESPONSE_TIMEOUT if form_ready else Code.PROVIDER_LOGIN_FORM_TIMEOUT
                raise ProviderLoginError(code) from None
            raise
        finally:
            self.page.remove_listener("response", observe)
        self.check()
        if restriction:
            raise ProviderLoginError(restriction)
        value = await outcome.json_value()
        if value != "success":
            raise ProviderLoginError(
                Code.PROVIDER_LOGIN_REJECTED if value == "rejected" else Code.PROVIDER_LOGIN_VERIFICATION
            )

    async def _rows(self, *, landing=False):
        self.check()
        rows = await self.page.locator(self.table + " tr[id^='queue_']").evaluate_all("""rows => rows.map(row =>
            [...row.querySelectorAll('td[data-label]')].map(td => ({
              label:td.dataset.label,text:td.innerText,
              rows:[...td.querySelectorAll('table tr')].map(tr=>tr.innerText),
              editors:[...td.querySelectorAll('nobr')].map(n=>n.innerText)
            })))""")
        self.check()
        return [m for cells in rows if (m := scholar_row(cells, landing=landing))]

    async def _switch(self, link, target):
        self.stage = target + "_switch"
        self.check()
        await self.page.evaluate(QUEUE_STATE, ["mark", target])
        await self.click(self.page.main_frame, link)
        ready = await self.page.wait_for_function(QUEUE_STATE, arg=["changed", target], timeout=10000, polling=250)
        self.check()
        if await ready.json_value() == "empty":
            return []
        self.stage = "coauthor_list" if target == "coauthor" else "primary_list"
        return await self._rows()

    async def collect(self, config):
        self.stage = "author_dashboard"
        page = self.page
        # The account menu can render before the Author link. Wait for either
        # the actual dashboard or the navigation control, without another login.
        dashboard = (
            self.table + ":visible, a:has-text('Submitted Manuscripts'):visible, "
            "a:has-text('Manuscripts with Decisions'):visible, a[href*='MS_LIST_TO_DISPLAY']:visible"
        )
        author = 'a[href*="AUTHOR"]:visible, a[onclick*="AUTHOR"]:visible'
        try:
            await page.locator(f"{dashboard}, {author}").first.wait_for(timeout=15000)
            self.check()
            if not await page.locator(self.table + ":visible").count() and await page.locator(author).count():
                await self.click(page.main_frame, page.locator(author).first)
            await page.locator(dashboard).first.wait_for(timeout=15000)
        except PlaywrightTimeout:
            self.check()
            raise ProviderContractError(Code.PROVIDER_AUTHOR_DASHBOARD_UNAVAILABLE) from None
        self.stage = "primary_list"
        await page.wait_for_load_state("load", timeout=10000)
        landing = await page.evaluate(QUEUE_STATE, ["landing", ""])
        self.check()
        if landing in ("busy", "conflict"):
            raise BrowserTimeoutError()
        coauthors = []
        if landing == "coauthor":
            self.stage = "coauthor_list"
            state = await page.evaluate(QUEUE_STATE, ["current", "coauthor"])
            if not state:
                raise BrowserTimeoutError()
            if state == "rows":
                coauthors = await self._rows()
            primary = []
        else:
            primary = await self._rows(landing=True)
        for target, label in (("submitted", "Submitted Manuscripts"), ("decisions", "Manuscripts with Decisions")):
            self.stage = "primary_list"
            link = page.locator("a:visible").filter(has_text=label).first
            if target != landing and await link.count():
                primary.extend(await self._switch(link, target))
        self.primary_snapshots = unique_manuscript_snapshots(
            [scholarone_snapshot(config, r, "primary") for r in primary]
        )
        if landing != "coauthor":
            self.stage = "coauthor_list"
            link = (
                page.locator("a:visible")
                .filter(has_text=re.compile(r"Manuscripts\s+I\s+Have\s+Co[- ]?Authored", re.I))
                .first
            )
            if not await link.count():
                link = page.locator(
                    'a[href*="MS_LIST_TO_DISPLAY=5&"]:visible, a[href$="MS_LIST_TO_DISPLAY=5"]:visible'
                ).first
            if await link.count():
                coauthors = await self._switch(link, "coauthor")
        self.stage = "finalize"
        return unique_manuscript_snapshots(
            self.primary_snapshots + [scholarone_snapshot(config, r, "coauthor") for r in coauthors]
        )


class PlaywrightEditorialManager(Navigation):
    provider = "editorial_manager"

    async def _frame(self):
        self.check()
        handle = await self.page.wait_for_selector("iframe#content", state="attached")
        frame = await handle.content_frame()
        if frame is None:
            raise ProviderContractError(Code.PROVIDER_AUTHOR_MENU_CHANGED)
        if frame.url in ("", "about:blank"):
            await frame.wait_for_url(lambda value: value not in ("", "about:blank"), wait_until="domcontentloaded")
        self.check(frame)
        return frame

    async def _check_login_documents(self):
        frames = [self.page.main_frame]
        handle = await self.page.query_selector("iframe#content")
        if handle:
            frame = await handle.content_frame()
            if frame is not None:
                frames.append(frame)
        for frame in frames:
            self.check(frame)
            status = await frame.evaluate("performance.getEntriesByType('navigation')[0]?.responseStatus")
            if status in _RESTRICTIONS:
                raise ProviderLoginError(_RESTRICTIONS[status])
            result = await frame.evaluate("() => {" + LOGIN_RESULT_JS + "}")
            self.check(frame)
            if result == "verification":
                raise ProviderLoginError(Code.PROVIDER_LOGIN_VERIFICATION)
            if result == "rejected":
                raise ProviderLoginError(Code.PROVIDER_LOGIN_REJECTED)

    async def login(self, url, credentials):
        self.stage = "login_page"
        try:
            await self.open(url)
            link = self.page.locator("a#Login").first
            href = await link.get_attribute("href")
            if href and not href.lower().startswith(("javascript:", "#")):
                await self.open(urljoin(self.page.url, href))
            else:
                await self.click(self.page.main_frame, link)
            self.stage = "login_form"
            frame = await self._frame()
            await self._check_login_documents()
            await frame.locator("details#traditionalLoginCollapsible").evaluate("el=>el.open=true")
            await self.login_form(frame, ("#username", "#passwordTextbox", "input[name='authorLogin']"), credentials)
            self.stage = "login_response"
            await self.page.locator("a#logoutLink").wait_for(state="attached", timeout=30000)
        except PlaywrightTimeout:
            if self.page.url in ("about:blank", "chrome-error://chromewebdata/"):
                raise
            try:
                await self._check_login_documents()
            except Error:
                raise ProviderLoginError() from None
            if self.stage == "login_page":
                raise ProviderUnavailableError(Code.PROVIDER_LOGIN_PAGE_UNAVAILABLE) from None
            if not await self.page.locator("a#logoutLink").count():
                code = (
                    Code.PROVIDER_LOGIN_RESPONSE_TIMEOUT
                    if self.stage == "login_response"
                    else Code.PROVIDER_LOGIN_FORM_TIMEOUT
                )
                raise ProviderLoginError(code) from None
        self.stage = "author_dashboard"
        await self._menu(initial=True)
        self.stage = ""

    async def _menu(self, initial=False):
        frame = await self._frame()
        heading = frame.get_by_text("Author Main Menu", exact=True).first
        if not initial and not await heading.count():
            back = frame.locator("a[href*='AuthorMainMenu.aspx' i], a#MainMenu").first
            if not await back.count():
                raise ProviderContractError(Code.PROVIDER_AUTHOR_MENU_CHANGED)
            await self.click(frame, back)
            frame = await self._frame()
        await frame.wait_for_function("() => document.body?.innerText.includes('Author Main Menu')")
        self.check(frame)
        return frame

    async def _folder(self, frame, config, key):
        table = frame.locator("table#datatable")
        await table.wait_for(state="attached")
        for selector in ("select#size1", "select#size2"):
            select = frame.locator(selector)
            option = select.locator('option[value="500"], option:text-is("500")').first
            if await option.count():
                value = await option.evaluate("o => o.value")
                if await select.input_value() != value:
                    await _wait_changed(
                        frame, "table#datatable", lambda: select.select_option(value=value), allow_noop=True
                    )
                break
        self.check(frame)
        headers, rows = await table.evaluate("""t=>[ [...t.querySelectorAll('th')].map(h=>h.innerText),
           [...t.querySelectorAll('tr[id^=row]')].map(r=>[...r.querySelectorAll('td')].map(c=>c.innerText)) ]""")
        self.check(frame)
        mapping = {}
        for index, header in enumerate(headers):
            for name, aliases in EM.HEADER_ALIASES.items():
                if EM.normalize_text(header).lower() in aliases:
                    mapping.setdefault(name, index)
        if (
            not {"manuscript_id", "title"} <= mapping.keys()
            or not {"current_status", "final_disposition"} & mapping.keys()
        ):
            raise ProviderContractError(Code.PROVIDER_TABLE_HEADERS_CHANGED)
        return [
            EM.parse_row_values(
                mapping, cells, key, config["journal_name"], config.get("id"), config.get("site_key") or "unknown"
            )
            for cells in rows
        ]

    async def collect(self, config):
        found = {}
        frame = await self._frame()
        for key, label, fragment, rank in EM.FOLDERS:
            if frame is None:
                frame = await self._menu()
            self.check(frame)
            link = frame.locator(
                f"xpath=//a[contains(@href, '{fragment}') or starts-with(normalize-space(), '{label}')]"
            ).first
            if not await link.count():
                empty = frame.locator(
                    f"xpath=//*[self::span or self::li or self::div][starts-with(normalize-space(), '{label}')]"
                )
                if not await empty.count():
                    raise ProviderContractError(Code.PROVIDER_FOLDER_STRUCTURE_CHANGED)
                continue
            await self.click(frame, link)
            frame = await self._frame()
            for row in await self._folder(frame, config, key):
                if row.manuscript_id not in found or rank >= found[row.manuscript_id][0]:
                    found[row.manuscript_id] = (rank, row.to_dict())
            frame = None
        return [row for rank, row in found.values()]


class PooledTracker:
    def __init__(self, pool, adapter, headless=True):
        self.pool = pool
        self.headless = headless
        self.adapter = adapter

    def fetch(self, config, credentials):
        async def operation(page):
            tracker = self.adapter(page)
            try:
                return await tracker.fetch(config, credentials)
            finally:
                self.stage = getattr(tracker, "stage", "")
                self.primary_snapshots = getattr(tracker, "primary_snapshots", [])
                self.verified_empty = getattr(tracker, "verified_empty", False)

        return self.pool.run(operation, headless=self.headless)

    def close(self):
        # BrowserPool closes the context before fetch returns, including on errors.
        pass
