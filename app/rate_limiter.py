import asyncio
import math
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, Optional

from app.database import Database


@dataclass
class QuotaBlockedError(Exception):
    status_code: int
    error_code: str
    detail: str
    retry_after: Optional[int] = None

    def __str__(self) -> str:
        return self.detail


class QuotaReservation:
    """Represents 1 reserved in-flight slot that can be committed atomically with DB logging."""

    def __init__(self, guard: "QuotaGuard", api: Dict[str, Any]):
        self._guard = guard
        self.api = api
        self._released = False

    async def commit_log(self, **log_kwargs: Any) -> None:
        """Write request log and release the in-flight slot atomically under the per-API lock."""
        api_id = self.api["id"]
        lock = self._guard._get_lock(api_id)
        async with lock:
            await self._guard.db.log_request(api_id=api_id, **log_kwargs)
            if not self._released:
                self._guard._decrement_inflight_unlocked(api_id)
                self._released = True

    async def release(self) -> None:
        if self._released:
            return
        api_id = self.api["id"]
        lock = self._guard._get_lock(api_id)
        async with lock:
            if not self._released:
                self._guard._decrement_inflight_unlocked(api_id)
                self._released = True


class QuotaGuard:
    """
    Atomic per-API lifecycle & rate-limit enforcement.
    Supports:
      - Active / Disabled / Temporary Freeze (with auto-unfreeze on expiry)
      - Optional API expiration timestamp
      - Optional max prompt length
      - Total limit (e.g., 100 total requests)
      - Rolling hourly limit (e.g., 10 requests / hour)
      - Rolling daily limit (24h window)
      - Rolling minute limit (60s window)
      - In-flight reservation to prevent concurrent bursts from bypassing limits
    """

    def __init__(self, db: Database):
        self.db = db
        self._locks: Dict[int, asyncio.Lock] = {}
        self._inflight: Dict[int, int] = {}

    def _get_lock(self, api_id: int) -> asyncio.Lock:
        if api_id not in self._locks:
            self._locks[api_id] = asyncio.Lock()
        return self._locks[api_id]

    def get_inflight(self, api_id: int) -> int:
        return self._inflight.get(api_id, 0)

    def release_api_resources(self, api_id: int) -> None:
        self._locks.pop(api_id, None)
        self._inflight.pop(api_id, None)

    def _decrement_inflight_unlocked(self, api_id: int) -> None:
        cur = self._inflight.get(api_id, 1)
        if cur <= 1:
            self._inflight.pop(api_id, None)
        else:
            self._inflight[api_id] = cur - 1

    async def get_quota_snapshot(self, api: Dict[str, Any]) -> Dict[str, Any]:
        api_id = api["id"]
        now = time.time()

        # Auto-unfreeze check
        if api["status"] == "frozen" and api.get("frozen_until") and api["frozen_until"] <= now:
            refreshed = await self.db.unfreeze_api(api_id)
            if refreshed:
                api = refreshed

        rolling = await self.db.get_api_rolling_usage(api_id)
        inflight = self.get_inflight(api_id)

        def _rem(limit: Optional[int], used: int) -> Optional[int]:
            if limit is None or limit <= 0:
                return None
            return max(0, limit - used)

        freeze_remaining = None
        if api["status"] == "frozen" and api.get("frozen_until"):
            freeze_remaining = max(0, int(math.ceil(api["frozen_until"] - now)))

        return {
            "status": api["status"],
            "freeze_remaining_seconds": freeze_remaining,
            "inflight": inflight,
            "total_used": api["total_requests"],
            "total_limit": api.get("total_limit"),
            "total_remaining": _rem(api.get("total_limit"), api["total_requests"]),
            "hourly_used": rolling["hour_used"],
            "hourly_limit": api.get("hourly_limit"),
            "hourly_remaining": _rem(api.get("hourly_limit"), rolling["hour_used"]),
            "daily_used": rolling["day_used"],
            "daily_limit": api.get("daily_limit"),
            "daily_remaining": _rem(api.get("daily_limit"), rolling["day_used"]),
            "minute_used": rolling["minute_used"],
            "minute_limit": api.get("minute_limit"),
            "minute_remaining": _rem(api.get("minute_limit"), rolling["minute_used"]),
            "failed_requests": api["failed_requests"],
            "blocked_requests": api["blocked_requests"],
        }

    @asynccontextmanager
    async def reserve(
        self,
        api_id: int,
        prompt_text: str,
        provider_for_log: str,
    ) -> AsyncIterator[Dict[str, Any]]:
        """
        Validate status and limits atomically and reserve 1 in-flight slot.
        Raises QuotaBlockedError if blocked (and logs the blocked attempt).
        """
        lock = self._get_lock(api_id)
        reserved = False
        api: Optional[Dict[str, Any]] = None

        async with lock:
            api = await self.db.get_api_by_id(api_id)
            if api is None:
                raise QuotaBlockedError(404, "not_found", "API مورد نظر یافت نشد.")

            now = time.time()

            # Auto-unfreeze expired temporary freeze
            if api["status"] == "frozen" and api.get("frozen_until") and api["frozen_until"] <= now:
                api = await self.db.unfreeze_api(api_id)
                assert api is not None

            # Check expiration
            if api.get("expires_at") and api["expires_at"] <= now:
                await self.db.log_request(
                    api_id=api_id,
                    provider=provider_for_log,
                    status_code=403,
                    outcome="blocked",
                    prompt_preview=prompt_text,
                    error_message="API expired",
                )
                raise QuotaBlockedError(403, "expired", "مهلت استفاده از این API به پایان رسیده است.")

            # Check disabled
            if api["status"] == "disabled":
                await self.db.log_request(
                    api_id=api_id,
                    provider=provider_for_log,
                    status_code=403,
                    outcome="blocked",
                    prompt_preview=prompt_text,
                    error_message="API disabled",
                )
                raise QuotaBlockedError(403, "disabled", "این API در حال حاضر قطع (غیرفعال) است.")

            # Check frozen
            if api["status"] == "frozen":
                retry_after = None
                msg = "این API به‌صورت موقت فریز شده است."
                if api.get("frozen_until"):
                    retry_after = max(1, int(math.ceil(api["frozen_until"] - now)))
                    msg = f"این API به‌صورت موقت فریز شده است ({retry_after} ثانیه باقی‌مانده)."
                if api.get("freeze_reason"):
                    msg += f" دلیل: {api['freeze_reason']}"
                await self.db.log_request(
                    api_id=api_id,
                    provider=provider_for_log,
                    status_code=423,
                    outcome="blocked",
                    prompt_preview=prompt_text,
                    error_message="API frozen",
                )
                raise QuotaBlockedError(423, "frozen", msg, retry_after=retry_after)

            # Check max prompt length
            max_len = api.get("max_prompt_length")
            if max_len and len(prompt_text) > max_len:
                await self.db.log_request(
                    api_id=api_id,
                    provider=provider_for_log,
                    status_code=400,
                    outcome="blocked",
                    prompt_preview=prompt_text,
                    error_message=f"Prompt too long ({len(prompt_text)} > {max_len})",
                )
                raise QuotaBlockedError(
                    400,
                    "prompt_too_long",
                    f"طول پرامپت ({len(prompt_text)} کاراکتر) بیشتر از حد مجاز ({max_len}) است.",
                )

            inflight = self._inflight.get(api_id, 0)

            # 1. Total limit
            total_limit = api.get("total_limit")
            if total_limit is not None and total_limit > 0:
                if (api["total_requests"] + inflight) >= total_limit:
                    await self.db.log_request(
                        api_id=api_id,
                        provider=provider_for_log,
                        status_code=429,
                        outcome="blocked",
                        prompt_preview=prompt_text,
                        error_message=f"Total limit reached ({api['total_requests']}/{total_limit})",
                    )
                    raise QuotaBlockedError(
                        429,
                        "total_limit_exceeded",
                        f"سقف کل درخواست‌های این API تکمیل شده است ({api['total_requests']}/{total_limit}).",
                    )

            # 2. Rolling windows (minute, hour, day)
            rolling = await self.db.get_api_rolling_usage(api_id)

            minute_limit = api.get("minute_limit")
            if minute_limit is not None and minute_limit > 0:
                if (rolling["minute_used"] + inflight) >= minute_limit:
                    oldest = rolling.get("minute_oldest")
                    retry_after = max(1, int(math.ceil((oldest + 60) - now))) if oldest else 60
                    await self.db.log_request(
                        api_id=api_id,
                        provider=provider_for_log,
                        status_code=429,
                        outcome="blocked",
                        prompt_preview=prompt_text,
                        error_message=f"Minute limit reached ({rolling['minute_used']}/{minute_limit})",
                    )
                    raise QuotaBlockedError(
                        429,
                        "minute_limit_exceeded",
                        f"محدودیت دقیقه‌ای ({minute_limit} درخواست در دقیقه) پر شده است. {retry_after} ثانیه صبر کنید.",
                        retry_after=retry_after,
                    )

            hourly_limit = api.get("hourly_limit")
            if hourly_limit is not None and hourly_limit > 0:
                if (rolling["hour_used"] + inflight) >= hourly_limit:
                    oldest = rolling.get("hour_oldest")
                    retry_after = max(1, int(math.ceil((oldest + 3600) - now))) if oldest else 3600
                    await self.db.log_request(
                        api_id=api_id,
                        provider=provider_for_log,
                        status_code=429,
                        outcome="blocked",
                        prompt_preview=prompt_text,
                        error_message=f"Hourly limit reached ({rolling['hour_used']}/{hourly_limit})",
                    )
                    raise QuotaBlockedError(
                        429,
                        "hourly_limit_exceeded",
                        f"محدودیت ساعتی ({hourly_limit} درخواست در ساعت) پر شده است. {retry_after} ثانیه صبر کنید.",
                        retry_after=retry_after,
                    )

            daily_limit = api.get("daily_limit")
            if daily_limit is not None and daily_limit > 0:
                if (rolling["day_used"] + inflight) >= daily_limit:
                    oldest = rolling.get("day_oldest")
                    retry_after = max(1, int(math.ceil((oldest + 86400) - now))) if oldest else 86400
                    await self.db.log_request(
                        api_id=api_id,
                        provider=provider_for_log,
                        status_code=429,
                        outcome="blocked",
                        prompt_preview=prompt_text,
                        error_message=f"Daily limit reached ({rolling['day_used']}/{daily_limit})",
                    )
                    raise QuotaBlockedError(
                        429,
                        "daily_limit_exceeded",
                        f"محدودیت روزانه ({daily_limit} درخواست در ۲۴ ساعت) پر شده است.",
                        retry_after=retry_after,
                    )

            # Reserve slot
            self._inflight[api_id] = inflight + 1
            reserved = True

        reservation = QuotaReservation(self, api)
        try:
            yield reservation
        finally:
            if reserved:
                await reservation.release()
