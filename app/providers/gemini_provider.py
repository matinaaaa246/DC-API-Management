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


class GeminiProvider(BaseProvider):
    """
    Project 3 — Google Gemini (gemini.google.com) browser automation using cookies from COOKIES3/.
    Supports both English and Persian Google account UIs.
    """

    provider_name = "gemini"
    target_url = "https://gemini.google.com/app"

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
            max_concurrency=settings.GEMINI_MAX_CONCURRENCY,
            global_semaphore=global_semaphore,
            browser_pool=browser_pool,
        )
        self.cooldown_seconds = settings.GEMINI_COOLDOWN_SECONDS

    async def _is_logged_out_page(self, page: Any) -> bool:
        return await self._is_logged_out(page)

    @staticmethod
    async def _is_logged_out(page: Any) -> bool:
        url = page.url.lower()
        if "accounts.google.com" in url or "/signin" in url:
            return True
        sign_in_sel = (
            'a:has-text("Sign in"), button:has-text("Sign in"), '
            'a:has-text("ورود به سیستم"), button:has-text("ورود به سیستم")'
        )
        try:
            loc = page.locator(sign_in_sel)
            cnt = await loc.count()
            for i in range(min(cnt, 5)):
                if await loc.nth(i).is_visible():
                    return True
            return False
        except Exception:
            return False

    @staticmethod
    async def _extract_latest_response(page: Any) -> Dict[str, Any]:
        return await page.evaluate(
            """() => {
                const selectors = [
                    'model-response .markdown',
                    'message-content .markdown',
                    '.model-response-text',
                    'model-response message-content',
                    'model-response'
                ];
                for (const sel of selectors) {
                    const els = document.querySelectorAll(sel);
                    if (els.length > 0) {
                        const last = els[els.length - 1];
                        const clone = last.cloneNode(true);
                        clone.querySelectorAll(
                            'button, mat-icon, .thoughts-container, [class*="thought"], .feedback-buttons, message-actions'
                        ).forEach(n => n.remove());
                        const txt = (clone.innerText || '').trim();
                        return { count: els.length, text: txt };
                    }
                }
                return { count: 0, text: '' };
            }"""
        )

    async def _send_single_turn(
        self,
        page: Any,
        prompt: str,
        timeout_seconds: int,
        stable_checks: int,
    ) -> str:
        prompt_selector = (
            'div.ql-editor[contenteditable="true"], '
            'rich-textarea div[contenteditable="true"], '
            'div[role="textbox"][contenteditable="true"], '
            'textarea'
        )
        send_selector = (
            'button[aria-label*="ارسال"], '
            'button[aria-label*="Send"], '
            'button.send-button, '
            'button[mattooltip*="ارسال"], '
            'button[mattooltip*="Send"], '
            '.send-button-container button'
        )

        prev_data = await self._extract_latest_response(page)
        prev_count = int(prev_data.get("count", 0))

        box = page.locator(prompt_selector).first
        await box.wait_for(state="visible", timeout=min(45000, timeout_seconds * 1000))
        await box.click()
        await asyncio.sleep(0.3)

        # Insert prompt reliably so Angular/Quill updates its model and enables the Send button
        if len(prompt) <= 120 and "\n" not in prompt:
            await page.keyboard.type(prompt, delay=15)
        else:
            await page.evaluate(
                """(text) => {
                    const el = document.querySelector(
                        'div.ql-editor[contenteditable="true"], rich-textarea div[contenteditable="true"], div[role="textbox"][contenteditable="true"], textarea'
                    );
                    if (el) {
                        el.focus();
                        document.execCommand("selectAll", false, null);
                        document.execCommand("insertText", false, text);
                        el.dispatchEvent(new Event("input", { bubbles: true }));
                    }
                }""",
                prompt,
            )

        await asyncio.sleep(0.5)

        send_btn = page.locator(send_selector).first
        clicked = False
        if await send_btn.count() > 0:
            try:
                if await send_btn.is_visible() and await send_btn.is_enabled():
                    await send_btn.click()
                    clicked = True
            except Exception:
                clicked = False
        if not clicked:
            await page.keyboard.press("Enter")

        deadline = asyncio.get_running_loop().time() + timeout_seconds
        last_text = ""
        same_count = 0

        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(1.0)
            if await self._is_logged_out(page):
                raise CookieExpiredError("سشن Gemini منقضی شده است.")

            data = await self._extract_latest_response(page)
            cur_count = int(data.get("count", 0))
            cur_text = str(data.get("text", "")).strip()

            if cur_count <= prev_count or not cur_text:
                continue

            if cur_text == last_text:
                same_count += 1
                if same_count >= stable_checks:
                    break
            else:
                same_count = 0
                last_text = cur_text
        else:
            if not last_text:
                raise ProviderError("پاسخی از Gemini در زمان مجاز دریافت نشد (timeout).")

        low = last_text.lower()
        if any(p in low for p in ("reached your limit", "too many requests", "quota exceeded")):
            raise ResourceExhaustedError("کوکی Gemini به محدودیت استفاده رسیده است.")

        if not last_text:
            raise ProviderError("پاسخ دریافتی از Gemini خالی بود.")

        return last_text

    async def execute_with_cookie(
        self,
        cookie_path: Path,
        storage_state: Dict[str, Any],
        prompt: str,
        prompt2: str = "",
        timeout_seconds: Optional[int] = None,
        is_health_check: bool = False,
    ) -> str:
        timeout = timeout_seconds or settings.GEMINI_TIMEOUT_SECONDS
        headless = await self._is_headless("gemini_headless", settings.GEMINI_HEADLESS)
        stable_checks = 2 if is_health_check else 3

        logger.info("[gemini] Opening pooled Low-RAM context (headless=%s) for %s", headless, cookie_path.name)
        async with self.open_minimal_page(
            headless=headless,
            storage_state=storage_state,
        ) as (context, page):
            await page.goto(
                self.target_url,
                wait_until="domcontentloaded",
                timeout=min(60000, timeout * 1000),
            )
            await asyncio.sleep(3.5)

            if await self._is_logged_out(page):
                raise CookieExpiredError(f"کوکی {cookie_path.name} منقضی شده (نیاز به ورود مجدد به حساب گوگل).")

            answer = await self._send_single_turn(page, prompt, timeout, stable_checks)
            if prompt2 and prompt2.strip():
                answer = await self._send_single_turn(page, prompt2.strip(), timeout, stable_checks)

            # Atomically merge, validate, backup & persist refreshed storage state back to COOKIES3
            await self.persist_refreshed_state(cookie_path, context, storage_state)

            return answer.strip()
