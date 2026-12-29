"""Run inside the network-disabled test image; all provider URLs are intercepted."""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from manuscript_desk.browser_pool import BrowserPool, PoolStopped
from manuscript_desk.credentials import Credentials
from manuscript_desk.playwright_trackers import PlaywrightEditorialManager, PlaywrightScholarOne
from manuscript_desk.provider_origins import UnsafeNavigationError
from manuscript_desk.tracking_models import BrowserTabCrashedError, ProviderContractError, ProviderLoginError


async def serve(page, routes):
    async def route(intercept):
        url = urlsplit(intercept.request.url)
        html = routes.get(url.path)
        if html is None:
            await intercept.abort()
        else:
            if isinstance(html, int):
                await intercept.fulfill(status=html, content_type="text/html", body="<body>Request stopped</body>")
            else:
                await intercept.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

    await page.context.route("**/*", route)


async def scholar(page, reverse=False, sparse=False):
    login = """<input name=USERID><input name=PASSWORD type=password>
        <button id=logInButton onclick="location.href='/account'">Sign in</button>"""

    def table(mid, status):
        return f"""<table id=authorDashboardQueue><tr id=queue_1><td data-label=ID>{mid}</td>
          <td data-label=Title>Sample title<br>View Submission</td>
          <td data-label=Status><table><tr><td><nobr>SE: Example</nobr></td></tr><tr><td>{status}</td></tr></table></td>
          <td data-label=Submitted>01-Jan-2026</td></tr></table>"""

    a = table("TEST.R1", "Awaiting Reviewer Score(s)")
    b = table("TEST", "Major Revision (24-Oct-2026)")
    if reverse:
        a, b = b, a
    landing = "Manuscripts with Decisions" if reverse else "Submitted Manuscripts"
    if sparse:
        landing = "Unsubmitted and Manuscripts in Draft"
        a = "<table id=authorDashboardQueue><tr id=queue_1><td data-label=ID>draft</td><td data-label=Title>Synthetic study</td></tr></table>"
    coauthor = (
        table("CO", "Under Review").removesuffix("</table>")
        + '<tr id="queue_2"><td data-label="ID">draft</td><td data-label="Title">Synthetic coauthored draft</td><td data-label="Status">Draft</td><td data-label="Submitted"></td></tr></table>'
    )
    dashboard = f"""<h1>{landing}</h1><a href='/other' onclick='swap();return false'>Submitted Manuscripts</a>
    <a href='/other' onclick='swap();return false'>Manuscripts with Decisions</a>
    <a href='/other?MS_LIST_TO_DISPLAY=2&amp;session=5'>Other list</a>
    <a href='/co?MS_LIST_TO_DISPLAY=5' onclick='co();return false'>Coauthor</a>{a}
    <script>function swap(){{setTimeout(()=>document.querySelector('table').outerHTML={json.dumps(b)},150)}}
    function co(){{setTimeout(()=>document.querySelector('table').outerHTML={json.dumps(coauthor)},450)}}</script>"""
    if reverse:
        dashboard = dashboard.replace("/co?MS_LIST_TO_DISPLAY=5", "/co").replace(
            ">Coauthor<", ">Manuscripts I Have Co-Authored (2)<"
        )
    if sparse:
        dashboard = dashboard.replace(
            "onclick='swap();return false'>Submitted", "onclick='submitted();return false'>Submitted"
        )
        dashboard += (
            "<script>function submitted(){document.querySelector('table').outerHTML="
            + json.dumps(table("TEST.R1", "Awaiting Reviewer Score(s)"))
            + "}</script>"
        )
    await serve(
        page,
        {
            "/login": login,
            "/account": (
                """<button id=accountDropdownId>Profile</button>
                <script>setTimeout(()=>document.body.insertAdjacentHTML('beforeend','<a href="/AUTHOR">Author</a>'),500)</script>"""
                if sparse
                else '<a href="/logout">Logout</a><a href="/AUTHOR">Author</a>'
            ),
            "/AUTHOR": dashboard,
        },
    )
    tracker = PlaywrightScholarOne(page)
    rows = await tracker.fetch(
        dict(id=1, journal_name="Example", journal_url="http://mc.manuscriptcentral.com/login"),
        Credentials("demo", "fake"),
    )
    assert len(rows) == 3
    by_id = {r["manuscript_id"]: r for r in rows}
    assert "draft" not in by_id
    assert by_id["TEST"]["decision_date"] == "24-Oct-2026" and by_id["TEST.R1"]["decision_date"] == ""
    assert by_id["TEST.R1"]["version_number"] == 2 and by_id["TEST.R1"]["SE_or_DE"] == "Example"
    assert by_id["TEST"]["title"] == "Sample title" and by_id["CO"]["author_role"] == "coauthor"


async def editorial(page, *, unsafe=False, missing=False):
    frame_url = "https://lookalike.example.test/form" if unsafe else "/form"
    menu = """<h1>Author Main Menu</h1><a href='/auth_pendSubmissions.asp'>Submissions Being Processed</a>
       <span>Submissions Needing Revision (0)</span><li>Revisions Being Processed (0)</li>
       <a href='/auth_compSubmissions.asp'>Submissions with a Decision</a>"""
    if missing:
        menu = menu.replace("Submissions Needing Revision", "Changed")

    def table(state):
        return f"""<table id=datatable><tr><th>Manuscript Number</th><th>Title</th><th>Current Status</th></tr>
           <tr id=row1><td>DEMO-R2</td><td>Sample title</td><td>{state}</td></tr></table>"""

    folder = (
        """<a id=MainMenu href='/menu'>Main Menu</a><select id=size1 onchange='nextPage()'><option>10</option><option>500</option></select>"""
        + table("Under Review")
        + """<script>function nextPage(){setTimeout(()=>document.querySelector('table').outerHTML="""
        + json.dumps(
            table("Under Review").replace(
                "</table>", "<tr id=row2><td>SECOND</td><td>Sample</td><td>Under Review</td></tr></table>"
            )
        )
        + """,200)}</script>"""
    )
    await serve(
        page,
        {
            "/start": '<a id=Login href="/wrap">Login</a>',
            "/wrap": f'<iframe id=content src="{frame_url}"></iframe>',
            "/form": """<details id=traditionalLoginCollapsible><summary>Login</summary><input id=username><input type=password id=passwordTextbox><input type=button name=authorLogin onclick="parent.location.href='/dashboard'" value='Login'></details>""",
            "/dashboard": '<a id=logoutLink>Logout</a><iframe id=content src="/menu"></iframe>',
            "/menu": menu,
            "/auth_pendSubmissions.asp": folder,
            "/auth_compSubmissions.asp": table("Submission Transferred"),
        },
    )
    tracker = PlaywrightEditorialManager(page)
    try:
        rows = await tracker.fetch(
            dict(id=2, journal_name="Sample", site_key="demo", journal_url="https://www.editorialmanager.com/start"),
            Credentials("demo", "fake"),
        )
    except UnsafeNavigationError:
        assert unsafe
        assert not await page.frame_locator("iframe#content").locator("#username").input_value()
        assert not await page.frame_locator("iframe#content").locator("#passwordTextbox").input_value()
        return
    except ProviderContractError as exc:
        assert missing and exc.diagnostic_code == "provider_folder_structure_changed"
        return
    assert not unsafe and not missing and len(rows) == 2
    assert (
        rows[0]["version_number"] == 3
        and rows[0]["status"] == "Reject"
        and rows[0]["workflow_folder"] == "submissions_with_decision"
    )
    assert rows[1]["manuscript_id"] == "SECOND"


def isolation():
    pool = BrowserPool(6, idle_seconds=1, timeout=30)
    arrived = []

    async def probe(page, index):
        await serve(page, {"/same": "<title>Test</title>"})
        await page.goto("https://fixture.example.test/same")
        assert await page.evaluate("!document.cookie && !localStorage.length && !sessionStorage.length")
        await page.evaluate('i=>{document.cookie="user="+i;localStorage.user=i;sessionStorage.user=i}', index)
        arrived.append((id(page.context.browser), id(page.context)))
        while len(arrived) < 6:
            await asyncio.sleep(0.02)
        assert await page.evaluate(
            'i=>document.cookie==="user="+i && localStorage.user===String(i) && sessionStorage.user===String(i)', index
        )
        return id(page.context.browser)

    try:
        with ThreadPoolExecutor(6) as executor:
            ids = list(executor.map(lambda i: pool.run(lambda page: probe(page, i)), range(6)))
        assert len(set(ids)) == 2 and all(ids.count(i) == 3 for i in ids) and len(set(arrived)) == 6
        assert pool.run(lambda page: probe(page, 7)) in ids
        print("2 browsers x 3 contexts: cookie, localStorage, sessionStorage isolation and reuse OK")

        async def disconnect(page):
            await page.context.browser.close()

        try:
            pool.run(disconnect)
        except BrowserTabCrashedError:
            pass
        else:
            raise AssertionError("missing crash classification")
        pool.run(lambda page: probe(page, 8))
        print("disconnect and rebuild OK")
        time.sleep(2)
        assert not list(Path("/tmp").glob("manuscript-desk-chromium-*"))
        print("idle release OK")
    finally:
        pool.close()


def queue_fixture(mode):
    heading = "Manuscripts I Have Co-Authored (1)" if mode == "landing" else "Submitted Manuscripts"
    return f"""<h1>{heading}</h1><a href='#' onclick='swap();return false'>Manuscripts I Have Co-Authored (1)</a>
    <table id=authorDashboardQueue><tr id=queue_1><td data-label=ID>OLD</td><td data-label=Title>Sample</td>
    <td data-label=Status>Under Review</td></tr></table>
    <script>function swap() {{
        const table = document.querySelector('table');
        document.querySelector('h1').textContent = 'Manuscripts I Have Co-Authored';
        const mode = '{mode}';
        if (mode === 'landing') throw Error('unexpected click');
        if (mode === 'empty') table.innerHTML='<tr><td>No manuscripts found.</td></tr>';
        if (mode === 'delayed') setTimeout(()=>table.querySelector('td').innerText='NEW',1200);
        if (mode === 'same') table.innerHTML=table.innerHTML;
    }}</script>"""


async def async_queues(page):
    from manuscript_desk.scholarone_queue import QUEUE_STATE

    modes = ("landing", "empty", "delayed", "same", "stale")
    await serve(page, {"/" + mode: queue_fixture(mode) for mode in modes})
    for mode in modes:
        await page.goto("https://mc.manuscriptcentral.com/" + mode)
        if mode == "stale":
            await page.evaluate(QUEUE_STATE, ["mark", "coauthor"])
            await page.evaluate("swap()")
            await asyncio.sleep(1)
            assert not await page.evaluate(QUEUE_STATE, ["changed", "coauthor"])
            continue
        tracker = PlaywrightScholarOne(page)
        result = await tracker.collect(dict(id=1, journal_name="Example"))
        expected = [("OLD", "coauthor" if mode == "landing" else "primary")]
        if mode == "delayed":
            expected.append(("NEW", "coauthor"))
        assert [(m["manuscript_id"], m["author_role"]) for m in result] == expected, mode
    print("Playwright: landing role, empty, delayed, identical redraw and stale queue checks passed")


def selenium_queues():
    from unittest.mock import patch
    from urllib.parse import quote

    from manuscript_desk.scholarone_tracker import ScholarOneTracker
    from manuscript_desk.tracking_models import BrowserTimeoutError

    tracker = ScholarOneTracker(headless=True)
    driver = tracker.driver
    try:
        driver.implicitly_wait(0)
        # Local data: fixtures only; the container has no network. Keep the
        # actual Selenium DOM, polling and parsing code in the test path.
        with (
            patch.object(type(driver), "current_url", property(lambda _: "https://mc.manuscriptcentral.com/demo")),
            patch.object(tracker, "login_to_journal", return_value=True),
            patch.object(tracker, "navigate_to_author_dashboard", return_value=True),
        ):
            for mode in ("landing", "empty", "delayed", "same", "stale"):
                driver.get("data:text/html;charset=utf-8," + quote(queue_fixture(mode)))
                try:
                    rows = tracker.fetch(
                        dict(id=1, journal_name="Example", journal_url=driver.current_url),
                        Credentials("demo", "synthetic"),
                    )
                except BrowserTimeoutError:
                    assert mode == "stale" and tracker.stage == "coauthor_switch"
                    assert [r["author_role"] for r in tracker.primary_snapshots] == ["primary"]
                    continue
                assert mode != "stale"
                expected = [("OLD", "coauthor" if mode == "landing" else "primary")]
                if mode == "delayed":
                    expected.append(("NEW", "coauthor"))
                assert [(m["manuscript_id"], m["author_role"]) for m in rows] == expected, mode
    finally:
        tracker.close()
    print("Selenium: landing role, empty, delayed, identical redraw and stale queue checks passed")


def providers():
    pool = BrowserPool(6)
    try:
        for op in (
            async_queues,
            scholar,
            lambda page: scholar(page, True),
            lambda page: scholar(page, sparse=True),
            editorial,
            lambda page: editorial(page, unsafe=True),
            lambda page: editorial(page, missing=True),
        ):
            pool.run(op)
        print("both primary landings, coauthors, EM iframe/menu, empty/missing folders, pagination, unsafe frame OK")

        async def login_signals(page):
            from manuscript_desk.scholarone_tracker import LOGIN_RESULT_JS

            for html, expected in (
                ('<a onclick="showLOGINHelp()">Help</a>', None),
                ("<div id=accountDropdownId hidden>Menu</div><input name=PASSWORD>", None),
                ("<button id=logInButton hidden>Login</button><div id=authorDashboardQueue>Submitted</div>", "success"),
                ('<button aria-label="Sign Out">Exit</button>', "success"),
                ('<a href="/logout">Log Out</a><p>Verify your identity</p>', "verification"),
                ("<p>Loading...</p>", None),
            ):
                await page.set_content(html)
                assert await page.evaluate("() => {" + LOGIN_RESULT_JS + "}") == expected

        pool.run(login_signals)

        async def rejected(page):
            await serve(
                page,
                {
                    "/login": """<input name=USERID><input name=PASSWORD><button id=logInButton onclick="document.body.innerText='Invalid password'">Login</button>"""
                },
            )
            await PlaywrightScholarOne(page).login(
                "https://mc.manuscriptcentral.com/login", Credentials("user", "fake")
            )

        try:
            pool.run(rejected)
        except ProviderLoginError as exc:
            assert exc.diagnostic_code == "provider_login_rejected"
        else:
            raise AssertionError("login rejection not recognized")
        for body, code in (
            (401, "provider_login_rejected"),
            (403, "provider_access_denied"),
            (429, "provider_rate_limited"),
            ("Verify your identity", "provider_login_verification"),
        ):
            for after in (False, True):

                async def restricted(page):
                    form = """<form method=post action=/denied><input name=USERID><input name=PASSWORD type=password><button id=logInButton>Sign in</button></form>"""
                    await serve(page, {"/login": form if after else body, "/denied": body})
                    await PlaywrightScholarOne(page).login(
                        "https://mc.manuscriptcentral.com/login", Credentials("demo", "fake")
                    )

                try:
                    pool.run(restricted)
                except ProviderLoginError as exc:
                    expected = ("provider_login_denied" if after else "provider_entry_denied") if body == 403 else code
                    assert exc.diagnostic_code == expected, exc.diagnostic_code
                else:
                    raise AssertionError("restriction not recognized")
        for outcome, code in (
            (403, "provider_access_denied"),
            (429, "provider_rate_limited"),
            ("Invalid password", "provider_login_rejected"),
            ("Verify your identity", "provider_login_verification"),
        ):

            async def em_restricted(page):
                await serve(
                    page,
                    {
                        "/start": '<a id=Login href="/wrap">Login</a>',
                        "/wrap": '<iframe id=content src="/form"></iframe>',
                        "/form": outcome,
                    },
                )
                await PlaywrightEditorialManager(page).login(
                    "https://www.editorialmanager.com/start", Credentials("demo", "synthetic")
                )

            try:
                pool.run(em_restricted)
            except ProviderLoginError as exc:
                assert exc.diagnostic_code == code, exc.diagnostic_code
            else:
                raise AssertionError("EM login restriction not recognized")
        print("HTTP 401 / 403 / 429, EM login frame and verification checks OK")
        started = threading.Event()

        async def pause(page):
            started.set()
            await asyncio.sleep(120)

        with ThreadPoolExecutor(1) as executor:
            job = executor.submit(pool.run, pause)
            assert started.wait(10)
            pool.close()
            assert isinstance(job.exception(timeout=3), PoolStopped)
        print("safe login rejection and shutdown cancellation OK")
    finally:
        pool.close()


def queue_roundtrip():
    """Drive the real dispatcher and real browser with a synthetic 10-journal batch."""
    from datetime import datetime, timezone
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from manuscript_desk.automation_runtime import AutomationRuntime
    from manuscript_desk.repository import Repository
    from manuscript_desk.schema import create_database
    from manuscript_desk.secrets_store import SecretStore
    from manuscript_desk.tracking_models import BrowserTabCrashedError

    with TemporaryDirectory() as td:
        db = Path(td) / "sample.db"
        create_database(db)
        repo = Repository(db)
        owner = repo.create_user("demo@example.test", "Demo", "unused", verified=True)
        store = SecretStore(Path(td) / "store")
        ids = [
            repo.create_journal_config(
                owner,
                dict(
                    journal_name=f"Journal {n}",
                    browser_engine="playwright",
                    provider="scholarone" if n < 7 else "editorial_manager",
                    journal_url="https://mc.manuscriptcentral.com/login"
                    if n < 7
                    else "https://www.editorialmanager.com/start",
                    username=f"demo{n}",
                    credential_ref=store.write(str(owner), "credentials", "synthetic"),
                ),
            )
            for n in range(10)
        ]
        runtime = AutomationRuntime(repo, store, "https://example.test")
        # Exercise the original serial/dual platform preset explicitly.
        admin = repo.create_user("admin@example.test", "Admin", "unused", is_admin=True, verified=True)
        repo.set_browser_settings(
            admin,
            "playwright",
            {
                "scholarone": dict(engine="selenium", parallel=1, gap=4),
                "editorial_manager": dict(engine="playwright", parallel=2, gap=0),
            },
        )
        assert runtime.tracking.pool.limit == 6
        original = PlaywrightScholarOne.fetch
        em_fetch = PlaywrightEditorialManager.fetch
        calls = []
        completed = []
        first = threading.Event()
        full = threading.Event()
        release = threading.Event()

        async def portal(tracker, config, credentials):
            page = tracker.page
            i = config["id"]
            await serve(
                page,
                {
                    "/login": """<input name=USERID><input type=password name=PASSWORD>
              <button id=logInButton onclick="location.href='/dashboard'">Sign in</button>""",
                    "/dashboard": f"""<h1>Submitted Manuscripts</h1><table id=authorDashboardQueue><tr id=queue_1>
              <td data-label=ID>DOC-{i}</td><td data-label=Title>Demo {i}</td><td data-label=Status>Under Review</td></tr></table>""",
                },
            )
            assert not await page.context.cookies()
            calls.append((i, id(page.context.browser), time.monotonic()))
            first.set()
            if len(calls) == 3:
                full.set()
            while not release.is_set():
                await asyncio.sleep(0.02)
            if i == ids[0] and sum(k == i for k, _, _ in calls) == 1:
                await page.context.add_cookies(
                    [dict(name="retry", value="old", url="https://mc.manuscriptcentral.com/")]
                )
                raise BrowserTabCrashedError()
            if i in ids[7:]:
                await serve(
                    page,
                    {
                        "/start": '<a id=Login href="/wrap">Login</a>',
                        "/wrap": '<iframe id=content src="/form"></iframe>',
                        "/form": """<details id=traditionalLoginCollapsible><summary>Login</summary><input id=username><input type=password id=passwordTextbox><input type=button name=authorLogin onclick="parent.location.href='/dashboard'" value='Login'></details>""",
                        "/dashboard": '<a id=logoutLink>Logout</a><iframe id=content src="/menu"></iframe>',
                        "/menu": """<h1>Author Main Menu</h1><span>Submissions Being Processed (0)</span>
                    <span>Submissions Needing Revision (0)</span><li>Revisions Being Processed (0)</li>
                    <a href='/auth_compSubmissions.asp'>Submissions with a Decision</a>""",
                        "/auth_compSubmissions.asp": f"""<table id=datatable><tr><th>Manuscript Number</th><th>Title</th><th>Current Status</th></tr>
                    <tr id=row1><td>EM-{i}</td><td>Sample</td><td>Reject</td></tr></table>""",
                    },
                )
                return await em_fetch(tracker, config, credentials)
            result = await original(tracker, config, credentials)
            completed.append(time.monotonic())
            return result

        def enqueue(payload=None):
            return repo.enqueue_run(owner, "update", datetime.now(timezone.utc).isoformat(), payload=payload)

        with (
            patch.object(PlaywrightScholarOne, "fetch", portal),
            patch.object(PlaywrightEditorialManager, "fetch", portal),
        ):
            try:
                runtime.start()
                item = enqueue({"update_scope": "journal", "journal_config_ids": ids[:1]})
                assert first.wait(12)
                added = enqueue()
                assert (added["added"], added["reused"]) == (9, 1)
                assert full.wait(12)
                assert enqueue({"update_scope": "selected", "journal_config_ids": ids[:3]})["added"] == 0
                queue = repo.active_update_request(owner)["queue"]
                assert len(calls) == 3 and sum(j["state"] == "queued" for j in queue) == 7
                assert {i for i, _, _ in calls} == {ids[0], ids[7], ids[8]}
                release.set()
                end = time.monotonic() + 110
                while repo.active_update_request(owner) and time.monotonic() < end:
                    time.sleep(0.1)
                finished = repo.get_run_request(owner, item["request"]["id"])
                assert finished["result"] == "success" and finished["summary"]["successful_journals"] == 10
                assert finished["summary"]["automatic_retries"] == finished["summary"]["recovered_journals"] == 1
                assert len(calls) == 11 and len({b for _, b, _ in calls}) == 2
                retry = [stamp for i, _, stamp in calls if i == ids[0]]
                assert len(retry) == 2 and retry[1] - retry[0] >= 3
                starts = [stamp for i, _, stamp in calls if i in ids[1:7]]
                gaps = [start - end for start, end in zip(starts, completed)]
                assert len(gaps) == 6 and min(gaps) >= 4
                assert next(t for i, _, t in calls if i == ids[9]) < retry[1]
                print(f"Minimum ScholarOne gap {min(gaps):.2f}s, retry after {retry[1] - retry[0]:.2f}s")
                with repo.connection() as conn:
                    assert conn.execute("SELECT count(*) FROM query_logs").fetchone()[0] == 10
                    assert conn.execute("SELECT count(*) FROM manuscript_records").fetchone()[0] == 10
                print(
                    "live queue OK: 10 synthetic journals, 1 ScholarOne + 2 EM active, 7 queued, 1 fresh retry, 10 checkpoints, 2 browsers"
                )
            finally:
                release.set()
                runtime.stop()


def mixed_queue():
    """Exercise both real browser lifecycles together without contacting any journal."""
    from datetime import datetime, timezone
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from manuscript_desk.automation_runtime import AutomationRuntime
    from manuscript_desk.editorial_manager_tracker import EditorialManagerTracker
    from manuscript_desk.repository import Repository
    from manuscript_desk.schema import create_database
    from manuscript_desk.scholarone_tracker import ScholarOneTracker
    from manuscript_desk.secrets_store import SecretStore

    with TemporaryDirectory() as td:
        db = Path(td) / "mixed.db"
        create_database(db)
        repo = Repository(db)
        owner = repo.create_user("sample@example.test", "Demo", "unused", verified=True)
        store = SecretStore(Path(td) / "store")
        runtime = AutomationRuntime(repo, store, "https://example.test")
        both = threading.Barrier(2, timeout=15)

        def sample(key):
            return [{"original_id": key, "manuscript_id": key}]

        def chrome(tracker, config, credentials):
            driver = tracker.driver
            driver.get("data:text/html,<title>Offline</title>")
            assert driver.title == "Offline"
            both.wait()
            return sample("CHROME-" + str(config["id"]))

        async def pooled(tracker, config, credentials):
            await tracker.page.set_content("<title>Isolated</title>")
            assert await tracker.page.title() == "Isolated"
            await asyncio.to_thread(both.wait)
            return sample("POOL-" + str(config["id"]))

        with (
            patch.object(ScholarOneTracker, "fetch", chrome),
            patch.object(EditorialManagerTracker, "fetch", chrome),
            patch.object(PlaywrightScholarOne, "fetch", pooled),
            patch.object(PlaywrightEditorialManager, "fetch", pooled),
        ):
            for i, provider in enumerate(("scholarone", "editorial_manager")):
                repo.create_journal_config(
                    owner,
                    dict(
                        journal_name=f"Journal {i}",
                        journal_url="https://example.test",
                        provider=provider,
                        username="demo",
                        credential_ref=store.write(str(owner), "credentials", "synthetic"),
                    ),
                )
            try:
                runtime.start()
                for engines in [("selenium", "playwright"), ("playwright", "selenium")]:
                    if engines[0] == "playwright":
                        for cfg, engine in zip(repo.list_journal_configs(owner), engines):
                            repo.update_journal_config(owner, cfg["id"], dict(cfg, browser_engine=engine))
                    repo.enqueue_run(owner, "update", datetime.now(timezone.utc).isoformat())
                    deadline = time.monotonic() + 35
                    while repo.active_update_request(owner) and time.monotonic() < deadline:
                        time.sleep(0.1)
                    assert not repo.active_update_request(owner)
                    log = repo.list_automation_runs(owner)[0]
                    assert log["status"] == "success" and log["summary"]["automatic_retries"] == 0
                    assert [(j["name"], j["engine"]) for j in log["journal_timings"]] == [
                        (f"Journal {i}", v) for i, v in enumerate(engines)
                    ]
                    print("concurrent real drivers, synthetic pages, journal log OK:", engines)
            finally:
                runtime.stop()


if __name__ == "__main__":
    selenium_queues()
    isolation()
    providers()
    queue_roundtrip()
    mixed_queue()
    assert not list(Path("/tmp").glob("manuscript-desk-chromium-*"))
    print("offline browser checks passed")
