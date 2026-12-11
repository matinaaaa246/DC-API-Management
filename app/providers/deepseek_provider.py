import asyncio
import logging
import re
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


class DeepSeekProvider(BaseProvider):
    """
    Project 2 — DeepSeek (chat.deepseek.com) browser automation using cookies from COOKIES2/.
    Preserves two-step chained prompts (prompt1 + prompt2) and thought-block stripping.
    """

    provider_name = "deepseek"
    target_url = "https://chat.deepseek.com/"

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
            max_concurrency=settings.DEEPSEEK_MAX_CONCURRENCY,
            global_semaphore=global_semaphore,
            browser_pool=browser_pool,
        )
        self.cooldown_seconds = settings.DEEPSEEK_COOLDOWN_SECONDS

    @staticmethod
    async def _get_message_count(page: Any) -> int:
        return int(
            await page.evaluate(
                "document.querySelectorAll('.ds-markdown, .prose, .markdown-body').length"
            )
        )

    @staticmethod
    async def _wait_for_generation(
        page: Any,
        prev_message_count: int,
        timeout_seconds: int,
        stable_seconds: int,
    ) -> str:
        await asyncio.sleep(2)
        last_text = ""
        unchanged_time = 0
        wait_time = 0

        while wait_time < timeout_seconds:
            data = await page.evaluate(
                """() => {
                    let els = document.querySelectorAll('.ds-markdown, .prose, .markdown-body');
                    if (els.length === 0) return { count: 0, text: "" };

                    let lastEl = els[els.length - 1];
                    let clone = lastEl.cloneNode(true);

                    let thoughts = clone.querySelectorAll(
                        'details, .deepseek-thought, [class*="think"], [class*="thought"]'
                    );
                    thoughts.forEach(t => t.remove());

                    return { count: els.length, text: clone.innerText.trim() };
                }"""
            )

            current_count = data["count"]
            current_text = data["text"]

            if current_count <= prev_message_count:
                await asyncio.sleep(1)
                wait_time += 1
                continue

            if current_text != "" and current_text == last_text:
                unchanged_time += 1
                if unchanged_time >= stable_seconds:
                    return current_text
            else:
                if current_text != "":
                    last_text = current_text
                    unchanged_time = 0

            await asyncio.sleep(1)
            wait_time += 1

        if last_text:
            return last_text
        raise ProviderError("پاسخی از DeepSeek در زمان مجاز دریافت نشد (timeout).")

    @staticmethod
    async def _fill_and_submit(page: Any, text: str, timeout_seconds: int) -> int:
        # Poll for textarea while watching for client-side redirect to /sign_in
        box_deadline = asyncio.get_running_loop().time() + min(45, timeout_seconds)
        box = page.locator("textarea").first
        while asyncio.get_running_loop().time() < box_deadline:
            cur_url = page.url.lower()
            if "/sign_in" in cur_url or "/login" in cur_url:
                raise CookieExpiredError("کوکی DeepSeek منقضی شده (انتقال به صفحه ورود).")
            try:
                if await box.count() > 0 and await box.is_visible():
                    break
            except Exception:
                pass
            await asyncio.sleep(0.5)
        else:
            if "/sign_in" in page.url.lower() or "/login" in page.url.lower():
                raise CookieExpiredError("کوکی DeepSeek منقضی شده (انتقال به صفحه ورود).")
            raise ProviderError("باکس چت DeepSeek در زمان مجاز بارگذاری نشد (timeout).")

        await box.click()
        await page.evaluate(
            """(value) => {
                const el = document.querySelector("textarea");
                if (!el) return;
                const setter = Object.getOwnPropertyDescriptor(
                    window.HTMLTextAreaElement.prototype, "value"
                ).set;
                setter.call(el, value);
                el.dispatchEvent(new Event("input", { bubbles: true }));
            }""",
            text,
        )
        await asyncio.sleep(0.8)
        prev_count = await DeepSeekProvider._get_message_count(page)
        await box.press("Enter")
        return prev_count

    async def execute_with_cookie(
        self,
        cookie_path: Path,
        storage_state: Dict[str, Any],
        prompt: str,
        prompt2: str = "",
        timeout_seconds: Optional[int] = None,
        is_health_check: bool = False,
    ) -> str:
        timeout = timeout_seconds or settings.DEEPSEEK_TIMEOUT_SECONDS
        headless = await self._is_headless("deepseek_headless", settings.DEEPSEEK_HEADLESS)
        stable_seconds = 3 if is_health_check else 5

        logger.info("[deepseek] Opening pooled Low-RAM context (headless=%s) for %s", headless, cookie_path.name)
        async with self.open_minimal_page(
            headless=headless,
            storage_state=storage_state,
        ) as (context, page):
            await page.goto(
                self.target_url,
                wait_until="domcontentloaded",
                timeout=min(60000, timeout * 1000),
            )
            await asyncio.sleep(2.5)

            cur_url = page.url.lower()
            if "/sign_in" in cur_url or "/login" in cur_url:
                raise CookieExpiredError(f"کوکی {cookie_path.name} منقضی شده (انتقال به صفحه ورود DeepSeek).")

            prev_count = await self._fill_and_submit(page, prompt, timeout)
            ans1 = await self._wait_for_generation(page, prev_count, timeout, stable_seconds)

            if prompt2 and prompt2.strip():
                prev_count = await self._fill_and_submit(page, prompt2.strip(), timeout)
                final_text = await self._wait_for_generation(page, prev_count, timeout, stable_seconds)
            else:
                final_text = ans1

            final_text = re.sub(r"<think>.*?</think>", "", final_text, flags=re.DOTALL).strip()

            low = final_text.lower()
            if any(p in low for p in ("server is busy", "too many requests", "rate limit")):
                raise ResourceExhaustedError(f"محدودیت یا شلوغی سرور DeepSeek: {final_text[:100]}")

            if not final_text:
                raise ProviderError("پاسخ تولید شد ولی متن خروجی خالی بود.")

            # Atomically merge, validate, backup & persist refreshed storage state back to COOKIES2
            await self.persist_refreshed_state(cookie_path, context, storage_state)

            return final_text
