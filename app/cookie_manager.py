import asyncio
import datetime
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple

from app.config import settings
from app.cookie_shield import CookieShield, has_critical_auth
from app.database import Database, VALID_COOKIE_PROVIDERS

logger = logging.getLogger(__name__)


class CookieValidationError(ValueError):
    pass


class NoAvailableCookieError(RuntimeError):
    pass


DEFAULT_COOKIE_DOMAINS = {
    "claude": ".claude.ai",
    "deepseek": ".deepseek.com",
    "gemini": ".google.com",
}

GEMINI_HOST_SPECIFIC_COOKIES = {"OSID", "__Secure-OSID", "COMPASS"}


def _normalize_same_site(val: Any, secure: bool = True) -> str:
    if val is None:
        return "Lax"
    s = str(val).strip().lower()
    if s in ("none", "no_restriction"):
        # Chromium rejects SameSite=None on non-secure cookies
        return "None" if secure else "Lax"
    if s == "strict":
        return "Strict"
    return "Lax"


def _normalize_single_cookie(raw: Dict[str, Any], default_domain: str = "") -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    value = raw.get("value")
    if not name or value is None:
        return None

    secure = bool(raw.get("secure", False))
    domain = str(raw.get("domain", "") or default_domain).strip()

    cookie: Dict[str, Any] = {
        "name": str(name).strip(),
        "value": str(value),
        "domain": domain,
        "path": str(raw.get("path", "/") or "/"),
        "httpOnly": bool(raw.get("httpOnly", False)),
        "secure": secure,
        "sameSite": _normalize_same_site(raw.get("sameSite"), secure=secure),
    }

    exp = raw.get("expires", raw.get("expirationDate"))
    if exp is not None:
        try:
            exp_val = float(exp)
            cookie["expires"] = exp_val if exp_val > 0 else -1
        except (TypeError, ValueError):
            if isinstance(exp, str) and exp.strip() and exp.strip().lower() != "session":
                try:
                    dt = datetime.datetime.fromisoformat(exp.strip().replace("Z", "+00:00"))
                    cookie["expires"] = dt.timestamp()
                except Exception:
                    pass

    if not cookie["domain"] and raw.get("url"):
        cookie["url"] = str(raw["url"])
        cookie.pop("domain", None)
        cookie.pop("path", None)

    return cookie


def _parse_devtools_tsv(text: str, provider: Optional[str] = None) -> Optional[Tuple[List[Dict[str, Any]], List[Any]]]:
    """
    Parse Chrome DevTools (F12 -> Application -> Cookies) copy-pasted tab-separated rows:
    Name | Value | Domain | Path | Expires | Size | HttpOnly | Secure | SameSite | ...
    Also supports hybrid paste where a `userToken=...` or `userToken\t...` line from
    DeepSeek Local Storage is appended alongside the Cookies table!
    """
    lines = [ln for ln in text.splitlines() if ln.strip()]
    tab_lines = [ln for ln in lines if "\t" in ln]
    if not tab_lines:
        return None

    cookies: List[Dict[str, Any]] = []
    origins: List[Any] = []
    ds_local_storage: List[Dict[str, str]] = []
    default_domain = DEFAULT_COOKIE_DOMAINS.get(provider or "", "")

    for line in lines:
        if "\t" not in line:
            # Hybrid support: allow appending `userToken=...` or `key=value` lines after DevTools TSV
            stripped = line.strip()
            if "=" in stripped:
                k, v = stripped.split("=", 1)
                k = k.strip().strip('"').strip("'")
                v = v.strip().strip('"').strip("'")
                if provider == "deepseek" and k == "userToken" and v:
                    ls_val = v if v.startswith("{") else json.dumps({"value": v, "__version": "0"})
                    ds_local_storage.append({"name": "userToken", "value": ls_val})
            continue

        cols = line.split("\t")
        if len(cols) < 2:
            continue
        name = cols[0].strip()
        value = cols[1].strip()
        # Skip DevTools table header if copied
        if name.lower() == "name" and value.lower() == "value":
            continue
        if not name or not value:
            continue

        # DeepSeek Local Storage row (`userToken\t{"value":"..."}`)
        if provider == "deepseek" and name == "userToken":
            ls_val = value if value.startswith("{") else json.dumps({"value": value, "__version": "0"})
            ds_local_storage.append({"name": "userToken", "value": ls_val})
            if len(cols) < 4:
                continue

        if len(cols) >= 4:
            domain = cols[2].strip() or default_domain
            path = cols[3].strip() or "/"
            exp_str = cols[4].strip() if len(cols) > 4 else ""
            http_only = (cols[6].strip() in ("✓", "✔", "true", "True", "1")) if len(cols) > 6 else False
            secure = (cols[7].strip() in ("✓", "✔", "true", "True", "1")) if len(cols) > 7 else name.startswith("__Secure-")
            same_site_raw = cols[8].strip() if len(cols) > 8 else ""
            item: Dict[str, Any] = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path,
                "httpOnly": http_only,
                "secure": secure,
                "sameSite": _normalize_same_site(same_site_raw, secure=secure),
            }
            if exp_str and exp_str.lower() != "session":
                try:
                    dt = datetime.datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
                    item["expires"] = dt.timestamp()
                except Exception:
                    pass
            cookies.append(item)
        else:
            # 2-column TSV (Name \t Value)
            domain = "gemini.google.com" if (provider == "gemini" and name in GEMINI_HOST_SPECIFIC_COOKIES) else default_domain
            cookies.append(
                {
                    "name": name,
                    "value": value,
                    "domain": domain,
                    "path": "/",
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "Lax",
                }
            )

    if ds_local_storage:
        origins.append({"origin": "https://chat.deepseek.com", "localStorage": ds_local_storage})

    if not cookies and not origins:
        return None
    return cookies, origins


def _parse_key_value_or_header(text: str, provider: Optional[str] = None) -> Optional[Tuple[List[Dict[str, Any]], List[Any]]]:
    """
    Parse raw Cookie header (`a=1; b=2`), newline-separated `KEY=VALUE` / `KEY: VALUE` pairs,
    or a bare Claude `sessionKey` (`sk-ant-sid01-...`).
    """
    default_domain = DEFAULT_COOKIE_DOMAINS.get(provider or "", "")
    if not default_domain:
        return None

    stripped = text.strip()
    if stripped.lower().startswith("cookie:"):
        stripped = stripped[7:].strip()

    # Convenience: bare Claude sessionKey pasted directly
    if provider == "claude" and stripped.startswith("sk-ant-") and "\n" not in stripped and "=" not in stripped:
        return (
            [
                {
                    "name": "sessionKey",
                    "value": stripped,
                    "domain": ".claude.ai",
                    "path": "/",
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "Lax",
                }
            ],
            [],
        )

    pairs: List[Tuple[str, str]] = []
    # Check semicolon-separated Cookie header on a single line
    if "\n" not in stripped and ";" in stripped and "=" in stripped:
        tokens = [tok.strip() for tok in stripped.split(";") if tok.strip()]
    else:
        tokens = [ln.strip() for ln in stripped.splitlines() if ln.strip()]

    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
        elif ":" in tok and not tok.startswith("http"):
            k, v = tok.split(":", 1)
        else:
            continue
        k = k.strip().strip('"').strip("'")
        v = v.strip().strip('"').strip("'")
        if k and v and re.fullmatch(r"[A-Za-z0-9_.-]+", k):
            pairs.append((k, v))

    if not pairs:
        return None

    cookies: List[Dict[str, Any]] = []
    origins: List[Any] = []
    ds_local_storage: List[Dict[str, str]] = []

    for name, value in pairs:
        if provider == "deepseek" and name == "userToken":
            # DeepSeek stores userToken in localStorage (usually JSON string `{"value":"..."}`)
            ls_val = value if value.startswith("{") else json.dumps({"value": value, "__version": "0"})
            ds_local_storage.append({"name": "userToken", "value": ls_val})

        domain = (
            "gemini.google.com"
            if (provider == "gemini" and name in GEMINI_HOST_SPECIFIC_COOKIES)
            else default_domain
        )
        cookies.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": "/",
                "httpOnly": not name.startswith("_ga"),
                "secure": True,
                "sameSite": "Lax",
            }
        )

    if ds_local_storage:
        origins.append({"origin": "https://chat.deepseek.com", "localStorage": ds_local_storage})

    return cookies, origins


def _build_metadata(normalized_cookies: List[Dict[str, Any]], origins: List[Any], source_format: str) -> Dict[str, Any]:
    domains: Set[str] = set()
    cookie_names: Set[str] = set()
    for c in normalized_cookies:
        cookie_names.add(c["name"])
        if c.get("domain"):
            domains.add(c["domain"].lstrip("."))

    has_ds_user_token = False
    for origin in origins:
        if isinstance(origin, dict):
            for item in origin.get("localStorage", []):
                if isinstance(item, dict) and item.get("name") == "userToken" and item.get("value"):
                    has_ds_user_token = True

    return {
        "cookie_count": len(normalized_cookies),
        "domains": sorted(domains)[:6],
        "has_session_key": "sessionKey" in cookie_names or "sessionKeyV3" in cookie_names,
        "has_gemini_psid": "__Secure-1PSID" in cookie_names or "__Secure-3PSID" in cookie_names,
        "has_deepseek_user_token": has_ds_user_token,
        "has_origins": len(origins) > 0,
        "source_format": source_format,
    }


def parse_and_normalize_cookie_input(
    raw_text: str | bytes,
    provider: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Universal cookie parser & normalizer into Playwright `storage_state` format.
    Supports:
      1. Playwright storage_state JSON: {"cookies": [...], "origins": [...]}
      2. Browser extension JSON array (Cookie-Editor / EditThisCookie): [...]
      3. Chrome F12 DevTools -> Application -> Cookies tab-separated copy-paste
      4. Raw `Cookie:` header / `name=value` lines (and bare Claude `sk-ant-...` sessionKey)
    """
    if isinstance(raw_text, bytes):
        try:
            text = raw_text.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_text.decode("latin-1")
    else:
        text = raw_text

    text = text.strip()
    if not text:
        raise CookieValidationError("فایل یا متن کوکی خالی است.")

    default_domain = DEFAULT_COOKIE_DOMAINS.get(provider or "", "")

    # 1 & 2. Try JSON first if it looks like JSON
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise CookieValidationError(f"فرمت JSON نامعتبر است: {e}") from e

        raw_cookies: Any = None
        origins: List[Any] = []
        if isinstance(data, list):
            raw_cookies = data
        elif isinstance(data, dict):
            if isinstance(data.get("cookies"), list):
                raw_cookies = data["cookies"]
                if isinstance(data.get("origins"), list):
                    origins = data["origins"]
            elif isinstance(data.get("data"), list):
                raw_cookies = data["data"]
            else:
                raise CookieValidationError("ساختار JSON باید لیست کوکی‌ها یا شامل کلید 'cookies' باشد.")
        else:
            raise CookieValidationError("ساختار JSON پشتیبانی نمی‌شود.")

        normalized: List[Dict[str, Any]] = []
        for item in raw_cookies:
            norm = _normalize_single_cookie(item, default_domain=default_domain)
            if norm:
                normalized.append(norm)
        if not normalized and not origins:
            raise CookieValidationError("هیچ کوکی معتبری (دارای name و value) در JSON یافت نشد.")
        return (
            {"cookies": normalized, "origins": origins},
            _build_metadata(normalized, origins, "json"),
        )

    # 3. Try Chrome DevTools F12 TSV table (including DeepSeek Local Storage userToken rows)
    tsv_parsed = _parse_devtools_tsv(text, provider=provider)
    if tsv_parsed:
        raw_c, origins = tsv_parsed
        normalized = [n for item in raw_c if (n := _normalize_single_cookie(item, default_domain=default_domain))]
        if normalized or origins:
            return (
                {"cookies": normalized, "origins": origins},
                _build_metadata(normalized, origins, "devtools_f12"),
            )

    # 4. Try Cookie header / key=value lines
    kv_parsed = _parse_key_value_or_header(text, provider=provider)
    if kv_parsed:
        raw_c, origins = kv_parsed
        normalized = [n for item in raw_c if (n := _normalize_single_cookie(item, default_domain=default_domain))]
        if normalized or origins:
            return (
                {"cookies": normalized, "origins": origins},
                _build_metadata(normalized, origins, "key_value"),
            )

    raise CookieValidationError(
        "فرمت ورودی قابل تشخیص نیست. لطفاً فایل JSON، متن کپی‌شده از جدول Cookies در F12 (Application)، یا جفت‌های name=value ارسال کنید."
    )


# Backward-compatible alias
def parse_and_normalize_cookie_json(
    raw_text: str | bytes,
    provider: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    return parse_and_normalize_cookie_input(raw_text, provider=provider)


def sanitize_cookie_filename(name: str) -> str:
    base = Path(name).name.strip()
    if not base.lower().endswith(".json"):
        base += ".json"
    stem = Path(base).stem
    stem = re.sub(r"[^a-zA-Z0-9_\-.]", "_", stem).strip("._")
    if not stem:
        stem = f"cookie_{int(time.time())}"
    return f"{stem[:64]}.json"


class CookieManager:
    """
    Unified manager for COOKIES1 (Claude), COOKIES2 (DeepSeek), and COOKIES3 (Gemini).
    Handles disk sync, adding/renaming/deleting cookies, per-cookie locks, and round-robin rotation.
    """

    def __init__(self, db: Database, shield: Optional[CookieShield] = None):
        self.db = db
        self.shield = shield or CookieShield()
        self._rr_index: Dict[str, int] = {p: 0 for p in VALID_COOKIE_PROVIDERS}
        self._cookie_locks: Dict[Tuple[str, str], asyncio.Lock] = {}
        self._pool_lock = asyncio.Lock()
        self._last_sync_ts: Dict[str, float] = {}
        # mtime-validated parsed cookie cache to avoid re-reading/re-parsing JSON under 40+ concurrent requests
        self._state_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}

    def invalidate_cache(self, provider: str, filename: str) -> None:
        self._state_cache.pop((provider, filename), None)

    def _get_lock(self, provider: str, filename: str) -> asyncio.Lock:
        key = (provider, filename)
        if key not in self._cookie_locks:
            self._cookie_locks[key] = asyncio.Lock()
        return self._cookie_locks[key]

    @staticmethod
    def get_cookie_path(provider: str, filename: str) -> Path:
        folder = settings.get_cookie_dir(provider).resolve()
        safe_name = Path(filename).name
        target = (folder / safe_name).resolve()
        if target.parent != folder:
            raise ValueError("Invalid cookie filename (path traversal blocked).")
        return target

    async def sync_provider(self, provider: str, force: bool = True) -> int:
        now_m = time.monotonic()
        if not force:
            last = self._last_sync_ts.get(provider, 0.0)
            if (now_m - last) < settings.COOKIE_SYNC_TTL_SECONDS:
                return len(await self.db.list_cookies(provider))

        folder = settings.get_cookie_dir(provider)
        folder.mkdir(parents=True, exist_ok=True)
        disk_files = sorted(p.name for p in folder.glob("*.json") if p.is_file())
        existing_set = set(disk_files)

        for fname in disk_files:
            await self.db.upsert_cookie(provider, fname)

        await self.db.prune_missing_cookies(provider, existing_set)
        self._last_sync_ts[provider] = time.monotonic()
        return len(disk_files)

    async def sync_all(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for prov in VALID_COOKIE_PROVIDERS:
            counts[prov] = await self.sync_provider(prov)
        logger.info(
            "Synced cookies: COOKIES1(Claude)=%d, COOKIES2(DeepSeek)=%d, COOKIES3(Gemini)=%d",
            counts.get("claude", 0),
            counts.get("deepseek", 0),
            counts.get("gemini", 0),
        )
        return counts

    def _next_auto_filename(self, provider: str) -> str:
        folder = settings.get_cookie_dir(provider)
        folder.mkdir(parents=True, exist_ok=True)
        existing = {p.name for p in folder.glob("*.json")}
        idx = 1
        while f"cookie_{idx}.json" in existing:
            idx += 1
        return f"cookie_{idx}.json"

    async def add_cookie(
        self,
        provider: str,
        raw_content: str | bytes,
        preferred_filename: Optional[str] = None,
        display_name: Optional[str] = None,
        overwrite: bool = False,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        if provider not in VALID_COOKIE_PROVIDERS:
            raise ValueError(f"پروایدر نامعتبر: {provider}")

        storage_state, meta = parse_and_normalize_cookie_input(raw_content, provider=provider)
        folder = settings.get_cookie_dir(provider)
        folder.mkdir(parents=True, exist_ok=True)

        if preferred_filename:
            filename = sanitize_cookie_filename(preferred_filename)
            target = self.get_cookie_path(provider, filename)
            if target.exists() and not overwrite:
                stem = target.stem
                counter = 2
                while (folder / f"{stem}_{counter}.json").exists():
                    counter += 1
                filename = f"{stem}_{counter}.json"
                target = self.get_cookie_path(provider, filename)
        else:
            filename = self._next_auto_filename(provider)
            target = self.get_cookie_path(provider, filename)

        self.shield.atomic_write_json(target, storage_state)
        self.shield.create_backup(provider, filename, storage_state)
        self._state_cache.pop((provider, filename), None)
        self._last_sync_ts.pop(provider, None)
        await self.db.upsert_cookie(provider, filename, display_name=display_name)
        await self.db.update_cookie_health(
            provider,
            filename,
            status="unknown",
            error_message="",
            exhausted_until=0.0,
        )
        record = await self.db.get_cookie(provider, filename)
        assert record is not None
        logger.info(
            "Added cookie %s/%s (name=%r, entries=%d, fmt=%s)",
            settings.COOKIE_FOLDER_NAMES[provider],
            filename,
            record.get("display_name", ""),
            meta["cookie_count"],
            meta["source_format"],
        )
        return record, meta

    async def delete_cookie(self, provider: str, filename: str) -> bool:
        path = self.get_cookie_path(provider, filename)
        lock = self._get_lock(provider, filename)
        async with lock:
            deleted_file = False
            if path.exists():
                path.unlink()
                deleted_file = True
            deleted_db = await self.db.delete_cookie_record(provider, filename)
            self._cookie_locks.pop((provider, filename), None)
            self._state_cache.pop((provider, filename), None)
            self._last_sync_ts.pop(provider, None)
            self.shield.clear_cookie_state(provider, filename)
            logger.info(
                "Deleted cookie %s/%s (file=%s, db=%s)",
                settings.COOKIE_FOLDER_NAMES[provider],
                filename,
                deleted_file,
                deleted_db,
            )
            return deleted_file or deleted_db

    async def delete_broken_cookies(self, provider: Optional[str] = None) -> List[Tuple[str, str]]:
        cookies = await self.db.list_cookies(provider)
        removed: List[Tuple[str, str]] = []
        for c in cookies:
            if c["status"] in ("expired", "error"):
                ok = await self.delete_cookie(c["provider"], c["filename"])
                if ok:
                    removed.append((c["provider"], c["filename"]))
        return removed

    async def load_storage_state(self, provider: str, filename: str) -> Dict[str, Any]:
        path = self.get_cookie_path(provider, filename)
        if not path.exists():
            restored = self.shield.try_restore_backup(provider, filename, path)
            if restored is None:
                self._state_cache.pop((provider, filename), None)
                raise FileNotFoundError(f"فایل کوکی یافت نشد: {filename}")
        mtime = path.stat().st_mtime
        cache_key = (provider, filename)
        cached = self._state_cache.get(cache_key)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            raw = path.read_text(encoding="utf-8")
            storage_state, _ = parse_and_normalize_cookie_input(raw, provider=provider)
        except Exception:
            restored = self.shield.try_restore_backup(provider, filename, path)
            if restored is None:
                raise
            storage_state = restored
            mtime = path.stat().st_mtime

        if not has_critical_auth(provider, storage_state):
            restored = self.shield.try_restore_backup(provider, filename, path)
            if restored is not None:
                storage_state = restored
                mtime = path.stat().st_mtime
        elif not self.shield.backup_path_for(provider, filename).exists():
            self.shield.create_backup(provider, filename, storage_state)

        self._state_cache[cache_key] = (mtime, storage_state)
        return storage_state

    async def inspect_cookie_file(self, provider: str, filename: str) -> Dict[str, Any]:
        path = self.get_cookie_path(provider, filename)
        info: Dict[str, Any] = {"exists": path.exists(), "size_bytes": 0, "cookie_count": 0, "domains": []}
        if not path.exists():
            return info
        info["size_bytes"] = path.stat().st_size
        try:
            raw = path.read_text(encoding="utf-8")
            _, meta = parse_and_normalize_cookie_input(raw, provider=provider)
            info.update(meta)
        except Exception as e:
            info["parse_error"] = str(e)
        return info

    async def get_candidate_cookies(
        self,
        provider: str,
        allowed_filenames: Optional[List[str]] = None,
        exclude_filenames: Optional[Set[str]] = None,
    ) -> List[Dict[str, Any]]:
        await self.sync_provider(provider, force=False)
        all_cookies = await self.db.list_cookies(provider)
        now = time.time()

        allowed_set: Optional[Set[str]] = None
        if allowed_filenames:
            # Support both plain "cookie_1.json" and provider-scoped "claude:cookie_1.json"
            scoped_matches: Set[str] = set()
            for entry in allowed_filenames:
                if ":" in entry:
                    ep, ef = entry.split(":", 1)
                    if ep == provider:
                        scoped_matches.add(ef)
                else:
                    scoped_matches.add(entry)
            allowed_set = scoped_matches

        exclude_set = exclude_filenames or set()

        eligible: List[Dict[str, Any]] = []
        for c in all_cookies:
            if not c["is_enabled"]:
                continue
            if c["filename"] in exclude_set:
                continue
            if allowed_set is not None and c["filename"] not in allowed_set:
                continue
            if c["status"] == "expired":
                continue
            if c["status"] == "exhausted" and c["exhausted_until"] > now:
                continue
            eligible.append(c)

        eligible.sort(
            key=lambda c: (
                0 if c["status"] == "healthy" else (1 if c["status"] == "unknown" else 2),
                c.get("last_used_at") or 0.0,
                c["filename"],
            )
        )
        return eligible

    @asynccontextmanager
    async def acquire_next_cookie(
        self,
        provider: str,
        allowed_filenames: Optional[List[str]] = None,
        exclude_filenames: Optional[Set[str]] = None,
    ) -> AsyncIterator[Tuple[Dict[str, Any], Path, Dict[str, Any]]]:
        selected: Optional[Dict[str, Any]] = None
        selected_lock: Optional[asyncio.Lock] = None

        async with self._pool_lock:
            candidates = await self.get_candidate_cookies(provider, allowed_filenames, exclude_filenames)
            if not candidates:
                folder_name = settings.COOKIE_FOLDER_NAMES.get(provider, provider)
                raise NoAvailableCookieError(
                    f"هیچ کوکی فعال و در دسترسی در پوشه {folder_name} وجود ندارد."
                )

            n = len(candidates)
            start = self._rr_index[provider] % n
            for offset in range(n):
                cand = candidates[(start + offset) % n]
                lk = self._get_lock(provider, cand["filename"])
                if not lk.locked():
                    selected = cand
                    selected_lock = lk
                    self._rr_index[provider] = (start + offset + 1) % n
                    break

            if selected is None:
                selected = candidates[start]
                selected_lock = self._get_lock(provider, selected["filename"])
                self._rr_index[provider] = (start + 1) % n

        assert selected is not None and selected_lock is not None
        async with selected_lock:
            cookie_path = self.get_cookie_path(provider, selected["filename"])
            storage_state = await self.load_storage_state(provider, selected["filename"])
            yield selected, cookie_path, storage_state

    @asynccontextmanager
    async def acquire_specific_cookie(
        self,
        provider: str,
        filename: str,
    ) -> AsyncIterator[Tuple[Dict[str, Any], Path, Dict[str, Any]]]:
        record = await self.db.get_cookie(provider, filename)
        if record is None:
            await self.sync_provider(provider)
            record = await self.db.get_cookie(provider, filename)
        if record is None:
            raise FileNotFoundError(f"کوکی {filename} در {settings.COOKIE_FOLDER_NAMES[provider]} یافت نشد.")

        lock = self._get_lock(provider, filename)
        async with lock:
            cookie_path = self.get_cookie_path(provider, filename)
            storage_state = await self.load_storage_state(provider, filename)
            yield record, cookie_path, storage_state
