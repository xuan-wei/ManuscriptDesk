"""One event loop owns all Playwright objects. Worker threads exchange plain data only."""

import asyncio
import concurrent.futures
import logging
import os
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from playwright.async_api import Browser, Error, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeout

from .browser_factory import BrowserLaunchError, _chromium_path, _cleanup_session, _session_root
from .tracking_models import BrowserTabCrashedError, BrowserTimeoutError, ProviderUnavailableError, SafeTrackingError

logger = logging.getLogger(__name__)
BROWSERS = 2
CONTEXTS = 3
ATTEMPT_SECONDS = 180


class PoolStopped(Exception):
    """An interrupted attempt must remain uncommitted for queue recovery."""


@dataclass(eq=False)
class _Slot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    browser: Browser | None = None
    root: Path | None = None
    users: int = 0
    idle: asyncio.TimerHandle | None = None
    headless: bool = True

    async def retire(self):
        if self.idle:
            self.idle.cancel()
            self.idle = None
        try:
            if self.browser:
                await asyncio.wait_for(self.browser.close(), 5)
        except (Error, asyncio.TimeoutError):
            if self.browser and self.browser.is_connected():
                # Never allocate more processes on top of a still-live failed browser.
                raise BrowserLaunchError() from None
        self.browser = None
        if self.root:
            _cleanup_session(self.root)
            self.root = None


class BrowserPool:
    def __init__(self, limit: int, *, idle_seconds=120, timeout=ATTEMPT_SECONDS):
        if not 1 <= limit <= BROWSERS * CONTEXTS:
            raise ValueError("invalid pool capacity")
        self.limit = limit
        self.idle_seconds = idle_seconds
        self.timeout = timeout
        self._guard = threading.Lock()
        self._closed = False
        self._thread = None
        self._loop = None
        self._pw = None
        self._jobs = set()
        self._maintenance = set()

    def _serve(self, ready):
        async def serve():
            self._loop = asyncio.get_running_loop()
            self._slots = [_Slot() for _ in range(min(BROWSERS, self.limit))]
            self._permits = asyncio.Semaphore(self.limit)
            self._startup = asyncio.Lock()
            self._stop = asyncio.Event()
            ready.set()
            await self._stop.wait()
            # Drain cancellations before shutting down the driver transport.
            await asyncio.sleep(0)
            for job in list(self._jobs):
                job.cancel()
            await asyncio.gather(*self._jobs, *self._maintenance, return_exceptions=True)
            await asyncio.gather(*(s.retire() for s in self._slots), return_exceptions=True)
            if self._pw:
                with suppress(Error, asyncio.TimeoutError):
                    await asyncio.wait_for(self._pw.stop(), 5)
            for slot in self._slots:
                if slot.root:
                    _cleanup_session(slot.root)

        try:
            asyncio.run(serve())
        except Exception as exc:
            logger.error("browser pool terminated: %s", type(exc).__name__)
        finally:
            ready.set()

    def run(self, operation, *, headless=True):
        with self._guard:
            if self._closed:
                raise PoolStopped()
            if self._thread is None:
                ready = threading.Event()
                self._thread = threading.Thread(target=self._serve, args=(ready,), daemon=True, name="playwright-pool")
                self._thread.start()
                if not ready.wait(10):
                    raise BrowserLaunchError()
            if not self._loop or not self._thread.is_alive():
                raise BrowserLaunchError()
            future = asyncio.run_coroutine_threadsafe(self._run(operation, headless), self._loop)
        try:
            return future.result(timeout=self.timeout + 15)
        except concurrent.futures.CancelledError:
            raise PoolStopped() from None
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise BrowserTimeoutError() from None

    def close(self):
        with self._guard:
            self._closed = True
            if not self._thread or not self._thread.is_alive():
                return
            if self._loop and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=18)
        if self._thread.is_alive():
            logger.error("browser pool shutdown deadline exceeded")

    async def _browser(self, slot, headless):
        async with slot.lock:
            if slot.browser and slot.browser.is_connected() and slot.headless == headless:
                return slot.browser
            if slot.browser and slot.browser.is_connected() and slot.users > 1:
                raise BrowserLaunchError()
            await slot.retire()
            async with self._startup:
                try:
                    if not self._pw:
                        self._pw = await async_playwright().start()
                    slot.root = _session_root()
                    env = {k: os.environ[k] for k in ("PATH", "LANG", "TZ", "DISPLAY", "XAUTHORITY") if k in os.environ}
                    env.update(
                        HOME=str(slot.root / "home"),
                        XDG_CONFIG_HOME=str(slot.root / "config"),
                        XDG_CACHE_HOME=str(slot.root / "cache"),
                        XDG_RUNTIME_DIR=str(slot.root / "runtime"),
                    )
                    disable_shm = os.getenv("MANUSCRIPT_DESK_DISABLE_DEV_SHM_USAGE", "").strip().lower() in (
                        "1",
                        "true",
                        "yes",
                    )
                    slot.browser = await self._pw.chromium.launch(
                        executable_path=_chromium_path(),
                        headless=headless,
                        env=env,
                        timeout=30000,
                        handle_sigint=False,
                        handle_sigterm=False,
                        handle_sighup=False,
                        ignore_default_args=[] if disable_shm else ["--disable-dev-shm-usage"],
                        args=["--disable-gpu", "--blink-settings=imagesEnabled=false"],
                    )
                    slot.headless = headless
                    return slot.browser
                except Exception:
                    await slot.retire()
                    raise BrowserLaunchError() from None

    def _expire(self, slot):
        async def expire():
            async with slot.lock:
                if not slot.users:
                    try:
                        await slot.retire()
                    except BrowserLaunchError:
                        logger.warning("idle browser cleanup failed")

        task = asyncio.create_task(expire())
        self._maintenance.add(task)
        task.add_done_callback(self._maintenance.discard)

    async def _run(self, operation, headless):
        job = asyncio.current_task()
        self._jobs.add(job)
        try:
            if self._stop.is_set():
                raise PoolStopped()
            return await asyncio.wait_for(self._attempt(operation, headless), self.timeout)
        except (asyncio.TimeoutError, PlaywrightTimeout):
            raise BrowserTimeoutError() from None
        finally:
            self._jobs.discard(job)

    async def _attempt(self, operation, headless):
        async with self._permits:
            # No await between choosing and reserving. Spread work over both instances.
            slot = min(self._slots, key=lambda s: s.users)
            if slot.idle:
                slot.idle.cancel()
                slot.idle = None
            slot.users += 1
            try:
                browser = await self._browser(slot, headless)
                context = None
                page = None
                crashed = asyncio.Event()
                try:
                    context = await browser.new_context(
                        accept_downloads=False, service_workers="block", viewport={"width": 1920, "height": 1080}
                    )
                    context.set_default_timeout(20000)
                    context.set_default_navigation_timeout(30000)
                    page = await context.new_page()
                    page.on("crash", lambda _: crashed.set())
                    result = await operation(page)
                    if crashed.is_set() or page.is_closed() or not browser.is_connected():
                        raise BrowserTabCrashedError()
                    return result
                except SafeTrackingError:
                    raise
                except Error as exc:
                    if crashed.is_set() or not browser.is_connected() or (page and page.is_closed()):
                        raise BrowserTabCrashedError() from None
                    if isinstance(exc, PlaywrightTimeout):
                        raise BrowserTimeoutError() from None
                    if not page:
                        raise BrowserLaunchError() from None
                    raise ProviderUnavailableError() from None
                finally:
                    if context is not None:
                        try:
                            await asyncio.wait_for(context.close(), 4)
                        except (Error, asyncio.TimeoutError):
                            async with slot.lock:
                                if browser is slot.browser:
                                    await slot.retire()
            finally:
                slot.users -= 1
                if not slot.users and not self._stop.is_set():
                    slot.idle = self._loop.call_later(self.idle_seconds, self._expire, slot)


def diagnose():
    async def check(page):
        await page.set_content("<title>Offline check</title>")
        return await page.title() == "Offline check"

    pool = BrowserPool(1)
    try:
        return pool.run(check)
    finally:
        pool.close()


if __name__ == "__main__":
    raise SystemExit(0 if diagnose() else 1)
