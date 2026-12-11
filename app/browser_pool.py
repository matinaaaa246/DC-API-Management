import asyncio
import gc
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from playwright.async_api import async_playwright

from app.config import settings

logger = logging.getLogger(__name__)


@dataclass
class _BrowserSlot:
    slot_id: int
    headless: bool
    browser: Any
    active_contexts: int = 0
    total_uses: int = 0
    last_used_at: float = field(default_factory=time.time)
    retiring: bool = False


class SharedBrowserPool:
    """
    Scalable, Low-RAM Chromium pool designed for high concurrency (e.g., 40+ simultaneous requests).

    Instead of launching 40 separate Chromium processes (~10 GB RAM), maintains up to
    `BROWSER_POOL_SIZE` (default 4) shared Chromium processes, each hosting up to
    `MAX_CONTEXTS_PER_BROWSER` (default 10) completely isolated BrowserContexts (cookies/storage).
      - Peak capacity: BROWSER_POOL_SIZE * MAX_CONTEXTS_PER_BROWSER (default 40 concurrent)
      - Auto-recycles each browser process after BROWSER_MAX_REQUESTS_PER_PROCESS requests
        so long-running servers never suffer Chromium memory creep
      - Auto-closes idle browser processes after BROWSER_IDLE_SHUTDOWN_SECONDS so idle RAM returns to ~65 MB
    """

    def __init__(self) -> None:
        self._pw_cm: Any = None
        self._playwright: Any = None
        self._slots: List[_BrowserSlot] = []
        self._lock = asyncio.Lock()
        self._next_slot_id = 1
        self._reaper_task: Optional[asyncio.Task[Any]] = None
        self._closed = False
        self._active_total = 0

    def stats(self) -> Dict[str, Any]:
        alive = [s for s in self._slots if not s.retiring]
        return {
            "browsers_running": len(alive),
            "browser_pool_max": settings.BROWSER_POOL_SIZE,
            "active_contexts": self._active_total,
            "max_concurrent_requests": settings.MAX_CONCURRENT_REQUESTS,
            "max_contexts_per_browser": settings.MAX_CONTEXTS_PER_BROWSER,
        }

    async def start(self) -> None:
        self._closed = False
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._idle_reaper_loop(), name="browser-pool-reaper")

    async def shutdown(self) -> None:
        self._closed = True
        if self._reaper_task and not self._reaper_task.done():
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
            self._reaper_task = None

        async with self._lock:
            slots = list(self._slots)
            self._slots.clear()
            for slot in slots:
                await self._close_browser_safe(slot.browser)
            if self._pw_cm is not None:
                try:
                    await self._pw_cm.__aexit__(None, None, None)
                except Exception:
                    pass
                self._pw_cm = None
                self._playwright = None
        gc.collect()

    async def _ensure_playwright(self) -> Any:
        if self._playwright is None:
            self._pw_cm = async_playwright()
            self._playwright = await self._pw_cm.__aenter__()
        return self._playwright

    @staticmethod
    async def _launch_browser(p: Any, headless: bool, args: List[str]) -> Any:
        launch_kwargs: Dict[str, Any] = {"headless": headless, "args": args}
        if settings.BROWSER_PROXY_URL:
            launch_kwargs["proxy"] = {"server": settings.BROWSER_PROXY_URL}
        exe_path = getattr(p.chromium, "executable_path", "")
        if exe_path and os.path.exists(exe_path):
            return await p.chromium.launch(**launch_kwargs)
        for channel in ("chrome", "msedge"):
            try:
                return await p.chromium.launch(channel=channel, **launch_kwargs)
            except Exception:
                continue
        return await p.chromium.launch(**launch_kwargs)

    @staticmethod
    async def _close_browser_safe(browser: Any) -> None:
        if browser is None:
            return
        try:
            await browser.close()
        except Exception:
            pass

    @staticmethod
    def _is_connected(browser: Any) -> bool:
        try:
            return bool(browser and browser.is_connected())
        except Exception:
            return False

    async def _acquire_slot(self, headless: bool, launch_args: List[str]) -> _BrowserSlot:
        deadline = asyncio.get_running_loop().time() + settings.QUEUE_WAIT_TIMEOUT_SECONDS
        max_pool = settings.BROWSER_POOL_SIZE
        max_ctx = settings.MAX_CONTEXTS_PER_BROWSER

        while True:
            async with self._lock:
                # Prune disconnected slots
                alive_slots: List[_BrowserSlot] = []
                for s in self._slots:
                    if not self._is_connected(s.browser):
                        continue
                    alive_slots.append(s)
                self._slots = alive_slots

                # 1. Reuse least-loaded healthy slot with matching headless mode & spare context capacity
                candidates = [
                    s
                    for s in self._slots
                    if (not s.retiring)
                    and s.headless == headless
                    and s.active_contexts < max_ctx
                ]
                if candidates:
                    chosen = min(candidates, key=lambda s: s.active_contexts)
                    chosen.active_contexts += 1
                    chosen.total_uses += 1
                    chosen.last_used_at = time.time()
                    self._active_total += 1
                    return chosen

                # 2. Launch a new pooled Chromium if below BROWSER_POOL_SIZE
                active_pool_count = sum(1 for s in self._slots if not s.retiring)
                if active_pool_count < max_pool:
                    pw = await self._ensure_playwright()
                    browser = await self._launch_browser(pw, headless=headless, args=launch_args)
                    slot = _BrowserSlot(
                        slot_id=self._next_slot_id,
                        headless=headless,
                        browser=browser,
                        active_contexts=1,
                        total_uses=1,
                        last_used_at=time.time(),
                    )
                    self._next_slot_id += 1
                    self._slots.append(slot)
                    self._active_total += 1
                    logger.info(
                        "[browser-pool] Launched shared Chromium #%d (headless=%s, pool=%d/%d)",
                        slot.slot_id,
                        headless,
                        active_pool_count + 1,
                        max_pool,
                    )
                    return slot

            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("ظرفیت مرورگرها پر است و صف انتظار منقضی شد. لطفاً چند ثانیه دیگر تلاش کنید.")
            await asyncio.sleep(0.15)

    async def _release_slot(self, slot: _BrowserSlot) -> None:
        to_close = None
        run_gc = False
        async with self._lock:
            slot.active_contexts = max(0, slot.active_contexts - 1)
            slot.last_used_at = time.time()
            self._active_total = max(0, self._active_total - 1)

            # Recycle browser cleanly after N requests once all its active contexts finish
            if slot.total_uses >= settings.BROWSER_MAX_REQUESTS_PER_PROCESS:
                slot.retiring = True

            if slot.retiring and slot.active_contexts == 0:
                if slot in self._slots:
                    self._slots.remove(slot)
                to_close = slot.browser
                run_gc = True

        if to_close is not None:
            logger.info("[browser-pool] Recycling Chromium #%d after %d requests", slot.slot_id, slot.total_uses)
            await self._close_browser_safe(to_close)
        if run_gc:
            gc.collect()

    async def _idle_reaper_loop(self) -> None:
        """Periodically closes idle shared browsers so idle RAM drops back to baseline."""
        while not self._closed:
            await asyncio.sleep(30)
            idle_limit = settings.BROWSER_IDLE_SHUTDOWN_SECONDS
            if idle_limit <= 0:
                continue
            now = time.time()
            to_close: List[Tuple[int, Any]] = []
            async with self._lock:
                remaining: List[_BrowserSlot] = []
                for s in self._slots:
                    if s.active_contexts == 0 and (now - s.last_used_at) >= idle_limit:
                        to_close.append((s.slot_id, s.browser))
                    else:
                        remaining.append(s)
                self._slots = remaining

            if to_close:
                for sid, br in to_close:
                    logger.info("[browser-pool] Closing idle Chromium #%d to free RAM", sid)
                    await self._close_browser_safe(br)
                gc.collect()

    @asynccontextmanager
    async def acquire_browser(self, headless: bool, launch_args: List[str]) -> AsyncIterator[Any]:
        slot = await self._acquire_slot(headless=headless, launch_args=launch_args)
        try:
            yield slot.browser
        finally:
            await self._release_slot(slot)
