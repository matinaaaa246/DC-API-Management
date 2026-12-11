import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, Optional

from app.browser_pool import SharedBrowserPool
from app.config import settings
from app.cookie_manager import CookieManager
from app.database import Database
from app.providers.base import (
    BaseProvider,
    CookieExpiredError,
    ProviderError,
    ResourceExhaustedError,
)

logger = logging.getLogger(__name__)


class ClaudeProvider(BaseProvider):
    """
    Project 1 — Claude (claude.ai) browser automation using cookies from COOKIES1/.
    """

    provider_name = "claude"
    target_url = "https://claude.ai/new"

    def __init__(
        self,
        db: Database,
        cookie_manager: CookieManager,
        global_semaphore: Optional[asyncio.Semaphore] = None,
        browser_pool: Optional[SharedBrowserPool] = None,
    ):
        super().__init__(
            db=db,
            cookie_manager=cookie_manager,
            max_concurrency=settings.CLAUDE_MAX_CONCURRENCY,
            global_semaphore=global_semaphore,
            browser_pool=browser_pool,
        )
        self.cooldown_seconds = settings.CLAUDE_COOLDOWN_SECONDS

    async def _send_single_turn(
        self,
        page: Any,
        prompt: str,
        timeout_seconds: int,
        stable_checks: int,
    ) -> str:
        prompt_selector = 'div[contenteditable="true"], textarea, div.ProseMirror'
        response_selector = '.font-claude-message, .prose, div[data-message-author-role="assistant"]'

        # Wait for prompt box while actively watching for delayed client-side /login redirects
        box_deadline = asyncio.get_running_loop().time() + min(45, timeout_seconds)
        while asyncio.get_running_loop().time() < box_deadline:
            cur_url = page.url.lower()
            if "/login" in cur_url or "/signin" in cur_url:
                raise CookieExpiredError("کوکی منقضی شده (انتقال خودکار به صفحه ورود Claude).")
            loc = page.locator(prompt_selector).first
            try:
                if await loc.count() > 0 and await loc.is_visible():
                    break
            except Exception:
                pass
            await asyncio.sleep(0.5)
        else:
            if "/login" in page.url.lower() or "/signin" in page.url.lower():
                raise CookieExpiredError("کوکی منقضی شده (انتقال به صفحه ورود Claude).")
            raise ProviderError("باکس ارسال پیام در صفحه Claude پیدا نشد (timeout).")

        prev_count = await page.locator(response_selector).count()
        box = page.locator(prompt_selector).first
        await box.click()

        try:
            await box.fill(prompt)
        except Exception:
            await page.evaluate(
                """(text) => {
                    const el = document.querySelector('div[contenteditable="true"], textarea, div.ProseMirror');
                    if (el) {
                        el.focus();
                        document.execCommand("selectAll", false, null);
                        document.execCommand("insertText", false, text);
                        el.dispatchEvent(new Event("input", { bubbles: true }));
                    }
                }""",
                prompt,
            )

        await asyncio.sleep(0.4)
        send_button = page.locator(
            'button[aria-label*="Send"], button[aria-label*="ارسال"], button:has-text("Send")'
        ).first
        if await send_button.count() > 0 and await send_button.is_visible():
            await send_button.click()
        else:
            await page.keyboard.press("Enter")

        # Wait for a new assistant response block to appear
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            cur_count = await page.locator(response_selector).count()
            if cur_count > prev_count:
                break
            if "/login" in page.url or "/signin" in page.url:
                raise CookieExpiredError("Session redirected to Claude login page.")
            await asyncio.sleep(0.5)
        else:
            raise ProviderError("پاسخی از Claude در زمان مجاز دریافت نشد (timeout).")

        previous_text = ""
        same_text_count = 0
        current_text = ""

        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(1.0)
            elements = await page.query_selector_all(response_selector)
            if not elements:
                continue
            current_text = (await elements[-1].inner_text()).strip()
            if current_text and current_text == previous_text:
                same_text_count += 1
                if same_text_count >= stable_checks:
                    break
            else:
                same_text_count = 0
                previous_text = current_text

        low = current_text.lower()
        limit_phrases = (
            "message limit",
            "out of messages",
            "try again later",
            "limit reached",
            "usage limit",
        )
        if any(phrase in low for phrase in limit_phrases):
            raise ResourceExhaustedError("کوکی Claude به محدودیت ارسال پیام رسیده است.")

        if not current_text:
            raise ProviderError("پاسخ دریافتی از Claude خالی بود.")

        return current_text

    async def execute_with_cookie(
        self,
        cookie_path: Path,
        storage_state: Dict[str, Any],
        prompt: str,
        prompt2: str = "",
        timeout_seconds: Optional[int] = None,
        is_health_check: bool = False,
    ) -> str:
        timeout = timeout_seconds or settings.CLAUDE_TIMEOUT_SECONDS
        headless = await self._is_headless("claude_headless", settings.CLAUDE_HEADLESS)
        stable_checks = 2 if is_health_check else 3

        logger.info("[claude] Opening pooled Low-RAM context (headless=%s) for %s", headless, cookie_path.name)
        async with self.open_minimal_page(
            headless=headless,
            storage_state=storage_state,
        ) as (context, page):
            await page.goto(
                self.target_url,
                wait_until="domcontentloaded",
                timeout=min(60000, timeout * 1000),
            )

            if "/login" in page.url or "/signin" in page.url:
                raise CookieExpiredError(f"کوکی {cookie_path.name} منقضی شده (انتقال به صفحه ورود).")

            page_title = (await page.title()).lower()
            if "just a moment" in page_title or "challenge" in page.url.lower():
                raise ProviderError(
                    f"صفحه با چالش امنیتی/تایید هویت سایت مسدود شد (URL: {page.url})."
                )

            answer = await self._send_single_turn(page, prompt, timeout, stable_checks)
            if prompt2 and prompt2.strip():
                answer = await self._send_single_turn(page, prompt2.strip(), timeout, stable_checks)

            # Atomically merge, validate, backup & persist refreshed session cookies back to COOKIES1
            await self.persist_refreshed_state(cookie_path, context, storage_state)

            return answer.strip()
