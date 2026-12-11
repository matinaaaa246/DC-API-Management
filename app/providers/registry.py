import asyncio
from typing import Dict, Optional

from app.browser_pool import SharedBrowserPool
from app.config import settings
from app.cookie_manager import CookieManager
from app.database import Database
from app.providers.base import BaseProvider
from app.providers.claude_provider import ClaudeProvider
from app.providers.deepseek_provider import DeepSeekProvider
from app.providers.gemini_provider import GeminiProvider


class ProviderRegistry:
    def __init__(self, db: Database, cookie_manager: CookieManager):
        self.db = db
        self.cookie_manager = cookie_manager
        # Shared pooled browsers (4 processes x 10 isolated contexts = 40 concurrent requests at ~80% lower RAM!)
        self.browser_pool = SharedBrowserPool()
        self.global_browser_semaphore = asyncio.Semaphore(max(1, settings.MAX_CONCURRENT_REQUESTS))
        self._providers: Dict[str, BaseProvider] = {
            "claude": ClaudeProvider(
                db,
                cookie_manager,
                global_semaphore=self.global_browser_semaphore,
                browser_pool=self.browser_pool,
            ),
            "deepseek": DeepSeekProvider(
                db,
                cookie_manager,
                global_semaphore=self.global_browser_semaphore,
                browser_pool=self.browser_pool,
            ),
            "gemini": GeminiProvider(
                db,
                cookie_manager,
                global_semaphore=self.global_browser_semaphore,
                browser_pool=self.browser_pool,
            ),
        }

    def get(self, provider_name: str) -> BaseProvider:
        key = provider_name.strip().lower()
        if key not in self._providers:
            raise ValueError(f"سرویس ناشناخته: {provider_name}")
        return self._providers[key]

    def resolve_for_api(self, api_provider: str, requested_provider: Optional[str] = None) -> BaseProvider:
        """
        Determine which provider handles a request for a given API.
        If API provider is 'all' or 'both', client may pick 'claude', 'deepseek', or 'gemini'.
        """
        if api_provider in ("claude", "deepseek", "gemini"):
            if requested_provider and requested_provider.strip().lower() != api_provider:
                raise ValueError(
                    f"این API فقط برای سرویس '{api_provider}' تنظیم شده و از '{requested_provider}' پشتیبانی نمی‌کند."
                )
            return self.get(api_provider)

        chosen = (requested_provider or "gemini").strip().lower()
        if chosen not in self._providers:
            raise ValueError("برای API چندسرویسه، فیلد provider باید 'claude'، 'deepseek' یا 'gemini' باشد.")
        return self.get(chosen)
