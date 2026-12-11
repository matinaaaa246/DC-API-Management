import asyncio
import logging
import os
import time
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple

from playwright.async_api import async_playwright

from app.browser_pool import SharedBrowserPool
from app.config import settings
from app.cookie_manager import CookieManager, NoAvailableCookieError
from app.cookie_shield import is_transient_error
from app.database import Database

logger = logging.getLogger(__name__)


class ProviderError(Exception):
    """Base error raised by AI web providers."""


class ResourceExhaustedError(ProviderError):
    """Raised when a cookie/account reaches its message or rate limit."""


class CookieExpiredError(ProviderError):
    """Raised when a cookie is invalid, logged out, or redirected to login."""


@dataclass
class ProviderResult:
    text: str
    provider: str
    cookie_filename: str
    latency_ms: int


# ------------------------------------------------------------------
# Low-RAM Selective Resource Filter
# ------------------------------------------------------------------
BLOCKED_RESOURCE_TYPES = frozenset(
    {
        "image",
        "media",
        "font",
        "texttrack",
        "manifest",
        "beacon",
        "csp_report",
        "ping",
    }
)

BLOCKED_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
    ".ico",
    ".avif",
    ".bmp",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".mp4",
    ".webm",
    ".mp3",
    ".wav",
    ".ogg",
    ".lottie",
    ".map",
)

BLOCKED_URL_SUBSTRINGS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "lh3.googleusercontent.com",
    "gstatic.com/images/",
    "gstatic.com/lamda/images/",
    "intercom.io",
    "intercomcdn.com",
    "segment.io",
    "segment.com",
    "datadoghq.com",
    "sentry.io",
    "facebook.net",
    "hotjar.com",
    "mixpanel.com",
    "amplitude.com",
    "fullstory.com",
    "clarity.ms",
    "play.google.com/log",
    "ogs.google.com",
    "i.ytimg.com",
)

LOW_RAM_INIT_SCRIPT = """
(() => {
    try {
        const style = document.createElement('style');
        style.textContent = `
            *, *::before, *::after {
                animation-duration: 0.001ms !important;
                animation-iteration-count: 1 !important;
                transition-duration: 0.001ms !important;
                scroll-behavior: auto !important;
            }
            img, video, audio, picture { display: none !important; }
        `;
        (document.head || document.documentElement).appendChild(style);
    } catch (_) {}
})();
"""


def should_block_request(
    url: str,
    resource_type: str,
    block_stylesheets: bool = False,
) -> bool:
    """
    Decide whether a browser sub-request should be aborted to save RAM and bandwidth.
    Keeps essential document, JS, XHR/fetch, SSE/EventSource, and structural CSS intact.
    """
    low_url = (url or "").lower()
    if not low_url or low_url.startswith(("data:", "blob:", "about:")):
        return False

    rtype = (resource_type or "").lower()
    if rtype in BLOCKED_RESOURCE_TYPES:
        return True
    if block_stylesheets and rtype == "stylesheet":
        return True

    # Strip query string / fragment before checking file extension
    clean_path = low_url.split("?", 1)[0].split("#", 1)[0]
    if clean_path.endswith(BLOCKED_EXTENSIONS):
        return True

    for pattern in BLOCKED_URL_SUBSTRINGS:
        if pattern in low_url:
            return True

    return False


def build_low_ram_browser_args() -> List[str]:
    base_args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-accelerated-2d-canvas",
        "--disable-extensions",
    ]
    if not settings.LOW_RAM_MODE:
        return base_args

    extra = [
        "--disable-software-rasterizer",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-breakpad",
        "--disable-component-extensions-with-background-pages",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-domain-reliability",
        "--disable-features=Translate,BackForwardCache,AcceptCHFrame,MediaRouter,OptimizationHints,InterestFeedContentSuggestions,AudioServiceOutOfProcess",
        "--disable-hang-monitor",
        "--disable-ipc-flooding-protection",
        "--disable-notifications",
        "--disable-popup-blocking",
        "--disable-renderer-backgrounding",
        "--disable-sync",
        "--metrics-recording-only",
        "--mute-audio",
        "--no-default-browser-check",
        "--no-first-run",
        "--blink-settings=imagesEnabled=false",
        f"--js-flags=--max-old-space-size={settings.BROWSER_JS_MAX_HEAP_MB}",
    ]
    # Only pin renderer-process-limit=1 when a browser runs 1 context at a time;
    # under multi-context concurrency (e.g. 10 tabs/browser for 40 concurrent), let Chromium isolate tabs safely!
    if settings.MAX_CONTEXTS_PER_BROWSER <= 1:
        extra.append("--renderer-process-limit=1")
    return base_args + extra


class BaseProvider(ABC):
    provider_name: str = ""
    cooldown_seconds: int = 3600

    def __init__(
        self,
        db: Database,
        cookie_manager: CookieManager,
        max_concurrency: int = 20,
        global_semaphore: Optional[asyncio.Semaphore] = None,
        browser_pool: Optional[SharedBrowserPool] = None,
    ):
        self.db = db
        self.cookie_manager = cookie_manager
        self.semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self.global_semaphore = global_semaphore
        self.browser_pool = browser_pool

    async def _is_headless(self, setting_key: str, default_val: bool) -> bool:
        val = await self.db.get_setting(setting_key)
        if val is None:
            return default_val
        return val.strip().lower() in ("1", "true", "yes", "on")

    @asynccontextmanager
    async def _acquire_browser_slot(self) -> AsyncIterator[None]:
        wait_timeout = settings.QUEUE_WAIT_TIMEOUT_SECONDS
        acquired_global = False
        acquired_local = False
        try:
            if self.global_semaphore is not None:
                try:
                    await asyncio.wait_for(self.global_semaphore.acquire(), timeout=wait_timeout)
                    acquired_global = True
                except asyncio.TimeoutError as exc:
                    raise ProviderError("صف پردازش سرور پر است (ترافیک بالا). لطفاً چند ثانیه دیگر تلاش کنید.") from exc

            try:
                await asyncio.wait_for(self.semaphore.acquire(), timeout=wait_timeout)
                acquired_local = True
            except asyncio.TimeoutError as exc:
                raise ProviderError(
                    f"صف پردازش سرویس {self.provider_name} پر است. لطفاً چند ثانیه دیگر تلاش کنید."
                ) from exc

            yield
        finally:
            if acquired_local:
                self.semaphore.release()
            if acquired_global and self.global_semaphore is not None:
                self.global_semaphore.release()

    @staticmethod
    async def _launch_chromium(p: Any, headless: bool, args: Optional[List[str]] = None) -> Any:
        launch_args = args if args is not None else build_low_ram_browser_args()
        exe_path = getattr(p.chromium, "executable_path", "")
        if exe_path and os.path.exists(exe_path):
            return await p.chromium.launch(headless=headless, args=launch_args)

        for channel in ("chrome", "msedge"):
            try:
                return await p.chromium.launch(headless=headless, channel=channel, args=launch_args)
            except Exception:
                continue

        return await p.chromium.launch(headless=headless, args=launch_args)

    @asynccontextmanager
    async def _open_context_on_browser(
        self,
        browser: Any,
        storage_state: Dict[str, Any],
        user_agent: Optional[str] = None,
    ) -> AsyncIterator[Tuple[Any, Any]]:
        context = None
        page = None
        stats = {"blocked": 0, "allowed": 0}
        try:
            ctx_kwargs: Dict[str, Any] = {
                "storage_state": storage_state,
                "viewport": {
                    "width": settings.BROWSER_VIEWPORT_WIDTH,
                    "height": settings.BROWSER_VIEWPORT_HEIGHT,
                },
                "device_scale_factor": 1,
                "locale": "en-US",
                "timezone_id": "UTC",
                "service_workers": "block",
                "reduced_motion": "reduce",
            }
            if user_agent:
                ctx_kwargs["user_agent"] = user_agent

            context = await browser.new_context(**ctx_kwargs)

            if settings.LOW_RAM_MODE:
                block_css = settings.BLOCK_STYLESHEETS

                async def _filter_route(route: Any) -> None:
                    req = route.request
                    if should_block_request(req.url, req.resource_type, block_stylesheets=block_css):
                        stats["blocked"] += 1
                        try:
                            await route.abort()
                        except Exception:
                            pass
                    else:
                        stats["allowed"] += 1
                        try:
                            await route.continue_()
                        except Exception:
                            pass

                await context.route("**/*", _filter_route)
                await context.add_init_script(LOW_RAM_INIT_SCRIPT)

            page = await context.new_page()
            yield context, page
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            logger.debug(
                "[%s] Context closed (blocked=%d heavy requests, allowed=%d essential requests)",
                self.provider_name,
                stats["blocked"],
                stats["allowed"],
            )

    @asynccontextmanager
    async def open_minimal_page(
        self,
        headless: bool,
        storage_state: Dict[str, Any],
        user_agent: Optional[str] = None,
    ) -> AsyncIterator[Tuple[Any, Any]]:
        """
        Open a lightweight isolated BrowserContext & page with selective resource blocking.
        Uses SharedBrowserPool (4 shared Chromium processes x 10 contexts = 40 simultaneous!)
        when available, falling back to an ephemeral Chromium process otherwise.
        """
        launch_args = build_low_ram_browser_args()
        if self.browser_pool is not None:
            async with self.browser_pool.acquire_browser(headless=headless, launch_args=launch_args) as browser:
                async with self._open_context_on_browser(browser, storage_state, user_agent=user_agent) as pair:
                    yield pair
        else:
            async with async_playwright() as p:
                browser = await self._launch_chromium(p, headless=headless, args=launch_args)
                try:
                    async with self._open_context_on_browser(browser, storage_state, user_agent=user_agent) as pair:
                        yield pair
                finally:
                    try:
                        await browser.close()
                    except Exception:
                        pass

    async def persist_refreshed_state(
        self,
        cookie_path: Path,
        context: Any,
        original_state: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Atomically merge, validate, backup, and save refreshed session cookies/localStorage."""
        saved = await self.cookie_manager.shield.safe_persist_context_state(
            provider=self.provider_name,
            cookie_path=cookie_path,
            context=context,
            original_state=original_state,
        )
        if saved:
            self.cookie_manager.invalidate_cache(self.provider_name, cookie_path.name)
        return saved

    async def _is_logged_out_page(self, page: Any) -> bool:
        cur_url = (page.url or "").lower()
        return any(tok in cur_url for tok in ("/login", "/signin", "/sign_in", "accounts.google.com"))

    async def keepalive_cookie(self, filename: str) -> bool:
        """
        Zero-quota session keep-alive: loads the provider's base page in a pooled Low-RAM context
        without sending any prompt, refreshes rotating cookies/tokens, and atomically persists them.
        """
        target_url = getattr(self, "target_url", "")
        if not target_url:
            return False
        try:
            async with self.cookie_manager.acquire_specific_cookie(self.provider_name, filename) as (
                _rec,
                cookie_path,
                storage_state,
            ):
                headless = await self._is_headless(
                    f"{self.provider_name}_headless",
                    getattr(settings, f"{self.provider_name.upper()}_HEADLESS", True),
                )
                async with self._acquire_browser_slot():
                    async with self.open_minimal_page(headless=headless, storage_state=storage_state) as (
                        context,
                        page,
                    ):
                        await page.goto(target_url, wait_until="domcontentloaded", timeout=35000)
                        await asyncio.sleep(3.0)
                        if await self._is_logged_out_page(page):
                            logger.warning(
                                "[CookieShield] Keep-alive noticed logged-out page for %s/%s; skipping save.",
                                self.provider_name,
                                filename,
                            )
                            return False
                        saved = await self.persist_refreshed_state(cookie_path, context, storage_state)
                        if saved:
                            await self.db.update_cookie_health(
                                provider=self.provider_name,
                                filename=filename,
                                status="healthy",
                                error_message="",
                                exhausted_until=0.0,
                            )
                        return saved
        except Exception as e:
            logger.debug("[CookieShield] Keep-alive skipped/failed for %s/%s: %s", self.provider_name, filename, e)
            return False

    @abstractmethod
    async def execute_with_cookie(
        self,
        cookie_path: Path,
        storage_state: Dict[str, Any],
        prompt: str,
        prompt2: str = "",
        timeout_seconds: Optional[int] = None,
        is_health_check: bool = False,
    ) -> str:
        """Run a prompt using a specific cookie storage state."""

    async def process_prompt(
        self,
        prompt: str,
        prompt2: str = "",
        allowed_cookies: Optional[List[str]] = None,
    ) -> ProviderResult:
        tried: Set[str] = set()
        last_error: Optional[Exception] = None
        max_attempts = max(1, settings.MAX_COOKIE_FAILOVER_RETRIES)

        for attempt in range(1, max_attempts + 1):
            try:
                async with self.cookie_manager.acquire_next_cookie(
                    self.provider_name,
                    allowed_filenames=allowed_cookies,
                    exclude_filenames=tried,
                ) as (cookie_record, cookie_path, storage_state):
                    filename = cookie_record["filename"]
                    tried.add(filename)
                    start = time.perf_counter()
                    shield = self.cookie_manager.shield

                    # Smooth per-cookie rest pacing to prevent rapid-fire hammering on the same session
                    await shield.wait_for_cookie_pace(self.provider_name, filename)

                    async with self._acquire_browser_slot():
                        try:
                            text = await self.execute_with_cookie(
                                cookie_path=cookie_path,
                                storage_state=storage_state,
                                prompt=prompt,
                                prompt2=prompt2,
                                is_health_check=False,
                            )
                        except ResourceExhaustedError as e:
                            last_error = e
                            logger.warning(
                                "[%s] Cookie %s exhausted: %s (attempt %d/%d)",
                                self.provider_name,
                                filename,
                                e,
                                attempt,
                                max_attempts,
                            )
                            await self.db.mark_cookie_exhausted(
                                self.provider_name,
                                filename,
                                self.cooldown_seconds,
                                str(e),
                            )
                            continue
                        except CookieExpiredError as e:
                            last_error = e
                            permanent, strikes, grace_sec = shield.evaluate_expired_error(self.provider_name, filename)
                            if permanent:
                                logger.warning(
                                    "[%s] Cookie %s confirmed expired (strike %d): %s (attempt %d/%d)",
                                    self.provider_name,
                                    filename,
                                    strikes,
                                    e,
                                    attempt,
                                    max_attempts,
                                )
                                await self.db.record_cookie_usage(
                                    self.provider_name,
                                    filename,
                                    success=False,
                                    error_message=str(e),
                                    mark_status="expired",
                                )
                            else:
                                logger.warning(
                                    "[%s] Cookie %s 1st-strike auth glitch (quarantined %ds instead of permanent expire): %s",
                                    self.provider_name,
                                    filename,
                                    grace_sec,
                                    e,
                                )
                                await self.db.mark_cookie_exhausted(
                                    self.provider_name,
                                    filename,
                                    grace_sec,
                                    f"قرنطینه محافظتی (احتمال اختلال موقت سشن): {e}",
                                )
                            continue
                        except Exception as e:
                            last_error = e
                            if is_transient_error(e):
                                strikes, cooldown = shield.evaluate_transient_error(self.provider_name, filename)
                                logger.warning(
                                    "[%s] Cookie %s transient error (strike %d, quarantined %ds): %s (attempt %d/%d)",
                                    self.provider_name,
                                    filename,
                                    strikes,
                                    cooldown,
                                    e,
                                    attempt,
                                    max_attempts,
                                )
                                await self.db.mark_cookie_exhausted(
                                    self.provider_name,
                                    filename,
                                    cooldown,
                                    f"قرنطینه موقت شبکه/پروکسی ({cooldown}s): {e}",
                                )
                            else:
                                logger.error(
                                    "[%s] Cookie %s error: %s (attempt %d/%d)",
                                    self.provider_name,
                                    filename,
                                    e,
                                    attempt,
                                    max_attempts,
                                )
                                await self.db.record_cookie_usage(
                                    self.provider_name,
                                    filename,
                                    success=False,
                                    error_message=str(e),
                                    mark_status="error",
                                )
                            continue

                    latency_ms = int((time.perf_counter() - start) * 1000)
                    await self.db.record_cookie_usage(self.provider_name, filename, success=True)
                    hit_soft_cap, soft_cd = shield.record_success(self.provider_name, filename)
                    if hit_soft_cap and soft_cd > 0:
                        logger.info(
                            "[CookieShield] Cookie %s/%s reached hourly soft cap; resting %ds to prevent burnout.",
                            self.provider_name,
                            filename,
                            soft_cd,
                        )
                        await self.db.mark_cookie_exhausted(
                            self.provider_name,
                            filename,
                            soft_cd,
                            f"استراحت محافظتی کوکی ({soft_cd}s) پس از رسیدن به سقف ساعتی ایمن",
                        )
                    return ProviderResult(
                        text=text,
                        provider=self.provider_name,
                        cookie_filename=filename,
                        latency_ms=latency_ms,
                    )

            except NoAvailableCookieError as e:
                if last_error is not None:
                    raise last_error from e
                raise ResourceExhaustedError(str(e)) from e

        if last_error is not None:
            raise last_error
        raise ProviderError(f"درخواست برای سرویس {self.provider_name} با خطا مواجه شد.")

    async def test_cookie(
        self,
        filename: str,
        prompt: str = "hi",
        timeout_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Test a specific cookie by sending a real prompt (default: 'hi').
        Updates DB health status and returns a detailed result dict.
        """
        start = time.perf_counter()
        timeout = timeout_seconds or settings.HEALTH_CHECK_TIMEOUT_SECONDS
        try:
            async with self.cookie_manager.acquire_specific_cookie(self.provider_name, filename) as (
                _rec,
                cookie_path,
                storage_state,
            ):
                async with self._acquire_browser_slot():
                    reply = await self.execute_with_cookie(
                        cookie_path=cookie_path,
                        storage_state=storage_state,
                        prompt=prompt,
                        prompt2="",
                        timeout_seconds=timeout,
                        is_health_check=True,
                    )

            latency_ms = int((time.perf_counter() - start) * 1000)
            preview = reply.replace("\n", " ").strip()[:120]
            self.cookie_manager.shield._expired_strikes.pop((self.provider_name, filename), None)
            self.cookie_manager.shield._transient_strikes.pop((self.provider_name, filename), None)
            await self.db.update_cookie_health(
                provider=self.provider_name,
                filename=filename,
                status="healthy",
                latency_ms=latency_ms,
                response_preview=preview,
                error_message="",
                exhausted_until=0.0,
            )
            return {
                "provider": self.provider_name,
                "filename": filename,
                "ok": True,
                "status": "healthy",
                "latency_ms": latency_ms,
                "response_preview": preview,
                "error": "",
            }

        except ResourceExhaustedError as e:
            latency_ms = int((time.perf_counter() - start) * 1000)
            until = time.time() + self.cooldown_seconds
            await self.db.update_cookie_health(
                provider=self.provider_name,
                filename=filename,
                status="exhausted",
                latency_ms=latency_ms,
                response_preview="",
                error_message=str(e),
                exhausted_until=until,
            )
            return {
                "provider": self.provider_name,
                "filename": filename,
                "ok": False,
                "status": "exhausted",
                "latency_ms": latency_ms,
                "response_preview": "",
                "error": str(e),
            }

        except CookieExpiredError as e:
            latency_ms = int((time.perf_counter() - start) * 1000)
            await self.db.update_cookie_health(
                provider=self.provider_name,
                filename=filename,
                status="expired",
                latency_ms=latency_ms,
                response_preview="",
                error_message=str(e),
                exhausted_until=0.0,
            )
            return {
                "provider": self.provider_name,
                "filename": filename,
                "ok": False,
                "status": "expired",
                "latency_ms": latency_ms,
                "response_preview": "",
                "error": str(e),
            }

        except Exception as e:
            latency_ms = int((time.perf_counter() - start) * 1000)
            await self.db.update_cookie_health(
                provider=self.provider_name,
                filename=filename,
                status="error",
                latency_ms=latency_ms,
                response_preview="",
                error_message=str(e),
                exhausted_until=0.0,
            )
            return {
                "provider": self.provider_name,
                "filename": filename,
                "ok": False,
                "status": "error",
                "latency_ms": latency_ms,
                "response_preview": "",
                "error": str(e),
            }
