import asyncio
import copy
import json
import logging
import os
import random
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from app.config import settings

logger = logging.getLogger(__name__)


# Critical authentication markers per provider.
# A refreshed browser storage_state MUST NEVER silently drop these if the previous state had them.
PROVIDER_CRITICAL_COOKIES: Dict[str, Tuple[str, ...]] = {
    "claude": ("sessionKey",),
    "deepseek": ("ds_session_id",),
    "gemini": ("__Secure-1PSID", "__Secure-3PSID", "SID"),
}

PROVIDER_CRITICAL_LOCALSTORAGE: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "deepseek": (("https://chat.deepseek.com", "userToken"),),
}

# Substrings indicating a transient transport/proxy/UI timeout rather than a dead session
TRANSIENT_ERROR_MARKERS = (
    "timeout",
    "timed out",
    "err_proxy",
    "err_connection",
    "err_tunnel",
    "err_network",
    "err_name_not_resolved",
    "err_timed_out",
    "err_internet_disconnected",
    "err_socks",
    "target closed",
    "browser has been closed",
    "context closed",
    "net::",
    "connection reset",
    "connection refused",
    "صف پردازش",
    "در زمان مجاز",
    "بارگذاری نشد",
    "چالش امنیتی",
)


def is_transient_error(exc: Exception) -> bool:
    """Return True if an exception looks like a temporary network/proxy/timeout glitch."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
        return True
    msg = str(exc or "").lower()
    return any(marker in msg for marker in TRANSIENT_ERROR_MARKERS)


def has_critical_auth(provider: str, state: Optional[Dict[str, Any]]) -> bool:
    """Check whether a Playwright storage_state contains the provider's essential auth token(s)."""
    if not isinstance(state, dict):
        return False

    cookies = state.get("cookies") or []
    origins = state.get("origins") or []

    # Check localStorage critical tokens first (e.g. DeepSeek userToken)
    ls_reqs = PROVIDER_CRITICAL_LOCALSTORAGE.get(provider, ())
    if ls_reqs:
        for req_origin, req_key in ls_reqs:
            for orig in origins:
                if not isinstance(orig, dict):
                    continue
                if req_origin.rstrip("/") in str(orig.get("origin", "")).rstrip("/"):
                    for item in orig.get("localStorage") or []:
                        if (
                            isinstance(item, dict)
                            and item.get("name") == req_key
                            and str(item.get("value", "")).strip()
                        ):
                            return True

    # Check cookie critical tokens
    crit_names = PROVIDER_CRITICAL_COOKIES.get(provider, ())
    if crit_names:
        for c in cookies:
            if isinstance(c, dict) and c.get("name") in crit_names and str(c.get("value", "")).strip():
                return True
        return False

    return bool(cookies or origins)


def merge_and_validate_state(
    provider: str,
    old_state: Optional[Dict[str, Any]],
    new_state: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """
    Safely merge a freshly captured Playwright storage_state with the previous state.

    Returns `(merged_state, preserved_critical)`:
      - Refreshes rotated cookies/localStorage tokens (e.g. __Secure-1PSIDTS, ds_session_id,
        sessionKey, aws-waf-token, cf_clearance) with newest values from `new_state`.
      - If `new_state` is empty/malformed, returns `(None, False)` so callers NEVER clobber disk.
      - If `old_state` had critical auth tokens and `new_state` unexpectedly dropped them
        (e.g. partial load or transient glitch), preserves those critical entries from `old_state`.
    """
    if not isinstance(new_state, dict):
        return None, False

    new_cookies = [c for c in (new_state.get("cookies") or []) if isinstance(c, dict) and c.get("name")]
    new_origins = [o for o in (new_state.get("origins") or []) if isinstance(o, dict) and o.get("origin")]

    if not new_cookies and not new_origins:
        return None, False

    old_cookies = (
        [c for c in (old_state.get("cookies") or []) if isinstance(c, dict) and c.get("name")]
        if isinstance(old_state, dict)
        else []
    )
    old_origins = (
        [o for o in (old_state.get("origins") or []) if isinstance(o, dict) and o.get("origin")]
        if isinstance(old_state, dict)
        else []
    )

    # Merge cookies keyed by (name, domain, path): new values override old values
    cookie_map: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for c in old_cookies:
        key = (str(c.get("name", "")), str(c.get("domain", "")), str(c.get("path", "/")))
        cookie_map[key] = copy.deepcopy(c)

    crit_names = set(PROVIDER_CRITICAL_COOKIES.get(provider, ()))
    preserved_critical = False

    for c in new_cookies:
        key = (str(c.get("name", "")), str(c.get("domain", "")), str(c.get("path", "/")))
        val = str(c.get("value", "")).strip()
        # Never overwrite a valid critical auth cookie with an empty value
        if c.get("name") in crit_names and not val and key in cookie_map:
            preserved_critical = True
            continue
        cookie_map[key] = copy.deepcopy(c)

    # Merge origins + localStorage keyed by origin -> item name
    origin_map: Dict[str, Dict[str, str]] = {}
    for orig in old_origins:
        okey = str(orig.get("origin", "")).rstrip("/")
        if not okey:
            continue
        ls_dict = origin_map.setdefault(okey, {})
        for item in orig.get("localStorage") or []:
            if isinstance(item, dict) and item.get("name"):
                ls_dict[str(item["name"])] = str(item.get("value", ""))

    crit_ls_keys = {k for _, k in PROVIDER_CRITICAL_LOCALSTORAGE.get(provider, ())}
    for orig in new_origins:
        okey = str(orig.get("origin", "")).rstrip("/")
        if not okey:
            continue
        ls_dict = origin_map.setdefault(okey, {})
        for item in orig.get("localStorage") or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            iname = str(item["name"])
            ival = str(item.get("value", ""))
            if iname in crit_ls_keys and not ival.strip() and ls_dict.get(iname, "").strip():
                preserved_critical = True
                continue
            ls_dict[iname] = ival

    merged_origins = [
        {
            "origin": okey,
            "localStorage": [{"name": k, "value": v} for k, v in ls_dict.items()],
        }
        for okey, ls_dict in origin_map.items()
        if ls_dict
    ]

    merged: Dict[str, Any] = {
        "cookies": list(cookie_map.values()),
        "origins": merged_origins,
    }

    # Final sanity gate: if old_state had critical auth, merged MUST also have it
    if has_critical_auth(provider, old_state) and not has_critical_auth(provider, merged):
        return None, True

    return merged, preserved_critical


class CookieShield:
    """
    Cookie Integrity, Anti-Expiration & Session Resilience Layer.

    Protects cookies across COOKIES1 (Claude), COOKIES2 (DeepSeek), and COOKIES3 (Gemini) via:
      1. Atomic validated storage_state saves + smart auth token merge (prevents partial/corrupt writes).
      2. Automatic Last-Known-Good backups (data/cookie_backups/) with transparent auto-restore.
      3. Strike-based quarantine for transient errors & 1st-strike auth glitches (no instant false death).
      4. Per-cookie pacing (minimum rest interval + soft hourly request budget) to prevent account burnout.
      5. Zero-quota background session keep-alive to refresh rotating tokens before they expire naturally.
    """

    def __init__(self, backup_root: Optional[Path] = None) -> None:
        self.backup_root = Path(backup_root or (settings.DATA_DIR / "cookie_backups"))
        self.backup_root.mkdir(parents=True, exist_ok=True)

        # In-memory strike & pacing trackers keyed by (provider, filename)
        self._expired_strikes: Dict[Tuple[str, str], int] = {}
        self._transient_strikes: Dict[Tuple[str, str], int] = {}
        self._last_finished_at: Dict[Tuple[str, str], float] = {}
        self._hourly_uses: Dict[Tuple[str, str], Deque[float]] = {}

        # Background keepalive task & telemetry
        self._keepalive_task: Optional[asyncio.Task[Any]] = None
        self._stopped = False
        self._saved_count = 0
        self._blocked_corrupt_saves = 0
        self._restored_count = 0
        self._quarantined_events = 0
        self._keepalive_refreshes = 0
        self._last_keepalive_at: Optional[float] = None

    def backup_path_for(self, provider: str, filename: str) -> Path:
        return self.backup_root / provider / f"{filename}.bak.json"

    def atomic_write_json(self, target: Path, payload: Dict[str, Any]) -> None:
        """Write JSON atomically using a sibling temp file + os.replace()."""
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp")
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)
        try:
            tmp_path.write_text(serialized, encoding="utf-8")
            os.replace(str(tmp_path), str(target))
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass

    def create_backup(self, provider: str, filename: str, storage_state: Dict[str, Any]) -> bool:
        """Persist a verified Last-Known-Good backup if the state has valid auth tokens."""
        if not has_critical_auth(provider, storage_state):
            return False
        try:
            bpath = self.backup_path_for(provider, filename)
            self.atomic_write_json(bpath, storage_state)
            return True
        except Exception as e:
            logger.debug("[CookieShield] Backup failed for %s/%s: %s", provider, filename, e)
            return False

    def delete_backup(self, provider: str, filename: str) -> None:
        bpath = self.backup_path_for(provider, filename)
        if bpath.exists():
            try:
                bpath.unlink()
            except Exception:
                pass

    def try_restore_backup(self, provider: str, filename: str, target_path: Path) -> Optional[Dict[str, Any]]:
        """Attempt to restore a corrupted or auth-stripped cookie file from its verified backup."""
        bpath = self.backup_path_for(provider, filename)
        if not bpath.exists():
            return None
        try:
            raw = bpath.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict) or not has_critical_auth(provider, data):
                return None
            self.atomic_write_json(target_path, data)
            self._restored_count += 1
            logger.warning(
                "[CookieShield] Auto-restored corrupted cookie %s/%s from verified backup!",
                provider,
                filename,
            )
            return data
        except Exception as e:
            logger.warning("[CookieShield] Failed to restore backup for %s/%s: %s", provider, filename, e)
            return None

    async def safe_persist_context_state(
        self,
        provider: str,
        cookie_path: Path,
        context: Any,
        original_state: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Safely extract, merge, validate, backup, and atomically persist refreshed Playwright storage_state.
        Returns True if the cookie file was updated safely, False if skipped/rejected to protect integrity.
        """
        if not cookie_path.exists():
            return False
        try:
            new_state = await context.storage_state()
        except Exception as e:
            logger.debug("[CookieShield] Could not read storage_state for %s/%s: %s", provider, cookie_path.name, e)
            return False

        old_state = original_state
        if old_state is None:
            try:
                old_state = json.loads(cookie_path.read_text(encoding="utf-8"))
            except Exception:
                old_state = None

        merged, preserved = merge_and_validate_state(provider, old_state, new_state)
        if merged is None:
            self._blocked_corrupt_saves += 1
            logger.warning(
                "[CookieShield] Blocked unsafe/empty storage_state overwrite for %s/%s (original file preserved).",
                provider,
                cookie_path.name,
            )
            return False

        try:
            self.atomic_write_json(cookie_path, merged)
            self.create_backup(provider, cookie_path.name, merged)
            self._saved_count += 1
            if preserved:
                logger.info(
                    "[CookieShield] Safely refreshed %s/%s while preserving critical auth tokens.",
                    provider,
                    cookie_path.name,
                )
            return True
        except Exception as e:
            logger.warning("[CookieShield] Atomic save failed for %s/%s: %s", provider, cookie_path.name, e)
            return False

    # ------------------------------------------------------------------
    # Strike-Based Quarantine & Cooldown Decisions
    # ------------------------------------------------------------------
    def record_success(self, provider: str, filename: str) -> Tuple[bool, int]:
        """
        Clear consecutive failure strikes and record pacing timestamp.
        Returns `(hit_soft_hourly_cap, soft_cooldown_seconds)`.
        """
        key = (provider, filename)
        now = time.time()
        self._expired_strikes.pop(key, None)
        self._transient_strikes.pop(key, None)
        self._last_finished_at[key] = now

        cap = settings.COOKIE_MAX_REQUESTS_PER_HOUR
        if cap > 0:
            dq = self._hourly_uses.setdefault(key, deque())
            cutoff = now - 3600.0
            while dq and dq[0] < cutoff:
                dq.popleft()
            dq.append(now)
            if len(dq) >= cap:
                self._quarantined_events += 1
                return True, settings.COOKIE_SOFT_COOLDOWN_SECONDS
        return False, 0

    def evaluate_expired_error(self, provider: str, filename: str) -> Tuple[bool, int, int]:
        """
        Decide whether a CookieExpiredError should permanently expire the cookie or quarantine it first.
        Returns `(should_mark_expired_permanently, strike_count, quarantine_seconds)`.
        """
        key = (provider, filename)
        strikes = self._expired_strikes.get(key, 0) + 1
        self._expired_strikes[key] = strikes
        self._last_finished_at[key] = time.time()
        threshold = max(1, settings.COOKIE_EXPIRED_STRIKES_THRESHOLD)
        if strikes >= threshold:
            self._expired_strikes.pop(key, None)
            return True, strikes, 0
        self._quarantined_events += 1
        return False, strikes, settings.COOKIE_EXPIRED_GRACE_SECONDS

    def evaluate_transient_error(self, provider: str, filename: str) -> Tuple[int, int]:
        """
        Compute exponential backoff quarantine seconds for transient errors (network/proxy/timeout).
        Returns `(strike_count, quarantine_seconds)`.
        """
        key = (provider, filename)
        strikes = self._transient_strikes.get(key, 0) + 1
        self._transient_strikes[key] = strikes
        self._last_finished_at[key] = time.time()
        base = max(15, settings.COOKIE_TRANSIENT_COOLDOWN_SECONDS)
        cooldown = min(600, base * (2 ** min(strikes - 1, 3)))
        self._quarantined_events += 1
        return strikes, cooldown

    def clear_cookie_state(self, provider: str, filename: str) -> None:
        key = (provider, filename)
        self._expired_strikes.pop(key, None)
        self._transient_strikes.pop(key, None)
        self._last_finished_at.pop(key, None)
        self._hourly_uses.pop(key, None)
        self.delete_backup(provider, filename)

    # ------------------------------------------------------------------
    # Per-Cookie Pacing (Anti-Burnout Rest Gap)
    # ------------------------------------------------------------------
    async def wait_for_cookie_pace(self, provider: str, filename: str) -> None:
        """
        Enforce a brief minimum rest interval between consecutive requests on the SAME cookie,
        with small jitter, preventing rapid-fire hammering of a single web session.
        Does NOT block requests running on different cookies.
        """
        min_gap = settings.COOKIE_MIN_INTERVAL_SECONDS
        if min_gap <= 0:
            return
        last_ts = self._last_finished_at.get((provider, filename))
        if not last_ts:
            return
        elapsed = time.time() - last_ts
        if elapsed < min_gap:
            jitter = random.uniform(0.15, 0.85)
            wait_sec = max(0.0, (min_gap - elapsed) + jitter)
            if wait_sec > 0.05:
                logger.debug(
                    "[CookieShield] Pacing %s/%s: resting %.2fs to protect session stability.",
                    provider,
                    filename,
                    wait_sec,
                )
                await asyncio.sleep(wait_sec)

    # ------------------------------------------------------------------
    # Zero-Quota Background Session Keep-Alive
    # ------------------------------------------------------------------
    async def start_keepalive(self, runtime: Any) -> None:
        if not settings.COOKIE_KEEPALIVE_ENABLED:
            return
        self._stopped = False
        if self._keepalive_task is None or self._keepalive_task.done():
            self._keepalive_task = asyncio.create_task(
                self._keepalive_loop(runtime),
                name="cookie-shield-keepalive",
            )
            logger.info(
                "[CookieShield] Background session keep-alive started (interval=%ds, stale=%ds).",
                settings.COOKIE_KEEPALIVE_INTERVAL_SECONDS,
                settings.COOKIE_KEEPALIVE_STALE_SECONDS,
            )

    async def stop_keepalive(self) -> None:
        self._stopped = True
        if self._keepalive_task and not self._keepalive_task.done():
            self._keepalive_task.cancel()
            try:
                await self._keepalive_task
            except asyncio.CancelledError:
                pass
            self._keepalive_task = None

    async def _keepalive_loop(self, runtime: Any) -> None:
        # Initial delay so startup is completely lightweight
        await asyncio.sleep(min(300, max(30, settings.COOKIE_KEEPALIVE_INTERVAL_SECONDS // 4)))
        while not self._stopped:
            try:
                await self.run_keepalive_cycle(runtime)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("[CookieShield] Keep-alive cycle error: %s", e)

            # Sleep with small random jitter (+/- 10%) so refreshes aren't robotic
            base = max(600, settings.COOKIE_KEEPALIVE_INTERVAL_SECONDS)
            jitter = random.uniform(-0.1, 0.1) * base
            try:
                await asyncio.sleep(max(300.0, base + jitter))
            except asyncio.CancelledError:
                break

    async def run_keepalive_cycle(self, runtime: Any) -> int:
        """
        Quietly refresh healthy cookies that have been idle longer than COOKIE_KEEPALIVE_STALE_SECONDS
        without sending any prompt (zero chat quota used).
        """
        pool_stats = runtime.providers.browser_pool.stats()
        if pool_stats.get("active_contexts", 0) > 0:
            logger.debug("[CookieShield] Skipping keep-alive cycle because browser pool is busy.")
            return 0

        now = time.time()
        stale_cutoff = now - settings.COOKIE_KEEPALIVE_STALE_SECONDS
        refreshed = 0

        for provider_name in ("claude", "deepseek", "gemini"):
            if self._stopped:
                break
            cookies = await runtime.db.list_cookies(provider_name)
            provider = runtime.providers.get(provider_name)
            for c in cookies:
                if self._stopped:
                    break
                if not c.get("is_enabled") or c.get("status") != "healthy":
                    continue
                last_activity = max(c.get("last_used_at") or 0.0, c.get("last_checked_at") or 0.0)
                if last_activity > stale_cutoff:
                    continue
                # Yield to real user requests if traffic starts arriving
                if runtime.providers.browser_pool.stats().get("active_contexts", 0) > 0:
                    break

                ok = await provider.keepalive_cookie(c["filename"])
                if ok:
                    refreshed += 1
                    self._keepalive_refreshes += 1
                await asyncio.sleep(random.uniform(2.0, 5.0))

        self._last_keepalive_at = time.time()
        if refreshed:
            logger.info("[CookieShield] Keep-alive cycle refreshed %d idle healthy cookie(s).", refreshed)
        return refreshed

    def stats(self) -> Dict[str, Any]:
        backup_count = 0
        if self.backup_root.exists():
            try:
                backup_count = sum(1 for _ in self.backup_root.rglob("*.bak.json"))
            except Exception:
                backup_count = 0
        return {
            "enabled": True,
            "backups_stored": backup_count,
            "safe_saves": self._saved_count,
            "blocked_corrupt_saves": self._blocked_corrupt_saves,
            "auto_restored": self._restored_count,
            "quarantine_events": self._quarantined_events,
            "keepalive_enabled": settings.COOKIE_KEEPALIVE_ENABLED,
            "keepalive_refreshes": self._keepalive_refreshes,
            "last_keepalive_at": self._last_keepalive_at,
        }
