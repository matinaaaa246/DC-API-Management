#!/usr/bin/env python3
"""anti_detect.py — Cloudflare-hardened single-file kit v3.0"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import urlparse

try:
    from curl_cffi import requests as cffi
    from curl_cffi.requests.errors import RequestsError as _CffiError
except ImportError as _e:
    raise ImportError("curl_cffi لازمه: pip install curl_cffi>=0.11.0") from _e

log = logging.getLogger("anti_detect")

_DEFAULT_TIMEOUT = 120.0
_SKIP_HEADERS = frozenset({"Host", "Content-Length", "Connection", "Transfer-Encoding"})


def _safe_headers(headers: dict, drop_accept_encoding: bool = False) -> dict:
    out = {k: v for k, v in headers.items() if k not in _SKIP_HEADERS}
    if drop_accept_encoding:
        out.pop("Accept-Encoding", None)
    return out


class AntiDetectError(Exception): ...
class BlockedError(AntiDetectError): ...
class RateLimitError(AntiDetectError): ...
class AuthError(AntiDetectError): ...
class ProxyDeadError(AntiDetectError): ...
class CFChallengeError(AntiDetectError): ...


class CFStatus(str, Enum):
    OK = "ok"
    CHALLENGE = "challenge"
    MANAGED = "managed"
    TURNSTILE = "turnstile"
    BLOCK = "block"
    RATELIMIT = "ratelimit"
    AUTH = "auth"


_CF_TURNSTILE = (b"cf-turnstile", b"challenge-stage", b"cf-chl-widget", b"challenges.cloudflare.com")
_CF_MANAGED = (b"cf-please-wait", b"Verify you are human", b"challenge-form", b"challenge-running")
_CF_CHALLENGE = (
    b"Just a moment...",
    b"cf_challenge_response",
    b"cf_chl_opt",
    b"__cf_chl_",
    b"window._cf_chl_opt",
    b"cf-browser-verification",
)


def classify_cf_response(status_code: int, headers: dict, body: bytes) -> CFStatus:
    if status_code == 429:
        return CFStatus.RATELIMIT
    if status_code == 401:
        return CFStatus.AUTH

    mitigated = str(headers.get("cf-mitigated", "") or headers.get("CF-Mitigated", "")).lower()
    if mitigated == "challenge":
        return CFStatus.MANAGED

    head = body[:16384] if body else b""
    if any(m in head for m in _CF_TURNSTILE):
        return CFStatus.TURNSTILE
    if any(m in head for m in _CF_MANAGED):
        return CFStatus.MANAGED
    if any(m in head for m in _CF_CHALLENGE):
        return CFStatus.CHALLENGE

    if status_code in (403, 503):
        return CFStatus.BLOCK

    return CFStatus.OK


CF_COOKIES = ("cf_clearance", "__cf_bm", "_cfuvid", "cf_chl_rc_ni", "cf_chl_2", "cf_chl_prog")
PERSIST_COOKIES = ("cf_clearance", "_cfuvid")
SHORT_COOKIES = ("__cf_bm", "cf_chl_rc_ni")


@dataclass(frozen=True)
class UAProfile:
    ua: str
    sec_ch_ua: str
    platform: str
    chrome_version: str
    impersonate: str
    platform_version: str = '"15.0.0"'
    arch: str = '"x86"'
    bitness: str = '"64"'
    is_mobile: bool = False
    is_wow64: bool = False


_PROFILES: list[UAProfile] = [
    UAProfile(
        ua=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"),
        sec_ch_ua='"Chromium";v="131", "Not_A Brand";v="24"',
        platform='"Windows"', chrome_version="131", impersonate="chrome131",
        platform_version='"15.0.0"',
    ),
    UAProfile(
        ua=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/130.0.0.0 Safari/537.36"),
        sec_ch_ua='"Chromium";v="130", "Not_A Brand";v="24"',
        platform='"macOS"', chrome_version="130", impersonate="chrome124",
        platform_version='"14.5.0"',
    ),
    UAProfile(
        ua=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"),
        sec_ch_ua='"Chromium";v="124", "Not_A Brand";v="99"',
        platform='"Windows"', chrome_version="124", impersonate="chrome124",
        platform_version='"15.0.0"',
    ),
]


def pick_profile(seed: Optional[int] = None) -> UAProfile:
    if seed is None:
        return random.choice(_PROFILES)
    return _PROFILES[seed % len(_PROFILES)]


def all_profiles() -> Iterator[UAProfile]:
    yield from _PROFILES


_BASE_ORDER = [
    "Host", "User-Agent", "Accept", "Accept-Language", "Accept-Encoding",
    "Referer", "Origin",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
    "sec-ch-ua-platform-version",
    "sec-ch-ua-arch", "sec-ch-ua-bitness", "sec-ch-ua-model",
    "sec-ch-ua-full-version", "sec-ch-ua-full-version-list",
    "Sec-Fetch-Dest", "Sec-Fetch-Mode", "Sec-Fetch-Site", "Sec-Fetch-User",
    "Upgrade-Insecure-Requests",
    "Priority",
]


def browser_headers(
    profile: UAProfile,
    origin: str,
    referer: Optional[str] = None,
    json_body: bool = False,
    extra: Optional[dict] = None,
    auth_bearer: Optional[str] = None,
    navigation: bool = False,
) -> dict:
    ver = profile.chrome_version
    full = f'"{ver}.0.0.0"'
    full_list = f'"Chromium";v="{ver}.0.0.0", "Not_A Brand";v="24.0.0.0"'

    if json_body:
        accept = "*/*"
    elif navigation:
        accept = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                  "image/avif,image/webp,image/apng,*/*;q=0.8,"
                  "application/signed-exchange;v=b3;q=0.7")
    else:
        accept = "*/*"

    h = {
        "User-Agent": profile.ua,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br, zstd",
        "Referer": referer or f"{origin}/",
        "Origin": origin,
        "sec-ch-ua": profile.sec_ch_ua,
        "sec-ch-ua-mobile": "?1" if profile.is_mobile else "?0",
        "sec-ch-ua-platform": profile.platform,
        "sec-ch-ua-platform-version": profile.platform_version,
        "sec-ch-ua-arch": profile.arch,
        "sec-ch-ua-bitness": profile.bitness,
        "sec-ch-ua-model": '""',
        "sec-ch-ua-full-version": full,
        "sec-ch-ua-full-version-list": full_list,
        "Sec-Fetch-Dest": "document" if navigation else "empty",
        "Sec-Fetch-Mode": "navigate" if navigation else "cors",
        "Sec-Fetch-Site": "same-origin",
        "Upgrade-Insecure-Requests": "1",
        "Priority": "u=0, i" if navigation else "u=1, i",
    }
    if navigation:
        h["Sec-Fetch-User"] = "?1"
    if json_body:
        h["Content-Type"] = "application/json"
    if auth_bearer:
        h["Authorization"] = f"Bearer {auth_bearer}"
    if extra:
        h.update(extra)
    return h


def ordered(headers: dict) -> dict:
    out = {}
    for k in _BASE_ORDER:
        if k in headers:
            out[k] = headers[k]
    for k, v in headers.items():
        if k not in out:
            out[k] = v
    return out


_DEFAULT_DIR = Path(os.environ.get("ANTI_DETECT_DIR", ".anti_detect"))


class IdentityStore:
    def __init__(self, path: Optional[Path] = None, namespace: str = "default"):
        self.dir = (path or _DEFAULT_DIR) / namespace
        self.dir.mkdir(parents=True, exist_ok=True)
        self._file = self.dir / "identities.json"
        self._data: dict[str, dict] = self._load()

    def _load(self) -> dict:
        if self._file.exists():
            try:
                return json.loads(self._file.read_text())
            except Exception:
                return {}
        return {}

    def _save(self):
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2))
        tmp.replace(self._file)

    def device_id(self, key: str) -> str:
        rec = self._data.setdefault(key, {})
        if "device_id" not in rec:
            seed = f"{key}:{uuid.uuid4()}"
            rec["device_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, seed))
            self._save()
        return rec["device_id"]

    def stable_uuid(self, key: str, seed_extra: str = "") -> str:
        rec = self._data.setdefault(key, {})
        fld = f"uuid_{hashlib.md5(seed_extra.encode()).hexdigest()[:8]}"
        if fld not in rec:
            rec[fld] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{key}:{seed_extra}"))
            self._save()
        return rec[fld]

    def fingerprint_ctx(self, key: str) -> dict:
        rec = self._data.setdefault(key, {})
        if "ctx" not in rec:
            rng = random.Random(hashlib.sha256(key.encode()).hexdigest())
            rec["ctx"] = {
                "locale": "en-US",
                "timezone_id": rng.choice([
                    "America/New_York", "America/Chicago",
                    "America/Los_Angeles", "Europe/London",
                ]),
                "screen": rng.choice([
                    {"width": 1920, "height": 1080},
                    {"width": 2560, "height": 1440},
                    {"width": 1440, "height": 900},
                ]),
                "pixel_ratio": rng.choice([1, 1, 1, 2]),
            }
            self._save()
        return rec["ctx"]


def jitter(lo: float = 2.5, hi: float = 9.0) -> float:
    r = random.random()
    return lo + (hi - lo) * (r ** 2.2)


async def human_delay(lo: float = 2.5, hi: float = 9.0) -> None:
    await asyncio.sleep(jitter(lo, hi))


class TokenBucket:
    def __init__(self, rate: float, burst: int):
        self.rate = rate
        self.burst = burst
        self.tokens = float(burst)
        self.last = time.monotonic()

    async def take(self, n: float = 1.0) -> None:
        while True:
            now = time.monotonic()
            self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
            self.last = now
            if self.tokens >= n:
                self.tokens -= n
                return
            await asyncio.sleep(max(0.05, (n - self.tokens) / self.rate))


class HumanPacer:
    def __init__(self, per_minute: int = 20, jitter_lo: float = 2.0, jitter_hi: float = 7.0):
        self.bucket = TokenBucket(rate=per_minute / 60.0, burst=max(1, per_minute // 4))
        self.jitter_lo = jitter_lo
        self.jitter_hi = jitter_hi
        self._last = 0.0

    async def wait(self) -> None:
        await self.bucket.take()
        elapsed = time.monotonic() - self._last
        target = jitter(self.jitter_lo, self.jitter_hi)
        if elapsed < target:
            await asyncio.sleep(target - elapsed)
        self._last = time.monotonic()


@dataclass
class Proxy:
    url: str
    failures: int = 0
    last_check: float = 0.0
    ok: bool = True
    latency_ms: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def scheme(self) -> str:
        return urlparse(self.url).scheme

    def playwright_cfg(self) -> dict:
        u = urlparse(self.url)
        scheme = "socks5" if u.scheme.startswith("socks") else u.scheme
        cfg = {"server": f"{scheme}://{u.hostname}:{u.port}"}
        if u.username: cfg["username"] = u.username
        if u.password: cfg["password"] = u.password
        return cfg


class ProxyPool:
    def __init__(self, urls: list[str],
                 health_url: str = "https://api.ipify.org?format=json"):
        self.health_url = health_url
        self.proxies = [Proxy(url=u) for u in urls if u]
        self._rr = 0

    def __bool__(self) -> bool:
        return bool(self.proxies)

    def next(self) -> Optional[Proxy]:
        if not self.proxies: return None
        live = [p for p in self.proxies if p.ok]
        if not live: raise ProxyDeadError("no healthy proxies")
        p = live[self._rr % len(live)]
        self._rr += 1
        return p

    def sticky(self, key: str) -> Optional[Proxy]:
        if not self.proxies: return None
        live = [p for p in self.proxies if p.ok]
        if not live: raise ProxyDeadError("no healthy proxies")
        return live[hash(key) % len(live)]

    async def check(self, proxy: Proxy, timeout: float = 15.0) -> bool:
        async with proxy._lock:
            t0 = time.monotonic()
            try:
                s = cffi.AsyncSession(
                    impersonate="chrome131", proxy=proxy.url, timeout=timeout,
                )
                try:
                    r = await s.get(self.health_url)
                finally:
                    await s.close()
                proxy.latency_ms = (time.monotonic() - t0) * 1000
                proxy.ok = r.status_code == 200
                proxy.last_check = time.time()
                proxy.failures = 0 if proxy.ok else proxy.failures + 1
                return proxy.ok
            except Exception:
                proxy.ok = False
                proxy.failures += 1
                proxy.last_check = time.time()
                return False

    async def check_all(self, concurrency: int = 8) -> dict[str, bool]:
        sem = asyncio.Semaphore(concurrency)
        out: dict[str, bool] = {}
        async def _one(p: Proxy):
            async with sem:
                out[p.url] = await self.check(p)
        await asyncio.gather(*[_one(p) for p in self.proxies])
        return out


def parse_cookie_header(s: str) -> dict[str, str]:
    out = {}
    for pair in s.split(";"):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def cookie_domain(name: str, base: str) -> str:
    if name.startswith("__Host-"):
        return base
    return f".{base}"


class CookieStore:
    def __init__(self, dir: Optional[Path] = None):
        self.dir = dir or (_DEFAULT_DIR / "cookies")
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in key)
        return self.dir / f"{safe}.json"

    def save(self, key: str, cookies: dict[str, str]):
        p = self._path(key)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cookies, indent=2))
        tmp.replace(p)

    def load(self, key: str) -> dict[str, str]:
        p = self._path(key)
        if not p.exists(): return {}
        try:
            return json.loads(p.read_text())
        except Exception:
            return {}

    def merge(self, key: str, updates: dict[str, str]) -> dict[str, str]:
        cur = self.load(key)
        cur.update(updates)
        self.save(key, cur)
        return cur

    def cf_clearance_age(self, key: str) -> float:
        p = self._path(key)
        if not p.exists(): return float("inf")
        try:
            return time.time() - p.stat().st_mtime
        except Exception:
            return float("inf")


class HttpClient:
    def __init__(
        self,
        base_origin: str,
        profile: Optional[UAProfile] = None,
        proxy: Optional[str] = None,
        cookie_key: Optional[str] = None,
        timeout: float = _DEFAULT_TIMEOUT,
        identity: Optional[IdentityStore] = None,
        cf_max_attempts: int = 3,
    ):
        self.origin = base_origin.rstrip("/")
        self.profile = profile or pick_profile()
        self.proxy = proxy
        self.timeout = timeout
        self.cookie_store = CookieStore() if cookie_key else None
        self.cookie_key = cookie_key
        self.session: Optional[cffi.AsyncSession] = None
        self.identity = identity or IdentityStore()
        self._cf_solve_lock: Optional[asyncio.Lock] = None
        self._last_cf_solve: float = 0.0
        self._cf_max_attempts = cf_max_attempts

    def _build(self) -> cffi.AsyncSession:
        kwargs: dict = {"impersonate": self.profile.impersonate, "timeout": self.timeout}
        if self.proxy:
            kwargs["proxy"] = self.proxy
        s = cffi.AsyncSession(**kwargs)
        if self.cookie_store and self.cookie_key:
            base_host = self.origin.split("://", 1)[1]
            for k, v in self.cookie_store.load(self.cookie_key).items():
                try:
                    s.cookies.set(k, v, domain=cookie_domain(k, base_host))
                except Exception:
                    pass
        return s

    def __aenter__(self):
        if self.session is None:
            self.session = self._build()
        return self

    async def __aexit__(self, *_):
        await self.aclose()

    async def aclose(self):
        if self.session is not None:
            if self.cookie_store and self.cookie_key:
                jar: dict[str, str] = {}
                try:
                    for c in self.session.cookies.jar:
                        n = getattr(c, "name", None)
                        v = getattr(c, "value", None)
                        if n is not None and v is not None:
                            jar[n] = v
                except Exception:
                    pass
                if jar:
                    self.cookie_store.merge(self.cookie_key, jar)
            try:
                await self.session.close()
            except Exception:
                pass
            self.session = None

    async def request(self, method: str, path: str, **kwargs):
        assert self.session is not None, "use `async with HttpClient(...) as c:`"
        url = path if path.startswith("http") else self.origin + path
        try:
            r = await self.session.request(method, url, **kwargs)
        except _CffiError as e:
            raise BlockedError(f"transport: {e}") from e
        return r

    async def get(self, path, **kw):  return await self.request("GET", path, **kw)
    async def post(self, path, **kw): return await self.request("POST", path, **kw)
    async def put(self, path, **kw):  return await self.request("PUT", path, **kw)

    async def request_with_cf(self, method: str, path: str, **kwargs):
        for attempt in range(1, self._cf_max_attempts + 1):
            try:
                r = await self.request(method, path, **kwargs)
            except BlockedError as e:
                log.debug("request_with_cf: transport error (%s) attempt %d", e, attempt)
                if attempt >= self._cf_max_attempts:
                    raise
                await self._solve_cf_once()
                continue

            body = getattr(r, "content", b"") or b""
            status = classify_cf_response(r.status_code, dict(r.headers), body)

            if status == CFStatus.OK:
                return r

            if status == CFStatus.AUTH:
                raise AuthError(f"401 {r.url}")

            if status == CFStatus.RATELIMIT:
                backoff = 30 * attempt
                log.info("request_with_cf: 429, sleeping %ds", backoff)
                await asyncio.sleep(backoff)
                continue

            if status in (CFStatus.CHALLENGE, CFStatus.MANAGED, CFStatus.TURNSTILE):
                log.info("request_with_cf: CF %s detected on %s (attempt %d)", status.value, r.url, attempt)
                if attempt >= self._cf_max_attempts:
                    raise CFChallengeError(f"CF {status.value} after {attempt} attempts")
                await self._solve_cf_once()
                continue

            if status == CFStatus.BLOCK:
                raise BlockedError(f"CF block on {r.url}: {r.status_code}")
            return r

        raise CFChallengeError("request_with_cf: max attempts exhausted")

    async def _solve_cf_once(self):
        if self._cf_solve_lock is None:
            self._cf_solve_lock = asyncio.Lock()
        async with self._cf_solve_lock:
            now = time.monotonic()
            if now - self._last_cf_solve < 5:
                await asyncio.sleep(5 - (now - self._last_cf_solve))
            self._last_cf_solve = time.monotonic()

            cookies_in = (self.cookie_store.load(self.cookie_key)
                          if self.cookie_store and self.cookie_key else {})

            jar = await solve_cf_challenge(
                url=self.origin + "/",
                cookies=cookies_in,
                profile=self.profile,
                identity=self.identity,
                account_key=self.cookie_key or f"anon:{uuid.uuid4().hex[:8]}",
                proxy_cfg={"server": self.proxy} if self.proxy else None,
            )

            if self.session is not None:
                try:
                    await self.session.close()
                except Exception:
                    pass
                self.session = None

            if self.cookie_store and self.cookie_key:
                self.cookie_store.merge(self.cookie_key, jar)

            self.session = self._build()


class BrowserManager:
    _instance: Optional["BrowserManager"] = None
    MAX_CONTEXTS = 50

    def __init__(self):
        self._pw = None
        self._browsers: dict[str, Any] = {}
        self._contexts: dict[str, Any] = {}
        self._context_last_use: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._init_error: Optional[str] = None
        self.available = False

    @classmethod
    def get(cls) -> "BrowserManager":
        if cls._instance is None:
            cls._instance = BrowserManager()
        return cls._instance

    async def start(self):
        if self._pw is not None or self._init_error:
            return
        try:
            try:
                from patchright.async_api import async_playwright  # type: ignore
                log.info("browser: patchright (stealth)")
            except ImportError:
                from playwright.async_api import async_playwright  # type: ignore
                log.warning("browser: playwright (stealth lower — install patchright)")
            self._pw = await async_playwright().start()
            self.available = True
        except Exception as e:
            self._init_error = str(e)
            self.available = False
            log.warning("browser unavailable: %s", e)

    async def _browser_for(self, proxy_cfg: Optional[dict]):
        await self.start()
        if not self.available:
            raise BlockedError(f"browser unavailable: {self._init_error}")
        key = "direct" if not proxy_cfg else proxy_cfg["server"]
        if key in self._browsers:
            return self._browsers[key]
        kwargs: dict = {
            "headless": True,
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-features=IsolateOrigins,site-per-process",
            ],
        }
        if proxy_cfg:
            kwargs["proxy"] = proxy_cfg
        browser = await self._pw.chromium.launch(**kwargs)
        self._browsers[key] = browser
        return browser

    async def context_for(
        self, *, key: str, profile: UAProfile, cookies: dict[str, str],
        identity: IdentityStore, proxy_cfg: Optional[dict] = None,
        base_domain: str = "",
    ):
        async with self._lock:
            if key in self._contexts:
                self._context_last_use[key] = time.monotonic()
                return self._contexts[key]

            while len(self._contexts) >= self.MAX_CONTEXTS:
                oldest = min(self._context_last_use, key=self._context_last_use.get)
                await self._close_context_internal(oldest)

            browser = await self._browser_for(proxy_cfg)
            info = identity.fingerprint_ctx(key)

            pw_cookies = []
            for k, v in cookies.items():
                dom = base_domain if k.startswith("__Host-") else f".{base_domain}"
                pw_cookies.append({
                    "name": k, "value": v, "domain": dom, "path": "/",
                    "httpOnly": k in CF_COOKIES,
                    "secure": True, "sameSite": "Lax",
                })

            ctx = await browser.new_context(
                user_agent=profile.ua,
                viewport=info["screen"],
                locale=info["locale"],
                timezone_id=info["timezone_id"],
                device_scale_factor=info["pixel_ratio"],
                storage_state={"cookies": pw_cookies, "origins": []},
            )
            await ctx.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                Object.defineProperty(navigator, 'languages', {get: () => ['en-US','en']});
                Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
                window.chrome = window.chrome || {runtime: {}};
                const orig = window.navigator.permissions.query;
                window.navigator.permissions.query = (p) => (
                    p.name === 'notifications'
                        ? Promise.resolve({state: Notification.permission})
                        : orig(p)
                );
            """)
            self._contexts[key] = ctx
            self._context_last_use[key] = time.monotonic()
            return ctx

    async def _close_context_internal(self, key: str):
        ctx = self._contexts.pop(key, None)
        self._context_last_use.pop(key, None)
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:
                pass

    async def drop_context(self, key: str):
        async with self._lock:
            await self._close_context_internal(key)

    async def shutdown(self):
        for ctx in list(self._contexts.values()):
            try:
                await ctx.close()
            except Exception:
                pass
        for b in list(self._browsers.values()):
            try:
                await b.close()
            except Exception:
                pass
        self._contexts.clear()
        self._context_last_use.clear()
        self._browsers.clear()
        if self._pw:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None


async def solve_cf_challenge(
    *,
    url: str,
    cookies: dict[str, str],
    profile: UAProfile,
    identity: IdentityStore,
    account_key: str,
    proxy_cfg: Optional[dict] = None,
    timeout: float = 60.0,
) -> dict[str, str]:
    bm = BrowserManager.get()
    await bm.start()
    if not bm.available:
        raise BlockedError(f"browser unavailable: {bm._init_error}")

    ctx_key = f"cf:{account_key}"
    base_domain = urlparse(url).netloc
    ctx = await bm.context_for(
        key=ctx_key, profile=profile, cookies=cookies,
        identity=identity, proxy_cfg=proxy_cfg, base_domain=base_domain,
    )

    page = await ctx.new_page()
    try:
        try:
            await page.goto(url, wait_until="domcontentloaded",
                            timeout=int(timeout * 1000))
        except Exception as e:
            log.debug("solve_cf: goto failed: %s", e)

        deadline = time.monotonic() + timeout
        tick = 0
        while time.monotonic() < deadline:
            jar = await ctx.cookies()
            names = {c["name"] for c in jar}
            if "cf_clearance" in names:
                log.info("solve_cf: cf_clearance acquired for %s", account_key)
                break
            if tick % 3 == 0:
                await _click_turnstile(page)
            tick += 1
            await asyncio.sleep(1.0)

        jar = await ctx.cookies()
        out = {c["name"]: c["value"] for c in jar}
        cf = [k for k in out if k in CF_COOKIES]
        log.info("solve_cf: harvested cookies=%s", cf)
        return out
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def _click_turnstile(page):
    try:
        for fr in page.frames:
            furl = fr.url or ""
            if "challenges.cloudflare.com" not in furl:
                continue
            for sel in (
                "input[type=checkbox]",
                "label.cb-lb",
                "#challenge-stage .cb-c",
                "div.cb-c",
            ):
                try:
                    el = await fr.query_selector(sel)
                    if el:
                        await el.click(timeout=1500)
                        log.debug("solve_cf: clicked turnstile (%s)", sel)
                        return
                except Exception:
                    continue
    except Exception:
        pass


@dataclass
class Account:
    key: str
    profile: UAProfile
    base_origin: str
    proxy: Optional[str] = None
    cookie_key: Optional[str] = None
    cf_min_refresh: float = 20 * 60.0

    def __post_init__(self):
        self._lock = asyncio.Lock()
        self._pacer = HumanPacer(per_minute=30, jitter_lo=0.5, jitter_hi=2.0)
        self._last_refresh: float = 0.0
        self._cookies = CookieStore()
        self._identity = IdentityStore(namespace=self.key)
        self._client: Optional[HttpClient] = None

    def client(self) -> HttpClient:
        if self._client is None:
            self._client = HttpClient(
                base_origin=self.base_origin,
                profile=self.profile,
                proxy=self.proxy,
                cookie_key=self.cookie_key or self.key,
                identity=self._identity,
            )
        return self._client

    async def warm(self, force: bool = False):
        async with self._lock:
            if not force and time.monotonic() - self._last_refresh < 60:
                return
            try:
                async with self.client() as c:
                    headers = browser_headers(
                        self.profile, self.base_origin, navigation=True,
                    )
                    await c.request_with_cf("GET", "/", headers=headers)
            except Exception as e:
                log.warning("warm(%s) failed: %s", self.key, e)
            self._last_refresh = time.monotonic()

    async def refresh_if_stale(self):
        age = self._cookies.cf_clearance_age(self.cookie_key or self.key)
        if age > self.cf_min_refresh:
            await self.warm()

    async def call(self, method: str, path: str, *, navigation: bool = False, **kwargs):
        headers = dict(kwargs.pop("headers", None) or {})
        for k, v in browser_headers(
            self.profile, self.base_origin, navigation=navigation,
        ).items():
            headers.setdefault(k, v)
        kwargs["headers"] = headers

        await self.refresh_if_stale()
        async with self._lock:
            await self._pacer.wait()
            async with self.client() as c:
                return await c.request_with_cf(method, path, **kwargs)


def make_cf_router(
    accounts: list[Account],
    upstream_base: str,
    *,
    path_prefix: str = "/v1",
    auth_inject: Optional[str] = None,
):
    from fastapi import APIRouter, Request, Response, HTTPException

    path_prefix = path_prefix.rstrip("/")
    router = APIRouter()
    by_key = {a.key: a for a in accounts}
    if not by_key:
        raise ValueError("make_cf_router: at least one account required")
    default_key = accounts[0].key

    @router.api_route(path_prefix + "/{rest:path}",
                      methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def proxy(rest: str, request: Request):
        acct_key = (request.query_params.get("account")
                    or request.headers.get("x-account")
                    or default_key)
        acct = by_key.get(acct_key)
        if not acct:
            raise HTTPException(404, f"unknown account: {acct_key}")

        body = await request.body()
        fwd: dict[str, str] = {
            k: v for k, v in request.headers.items()
            if k.lower() not in ("host", "content-length", "connection",
                                 "transfer-encoding", "accept-encoding")
        }
        if auth_inject and "authorization" not in {k.lower() for k in fwd}:
            fwd["Authorization"] = auth_inject

        try:
            resp = await acct.call(
                request.method,
                f"{path_prefix}/{rest}",
                headers=fwd,
                data=body if body else None,
                allow_redirects=False,
                timeout=120,
                navigation=False,
            )
        except AuthError:
            raise HTTPException(401, "upstream auth failed")
        except RateLimitError:
            raise HTTPException(429, "upstream rate limited")
        except (BlockedError, CFChallengeError) as e:
            raise HTTPException(503, f"cf: {e}")

        out_headers = {
            k: v for k, v in resp.headers.items()
            if k.lower() not in ("content-length", "content-encoding",
                                 "transfer-encoding", "connection")
        }
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=out_headers,
        )

    @router.get("/_cf_health")
    async def health():
        out = {"accounts": []}
        for a in accounts:
            age = a._cookies.cf_clearance_age(a.cookie_key or a.key)
            out["accounts"].append({
                "key": a.key,
                "cf_clearance_age_s": None if age == float("inf") else round(age, 1),
                "proxy": bool(a.proxy),
                "profile": a.profile.impersonate,
            })
        return out

    @router.post("/_cf_warm/{acct_key}")
    async def warm(acct_key: str):
        a = by_key.get(acct_key)
        if not a:
            raise HTTPException(404)
        await a.warm(force=True)
        return {"ok": True, "key": a.key}

    return router


_URL_RE = re.compile(r'https?://[^\s"\'<>()\[\]{},;]+')

_install_state: dict = {
    "installed": False,
    "transport": "auto",
    "patches": [],
    "originals": [],
    "detected": {"urls": [], "proxies": [], "clients": [], "origin": None},
}


def _scan_scope(ns: dict) -> dict:
    urls: set[str] = set()
    proxies: set[str] = set()
    clients: list[tuple[str, str, Any]] = []

    import importlib
    try: _rq = importlib.import_module("requests")
    except ImportError: _rq = None
    try: _hx = importlib.import_module("httpx")
    except ImportError: _hx = None
    try: _ah = importlib.import_module("aiohttp")
    except ImportError: _ah = None

    for name, val in list(ns.items()):
        if not name or name.startswith("_"): continue
        if isinstance(val, str):
            for m in _URL_RE.finditer(val):
                urls.add(m.group(0))
            if "proxy" in name.lower() and "://" in val:
                proxies.add(val)
        if _rq is not None and isinstance(val, _rq.Session):
            clients.append((name, "requests.Session", val))
        if _hx is not None:
            if isinstance(val, _hx.Client):
                clients.append((name, "httpx.Client", val))
            elif isinstance(val, _hx.AsyncClient):
                clients.append((name, "httpx.AsyncClient", val))
        if _ah is not None and isinstance(val, _ah.ClientSession):
            clients.append((name, "aiohttp.ClientSession", val))

    for k in ("HTTPS_PROXY","HTTP_PROXY","ALL_PROXY","https_proxy","http_proxy","all_proxy"):
        v = os.environ.get(k)
        if v: proxies.add(v)

    origin = None
    if urls:
        c: Counter = Counter()
        for u in urls:
            try:
                p = urlparse(u)
                if p.scheme and p.netloc:
                    c[f"{p.scheme}://{p.netloc}"] += 1
            except Exception:
                pass
        if c: origin = c.most_common(1)[0][0]
    return {"urls": sorted(urls), "proxies": sorted(proxies),
            "clients": clients, "origin": origin}


def _to_requests_response(cffi_resp, request=None):
    import requests as _rq
    out = _rq.Response()
    out.status_code = cffi_resp.status_code
    try: out.headers.update(cffi_resp.headers)
    except Exception: pass
    out._content = cffi_resp.content
    out._content_consumed = True
    out.url = cffi_resp.url
    out.encoding = getattr(cffi_resp, "encoding", None) or "utf-8"
    out.reason = getattr(cffi_resp, "reason", "") or ""
    out.request = request
    try:
        from requests.cookies import RequestsCookieJar
        jar = RequestsCookieJar()
        for c in cffi_resp.cookies.jar:
            try:
                jar.set(getattr(c,"name",""), getattr(c,"value",""),
                        domain=getattr(c,"domain","") or "",
                        path=getattr(c,"path","/") or "/")
            except Exception: pass
        out.cookies = jar
    except Exception: pass
    return out


def _get_or_make_profile(client_obj) -> UAProfile:
    p = getattr(client_obj, "_anti_detect_profile", None)
    if p is None:
        p = pick_profile()
        try: client_obj._anti_detect_profile = p
        except Exception: pass
    return p


def _patch_requests(state: dict, use_cffi: bool = True) -> None:
    try:
        import requests as _rq
    except ImportError:
        return
    if getattr(_rq.Session, "_anti_detect_patched", False):
        return
    from curl_cffi.requests import Session as _Cffi
    orig_send = _rq.Session.send
    state["originals"].append((_rq.Session, "send", orig_send))

    def stealth_send(self, request, **kwargs):
        try:
            profile = _get_or_make_profile(self)
            url_p = urlparse(request.url)
            origin = f"{url_p.scheme}://{url_p.netloc}"
            merged = dict(request.headers)
            nav = str(request.method).upper() == "GET" and "text/html" in (request.headers.get("Accept") or "")
            for k, v in browser_headers(profile, origin=origin, navigation=nav).items():
                if k in _SKIP_HEADERS: continue
                merged.setdefault(k, v)
        except Exception:
            return orig_send(self, request, **kwargs)

        body = request.body
        body_streamable = body is not None and not isinstance(body, (bytes, bytearray, str))
        if not use_cffi or kwargs.get("stream", False) or body_streamable:
            request.headers = merged
            return orig_send(self, request, **kwargs)

        try:
            if not hasattr(self, "_anti_detect_cffi") or self._anti_detect_cffi is None:
                try:
                    self._anti_detect_cffi = _Cffi(
                        impersonate=profile.impersonate,
                        timeout=getattr(self, "_anti_detect_timeout", _DEFAULT_TIMEOUT),
                    )
                except Exception:
                    self._anti_detect_cffi = _Cffi(
                        timeout=getattr(self, "_anti_detect_timeout", _DEFAULT_TIMEOUT),
                    )
            req_timeout = kwargs.get("timeout") or getattr(self, "_anti_detect_timeout", _DEFAULT_TIMEOUT)
            allow_redirects = kwargs.get("allow_redirects", True)
            req_kw: dict[str, Any] = dict(headers=merged, allow_redirects=allow_redirects, timeout=req_timeout)
            if isinstance(body, str): body = body.encode("utf-8")
            if body is not None: req_kw["data"] = body
            proxies = kwargs.get("proxies") or getattr(self, "proxies", None)
            if proxies:
                purl = proxies.get("https") or proxies.get("http")
                if purl: req_kw["proxy"] = purl
            if kwargs.get("verify") is False: req_kw["verify"] = False
            resp = self._anti_detect_cffi.request(request.method, request.url, **req_kw)
            try:
                for c in self._anti_detect_cffi.cookies.jar:
                    try:
                        self.cookies.set(getattr(c,"name",""), getattr(c,"value",""),
                                         domain=getattr(c,"domain","") or "",
                                         path=getattr(c,"path","/") or "/")
                    except Exception: pass
            except Exception: pass
            return _to_requests_response(resp, request)
        except Exception as e:
            log.debug("anti_detect: cffi transport failed (%s), falling back", e)
            request.headers = merged
            return orig_send(self, request, **kwargs)

    _rq.Session.send = stealth_send
    _rq.Session._anti_detect_patched = True
    state["patches"].append(f"requests.Session.send{' → curl_cffi' if use_cffi else ' (headers)'}")

    if not getattr(_rq.Session, "_anti_detect_close_patched", False):
        orig_close = _rq.Session.close
        state["originals"].append((_rq.Session, "close", orig_close))

        def patched_close(self):
            cffi_sess = getattr(self, "_anti_detect_cffi", None)
            if cffi_sess is not None:
                try: cffi_sess.close()
                except Exception: pass
                self._anti_detect_cffi = None
            return orig_close(self)

        _rq.Session.close = patched_close
        _rq.Session._anti_detect_close_patched = True


def _patch_httpx(state: dict) -> None:
    try:
        import httpx as _hx
    except ImportError: return
    if getattr(_hx.Client, "_anti_detect_patched", False): return

    orig = _hx.Client.send
    state["originals"].append((_hx.Client, "send", orig))
    def stealth_send(self, request, **kwargs):
        try:
            profile = _get_or_make_profile(self)
            url_p = urlparse(str(request.url))
            origin = f"{url_p.scheme}://{url_p.netloc}"
            for k, v in _safe_headers(browser_headers(profile, origin=origin), drop_accept_encoding=True).items():
                if k not in request.headers: request.headers[k] = v
        except Exception: pass
        return orig(self, request, **kwargs)
    _hx.Client.send = stealth_send
    _hx.Client._anti_detect_patched = True
    state["patches"].append("httpx.Client.send")

    if hasattr(_hx, "AsyncClient"):
        orig_a = _hx.AsyncClient.send
        state["originals"].append((_hx.AsyncClient, "send", orig_a))
        async def stealth_asend(self, request, **kwargs):
            try:
                profile = _get_or_make_profile(self)
                url_p = urlparse(str(request.url))
                origin = f"{url_p.scheme}://{url_p.netloc}"
                for k, v in _safe_headers(browser_headers(profile, origin=origin), drop_accept_encoding=True).items():
                    if k not in request.headers: request.headers[k] = v
            except Exception: pass
            return await orig_a(self, request, **kwargs)
        _hx.AsyncClient.send = stealth_asend
        _hx.AsyncClient._anti_detect_patched = True
        state["patches"].append("httpx.AsyncClient.send")


def _patch_aiohttp(state: dict) -> None:
    try:
        import aiohttp as _ah
    except ImportError: return
    if getattr(_ah.ClientSession, "_anti_detect_patched", False): return

    orig = _ah.ClientSession._request
    state["originals"].append((_ah.ClientSession, "_request", orig))
    async def stealth(self, method, url, **kwargs):
        try:
            profile = _get_or_make_profile(self)
            url_p = urlparse(str(url))
            origin = f"{url_p.scheme}://{url_p.netloc}"
            headers = dict(kwargs.get("headers") or {})
            for k, v in _safe_headers(browser_headers(profile, origin=origin), drop_accept_encoding=True).items():
                headers.setdefault(k, v)
            kwargs["headers"] = headers
        except Exception: pass
        return await orig(self, method, url, **kwargs)
    _ah.ClientSession._request = stealth
    _ah.ClientSession._anti_detect_patched = True
    state["patches"].append("aiohttp.ClientSession._request")


def _patch_curl_cffi(state: dict) -> None:
    try:
        from curl_cffi.requests import Session as _Cffi
    except ImportError: return
    if getattr(_Cffi, "_anti_detect_patched", False): return

    orig = _Cffi.request
    state["originals"].append((_Cffi, "request", orig))
    def stealth(self, method, url, **kwargs):
        try:
            profile = _get_or_make_profile(self)
            url_p = urlparse(url)
            origin = f"{url_p.scheme}://{url_p.netloc}"
            headers = dict(kwargs.get("headers") or {})
            for k, v in _safe_headers(browser_headers(profile, origin=origin)).items():
                headers.setdefault(k, v)
            kwargs["headers"] = headers
        except Exception: pass
        return orig(self, method, url, **kwargs)
    _Cffi.request = stealth
    _Cffi._anti_detect_patched = True
    state["patches"].append("curl_cffi.Session.request")


def install(scope: Optional[dict] = None, transport: str = "auto", silent: bool = False) -> dict:
    if _install_state["installed"]:
        return _install_state["detected"]
    if scope is None:
        try: scope = sys.modules["__main__"].__dict__
        except Exception: scope = {}
    detected = _scan_scope(scope)
    _install_state["detected"] = detected
    _install_state["transport"] = transport
    if not silent:
        try:
            log.info("anti_detect: detected %d url(s), %d proxy(ies), %d client(s) — origin=%s",
                     len(detected["urls"]), len(detected["proxies"]),
                     len(detected["clients"]), detected["origin"] or "?")
        except Exception: pass
    use_cffi = transport in ("auto", "curl_cffi")
    _patch_requests(_install_state, use_cffi=use_cffi)
    _patch_httpx(_install_state)
    _patch_aiohttp(_install_state)
    _patch_curl_cffi(_install_state)
    for _, _, obj in detected["clients"]:
        try:
            if getattr(obj, "_anti_detect_profile", None) is None:
                obj._anti_detect_profile = pick_profile()
        except Exception: pass
    _install_state["installed"] = True
    if not silent:
        try:
            log.info("anti_detect: patched → %s",
                     ", ".join(_install_state["patches"]) or "(nothing)")
        except Exception: pass
    return detected


def uninstall() -> None:
    for cls, meth, orig in _install_state["originals"]:
        try: setattr(cls, meth, orig)
        except Exception: pass
        try:
            tag = f"_anti_detect_{'close_' if meth == 'close' else ''}patched"
            if hasattr(cls, tag):
                delattr(cls, tag)
        except Exception: pass
    _install_state["installed"] = False
    _install_state["patches"] = []
    _install_state["originals"] = []


def install_state() -> dict:
    return {
        "installed": _install_state["installed"],
        "transport": _install_state["transport"],
        "patches": list(_install_state["patches"]),
        "detected": {
            "urls": list(_install_state["detected"]["urls"]),
            "proxies": list(_install_state["detected"]["proxies"]),
            "clients": [(n, k) for n, k, _ in _install_state["detected"]["clients"]],
            "origin": _install_state["detected"]["origin"],
        },
    }


__all__ = [
    "AntiDetectError","BlockedError","RateLimitError","AuthError","ProxyDeadError","CFChallengeError",
    "CFStatus","classify_cf_response","CF_COOKIES","PERSIST_COOKIES","SHORT_COOKIES",
    "HttpClient","Account","make_cf_router","solve_cf_challenge",
    "HumanPacer","TokenBucket","jitter","human_delay",
    "ProxyPool","Proxy","BrowserManager",
    "IdentityStore","CookieStore","parse_cookie_header","cookie_domain",
    "UAProfile","pick_profile","all_profiles","browser_headers","ordered",
    "install","uninstall","install_state",
]


async def _demo():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s")
    accounts = [
        Account(key="acc1", profile=pick_profile(seed=1),
                base_origin="https://httpbin.org",
                proxy=None, cookie_key="acc1"),
        Account(key="acc2", profile=pick_profile(seed=2),
                base_origin="https://httpbin.org",
                proxy=None, cookie_key="acc2"),
    ]
    for a in accounts:
        await a.warm()
        try:
            r = await a.call("GET", "/headers")
            data = r.json()
            ua = (data.get("headers", {}).get("User-Agent") or "")[:60]
            sch = (data.get("headers", {}).get("Sec-Ch-Ua") or "")[:40]
            print(f"[{a.key}] ok  UA={ua}…  sec-ch-ua={sch}…")
        except Exception as e:
            print(f"[{a.key}] failed: {e}")
    await BrowserManager.get().shutdown()


if __name__ == "__main__":
    if "--demo" in sys.argv:
        asyncio.run(_demo())
    elif "--uninstall" in sys.argv:
        install(silent=True); uninstall(); print("[*] uninstalled")
    else:
        install()