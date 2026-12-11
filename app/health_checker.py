import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from app.config import settings
from app.cookie_manager import CookieManager
from app.database import Database
from app.providers.registry import ProviderRegistry

logger = logging.getLogger(__name__)


@dataclass
class HealthCheckReport:
    scope_label: str
    prompt: str
    total: int
    completed: int = 0
    healthy: int = 0
    exhausted: int = 0
    expired: int = 0
    errors: int = 0
    cancelled: bool = False
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    results: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def failed_targets(self) -> List[Tuple[str, str]]:
        return [
            (r["provider"], r["filename"])
            for r in self.results
            if not r.get("ok") and r.get("status") in ("expired", "error")
        ]

    @property
    def all_unhealthy_targets(self) -> List[Tuple[str, str]]:
        return [
            (r["provider"], r["filename"])
            for r in self.results
            if not r.get("ok")
        ]


ProgressCallback = Callable[[HealthCheckReport, Optional[Dict[str, Any]]], Awaitable[None]]


class HealthChecker:
    """
    Tests cookies by sending the 'hi' prompt to:
      - All cookies (COOKIES1 + COOKIES2 + COOKIES3)
      - All cookies of a specific provider (COOKIES1, COOKIES2, or COOKIES3)
      - One or multiple user-selected cookies
    Supports live progress callbacks and mid-run cancellation.
    """

    def __init__(
        self,
        db: Database,
        cookie_manager: CookieManager,
        providers: ProviderRegistry,
    ):
        self.db = db
        self.cookie_manager = cookie_manager
        self.providers = providers
        self._cancel_event = asyncio.Event()
        self._running = False
        self.last_report: Optional[HealthCheckReport] = None

    @property
    def is_running(self) -> bool:
        return self._running

    def cancel(self) -> bool:
        if self._running:
            self._cancel_event.set()
            return True
        return False

    async def resolve_targets(
        self,
        scope: str,
        custom_targets: Optional[List[Tuple[str, str]]] = None,
    ) -> Tuple[str, List[Tuple[str, str]]]:
        await self.cookie_manager.sync_all()

        if scope == "custom" and custom_targets is not None:
            deduped: List[Tuple[str, str]] = []
            seen = set()
            for item in custom_targets:
                if item not in seen:
                    seen.add(item)
                    deduped.append(item)
            return f"کوکی‌های انتخابی ({len(deduped)} مورد)", deduped

        if scope == "claude":
            cookies = await self.db.list_cookies("claude")
            return "همه کوکی‌های Claude (COOKIES1)", [("claude", c["filename"]) for c in cookies]

        if scope == "deepseek":
            cookies = await self.db.list_cookies("deepseek")
            return "همه کوکی‌های DeepSeek (COOKIES2)", [("deepseek", c["filename"]) for c in cookies]

        if scope == "gemini":
            cookies = await self.db.list_cookies("gemini")
            return "همه کوکی‌های Gemini (COOKIES3)", [("gemini", c["filename"]) for c in cookies]

        if scope == "all":
            c1 = await self.db.list_cookies("claude")
            c2 = await self.db.list_cookies("deepseek")
            c3 = await self.db.list_cookies("gemini")
            targets = (
                [("claude", c["filename"]) for c in c1]
                + [("deepseek", c["filename"]) for c in c2]
                + [("gemini", c["filename"]) for c in c3]
            )
            return "همه کوکی‌ها (COOKIES1 + COOKIES2 + COOKIES3)", targets

        raise ValueError(f"محدوده تست نامعتبر: {scope}")

    async def run(
        self,
        scope: str = "all",
        custom_targets: Optional[List[Tuple[str, str]]] = None,
        prompt: Optional[str] = None,
        on_progress: Optional[ProgressCallback] = None,
    ) -> HealthCheckReport:
        if self._running:
            raise RuntimeError("یک تست سلامت کوکی در حال اجرا است. ابتدا صبر کنید یا آن را لغو نمایید.")

        test_prompt = (prompt or settings.HEALTH_CHECK_PROMPT or "hi").strip()
        scope_label, targets = await self.resolve_targets(scope, custom_targets)

        report = HealthCheckReport(
            scope_label=scope_label,
            prompt=test_prompt,
            total=len(targets),
        )
        self.last_report = report

        if not targets:
            report.finished_at = time.time()
            return report

        self._running = True
        self._cancel_event.clear()

        try:
            for provider_name, filename in targets:
                if self._cancel_event.is_set():
                    report.cancelled = True
                    break

                provider = self.providers.get(provider_name)
                logger.info("[health] Testing %s/%s with prompt=%r", provider_name, filename, test_prompt)
                res = await provider.test_cookie(filename=filename, prompt=test_prompt)
                report.results.append(res)
                report.completed += 1

                status = res["status"]
                if status == "healthy":
                    report.healthy += 1
                elif status == "exhausted":
                    report.exhausted += 1
                elif status == "expired":
                    report.expired += 1
                else:
                    report.errors += 1

                if on_progress:
                    try:
                        await on_progress(report, res)
                    except Exception as cb_err:
                        logger.debug("[health] Progress callback error: %s", cb_err)

            report.finished_at = time.time()
            return report
        finally:
            self._running = False
            self._cancel_event.clear()
