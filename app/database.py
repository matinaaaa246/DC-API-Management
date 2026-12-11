import asyncio
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import aiosqlite


VALID_PROVIDERS = ("claude", "deepseek", "gemini", "all", "both")
VALID_COOKIE_PROVIDERS = ("claude", "deepseek", "gemini")
VALID_API_STATUSES = ("active", "disabled", "frozen")


def slugify(text: str) -> str:
    slug = text.strip().lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug).strip("-_")
    if not slug:
        slug = f"api-{secrets.token_hex(3)}"
    return slug[:48]


def generate_api_key() -> str:
    return f"dc_live_{secrets.token_urlsafe(24)}"


class Database:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._conn: Optional[aiosqlite.Connection] = None
        # Serializes concurrent SQLite writes/commits cleanly under 40+ simultaneous requests
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path), timeout=30.0)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA busy_timeout=15000;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        # Balanced Low-RAM + High-Concurrency SQLite cache (8MB cap, temp tables on disk)
        await self._conn.execute("PRAGMA cache_size=-8000;")
        await self._conn.execute("PRAGMA mmap_size=0;")
        await self._conn.execute("PRAGMA temp_store=FILE;")
        await self._init_schema()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self._conn

    async def _init_schema(self) -> None:
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS apis (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                slug TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL DEFAULT 'claude',
                api_key TEXT NOT NULL UNIQUE,
                require_auth INTEGER NOT NULL DEFAULT 1,
                dedicated_port INTEGER UNIQUE,
                status TEXT NOT NULL DEFAULT 'active',
                frozen_until REAL,
                freeze_reason TEXT NOT NULL DEFAULT '',
                total_limit INTEGER,
                hourly_limit INTEGER,
                daily_limit INTEGER,
                minute_limit INTEGER,
                max_prompt_length INTEGER,
                allowed_cookies TEXT,
                expires_at REAL,
                notes TEXT NOT NULL DEFAULT '',
                total_requests INTEGER NOT NULL DEFAULT 0,
                failed_requests INTEGER NOT NULL DEFAULT 0,
                blocked_requests INTEGER NOT NULL DEFAULT 0,
                last_request_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cookies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                filename TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                is_enabled INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'unknown',
                exhausted_until REAL NOT NULL DEFAULT 0,
                total_requests INTEGER NOT NULL DEFAULT 0,
                success_requests INTEGER NOT NULL DEFAULT 0,
                error_count INTEGER NOT NULL DEFAULT 0,
                last_used_at REAL,
                last_checked_at REAL,
                last_check_latency_ms INTEGER,
                last_response_preview TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                UNIQUE(provider, filename)
            );

            CREATE TABLE IF NOT EXISTS request_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_id INTEGER NOT NULL,
                provider TEXT NOT NULL,
                cookie_filename TEXT,
                status_code INTEGER NOT NULL,
                outcome TEXT NOT NULL,
                prompt_preview TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                latency_ms INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                FOREIGN KEY(api_id) REFERENCES apis(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS authorized_users (
                user_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                full_name TEXT NOT NULL DEFAULT '',
                authorized_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_request_logs_api_time
                ON request_logs(api_id, outcome, created_at);
            CREATE INDEX IF NOT EXISTS idx_request_logs_created
                ON request_logs(created_at);
            CREATE INDEX IF NOT EXISTS idx_cookies_provider
                ON cookies(provider, is_enabled, status);
            """
        )
        # Safe migration for existing databases created before display_name was added
        async with self.conn.execute("PRAGMA table_info(cookies)") as cur:
            cols = {row["name"] for row in await cur.fetchall()}
        if "display_name" not in cols:
            await self.conn.execute("ALTER TABLE cookies ADD COLUMN display_name TEXT NOT NULL DEFAULT ''")
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Row Deserialization Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_api(row: Optional[aiosqlite.Row]) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        d = dict(row)
        d["require_auth"] = bool(d["require_auth"])
        raw_allowed = d.get("allowed_cookies")
        if raw_allowed:
            try:
                parsed = json.loads(raw_allowed)
                d["allowed_cookies"] = parsed if isinstance(parsed, list) else None
            except Exception:
                d["allowed_cookies"] = None
        else:
            d["allowed_cookies"] = None
        return d

    @staticmethod
    def _row_to_cookie(row: Optional[aiosqlite.Row]) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        d = dict(row)
        d["is_enabled"] = bool(d["is_enabled"])
        d["display_name"] = (d.get("display_name") or "").strip()
        return d

    # ------------------------------------------------------------------
    # Settings, PIN & Authorized Users Management
    # ------------------------------------------------------------------
    async def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        async with self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self.conn.commit()

    async def get_bot_pin(self, default_pin: str = "Dcodeadmin") -> str:
        stored = await self.get_setting("bot_pin")
        if stored and stored.strip():
            return stored.strip()
        return default_pin

    async def set_bot_pin(self, new_pin: str) -> None:
        cleaned = new_pin.strip()
        if not cleaned:
            raise ValueError("پین نمی‌تواند خالی باشد.")
        await self.set_setting("bot_pin", cleaned)

    async def is_user_authorized(self, user_id: int) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM authorized_users WHERE user_id = ?",
            (int(user_id),),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def authorize_user(self, user_id: int, username: str = "", full_name: str = "") -> None:
        await self.conn.execute(
            """
            INSERT INTO authorized_users(user_id, username, full_name, authorized_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                authorized_at = excluded.authorized_at
            """,
            (int(user_id), (username or "").strip(), (full_name or "").strip(), time.time()),
        )
        await self.conn.commit()

    async def revoke_user(self, user_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM authorized_users WHERE user_id = ?",
            (int(user_id),),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def revoke_other_users(self, keep_user_id: int) -> int:
        cur = await self.conn.execute(
            "DELETE FROM authorized_users WHERE user_id != ?",
            (int(keep_user_id),),
        )
        await self.conn.commit()
        return cur.rowcount

    async def list_authorized_users(self) -> List[Dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM authorized_users ORDER BY authorized_at DESC"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    # Backward-compatible helpers
    async def get_admin_ids(self, env_admin_ids: List[int]) -> Set[int]:
        admins: Set[int] = set(env_admin_ids)
        for u in await self.list_authorized_users():
            admins.add(int(u["user_id"]))
        return admins

    async def add_admin_id(self, user_id: int) -> None:
        await self.authorize_user(int(user_id))

    async def remove_admin_id(self, user_id: int) -> bool:
        return await self.revoke_user(int(user_id))

    # ------------------------------------------------------------------
    # API CRUD & Lifecycle
    # ------------------------------------------------------------------
    async def create_api(
        self,
        name: str,
        provider: str = "claude",
        slug: Optional[str] = None,
        require_auth: bool = True,
        dedicated_port: Optional[int] = None,
        total_limit: Optional[int] = None,
        hourly_limit: Optional[int] = None,
        daily_limit: Optional[int] = None,
        minute_limit: Optional[int] = None,
        max_prompt_length: Optional[int] = None,
        allowed_cookies: Optional[List[str]] = None,
        expires_at: Optional[float] = None,
        notes: str = "",
    ) -> Dict[str, Any]:
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"Invalid provider: {provider}")

        base_slug = slugify(slug or name)
        final_slug = base_slug
        suffix = 2
        while await self.get_api_by_slug(final_slug) is not None:
            final_slug = f"{base_slug}-{suffix}"
            suffix += 1

        if dedicated_port is not None:
            if dedicated_port < 1024 or dedicated_port > 65535:
                raise ValueError("پورت اختصاصی باید بین 1024 تا 65535 باشد.")
            existing_port = await self.get_api_by_port(dedicated_port)
            if existing_port is not None:
                raise ValueError(f"پورت {dedicated_port} قبلاً توسط API '{existing_port['name']}' استفاده شده است.")

        now = time.time()
        api_key = generate_api_key()
        norm_total = total_limit if (total_limit is not None and total_limit > 0) else None
        norm_hourly = hourly_limit if (hourly_limit is not None and hourly_limit > 0) else None
        norm_daily = daily_limit if (daily_limit is not None and daily_limit > 0) else None
        norm_minute = minute_limit if (minute_limit is not None and minute_limit > 0) else None
        norm_max_len = max_prompt_length if (max_prompt_length is not None and max_prompt_length > 0) else None
        allowed_json = json.dumps(allowed_cookies) if allowed_cookies else None

        cur = await self.conn.execute(
            """
            INSERT INTO apis (
                name, slug, provider, api_key, require_auth, dedicated_port,
                status, frozen_until, freeze_reason,
                total_limit, hourly_limit, daily_limit, minute_limit,
                max_prompt_length, allowed_cookies, expires_at, notes,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'active', NULL, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name.strip(),
                final_slug,
                provider,
                api_key,
                1 if require_auth else 0,
                dedicated_port,
                norm_total,
                norm_hourly,
                norm_daily,
                norm_minute,
                norm_max_len,
                allowed_json,
                expires_at,
                notes.strip(),
                now,
                now,
            ),
        )
        await self.conn.commit()
        api = await self.get_api_by_id(cur.lastrowid)
        assert api is not None
        return api

    async def get_api_by_id(self, api_id: int) -> Optional[Dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM apis WHERE id = ?", (api_id,)) as cur:
            return self._row_to_api(await cur.fetchone())

    async def get_api_by_slug(self, slug: str) -> Optional[Dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM apis WHERE slug = ?", (slug.strip().lower(),)) as cur:
            return self._row_to_api(await cur.fetchone())

    async def get_api_by_key(self, api_key: str) -> Optional[Dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM apis WHERE api_key = ?", (api_key.strip(),)) as cur:
            return self._row_to_api(await cur.fetchone())

    async def get_api_by_port(self, port: int) -> Optional[Dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM apis WHERE dedicated_port = ?", (port,)) as cur:
            return self._row_to_api(await cur.fetchone())

    async def list_apis(self, provider: Optional[str] = None) -> List[Dict[str, Any]]:
        await self.auto_unfreeze_expired_apis()
        if provider:
            query = "SELECT * FROM apis WHERE provider = ? ORDER BY id DESC"
            params: Tuple[Any, ...] = (provider,)
        else:
            query = "SELECT * FROM apis ORDER BY id DESC"
            params = ()
        async with self.conn.execute(query, params) as cur:
            rows = await cur.fetchall()
            return [self._row_to_api(r) for r in rows if r is not None]

    async def auto_unfreeze_expired_apis(self) -> int:
        now = time.time()
        cur = await self.conn.execute(
            """
            UPDATE apis
            SET status = 'active', frozen_until = NULL, freeze_reason = '', updated_at = ?
            WHERE status = 'frozen' AND frozen_until IS NOT NULL AND frozen_until <= ?
            """,
            (now, now),
        )
        await self.conn.commit()
        return cur.rowcount

    async def update_api(self, api_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
        allowed_cols = {
            "name",
            "slug",
            "provider",
            "require_auth",
            "dedicated_port",
            "status",
            "frozen_until",
            "freeze_reason",
            "total_limit",
            "hourly_limit",
            "daily_limit",
            "minute_limit",
            "max_prompt_length",
            "allowed_cookies",
            "expires_at",
            "notes",
        }
        updates: Dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed_cols:
                continue
            if k == "slug" and v is not None:
                v = slugify(str(v))
                other = await self.get_api_by_slug(v)
                if other and other["id"] != api_id:
                    raise ValueError(f"مسیر (slug) '{v}' قبلاً استفاده شده است.")
            elif k == "provider" and v not in VALID_PROVIDERS:
                raise ValueError(f"پروایدر نامعتبر: {v}")
            elif k == "status" and v not in VALID_API_STATUSES:
                raise ValueError(f"وضعیت نامعتبر: {v}")
            elif k == "require_auth":
                v = 1 if v else 0
            elif k in ("total_limit", "hourly_limit", "daily_limit", "minute_limit", "max_prompt_length"):
                v = int(v) if (v is not None and int(v) > 0) else None
            elif k == "dedicated_port":
                if v is not None:
                    v = int(v)
                    if v < 1024 or v > 65535:
                        raise ValueError("پورت باید بین 1024 تا 65535 باشد.")
                    other = await self.get_api_by_port(v)
                    if other and other["id"] != api_id:
                        raise ValueError(f"پورت {v} توسط API دیگری اشغال شده است.")
            elif k == "allowed_cookies":
                v = json.dumps(v) if v else None
            updates[k] = v

        if not updates:
            return await self.get_api_by_id(api_id)

        updates["updated_at"] = time.time()
        set_clause = ", ".join(f"{col} = ?" for col in updates.keys())
        values = list(updates.values()) + [api_id]
        await self.conn.execute(f"UPDATE apis SET {set_clause} WHERE id = ?", values)
        await self.conn.commit()
        return await self.get_api_by_id(api_id)

    async def set_api_status(self, api_id: int, status: str) -> Optional[Dict[str, Any]]:
        if status == "active":
            return await self.update_api(api_id, status="active", frozen_until=None, freeze_reason="")
        if status == "disabled":
            return await self.update_api(api_id, status="disabled", frozen_until=None, freeze_reason="")
        raise ValueError(f"Use freeze_api() for frozen status. Got: {status}")

    async def freeze_api(
        self,
        api_id: int,
        duration_seconds: Optional[int] = None,
        reason: str = "",
    ) -> Optional[Dict[str, Any]]:
        frozen_until = (time.time() + duration_seconds) if (duration_seconds and duration_seconds > 0) else None
        return await self.update_api(
            api_id,
            status="frozen",
            frozen_until=frozen_until,
            freeze_reason=reason,
        )

    async def unfreeze_api(self, api_id: int) -> Optional[Dict[str, Any]]:
        return await self.update_api(api_id, status="active", frozen_until=None, freeze_reason="")

    async def adjust_api_limit(
        self,
        api_id: int,
        limit_field: str,
        delta: Optional[int] = None,
        absolute: Optional[int] = None,
        unlimited: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if limit_field not in ("total_limit", "hourly_limit", "daily_limit", "minute_limit"):
            raise ValueError(f"Invalid limit field: {limit_field}")
        api = await self.get_api_by_id(api_id)
        if not api:
            return None
        if unlimited:
            new_val = None
        elif absolute is not None:
            new_val = absolute if absolute > 0 else None
        elif delta is not None:
            current = api.get(limit_field) or 0
            computed = max(0, current + delta)
            new_val = computed if computed > 0 else None
        else:
            return api
        return await self.update_api(api_id, **{limit_field: new_val})

    async def reset_api_usage(self, api_id: int, clear_logs: bool = False) -> Optional[Dict[str, Any]]:
        now = time.time()
        await self.conn.execute(
            "UPDATE apis SET total_requests = 0, failed_requests = 0, blocked_requests = 0, updated_at = ? WHERE id = ?",
            (now, api_id),
        )
        if clear_logs:
            await self.conn.execute("DELETE FROM request_logs WHERE api_id = ?", (api_id,))
        await self.conn.commit()
        return await self.get_api_by_id(api_id)

    async def regenerate_api_key(self, api_id: int) -> Optional[Dict[str, Any]]:
        new_key = generate_api_key()
        await self.conn.execute(
            "UPDATE apis SET api_key = ?, updated_at = ? WHERE id = ?",
            (new_key, time.time(), api_id),
        )
        await self.conn.commit()
        return await self.get_api_by_id(api_id)

    async def delete_api(self, api_id: int) -> bool:
        cur = await self.conn.execute("DELETE FROM apis WHERE id = ?", (api_id,))
        await self.conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Request Logging & Usage Stats
    # ------------------------------------------------------------------
    async def log_request(
        self,
        api_id: int,
        provider: str,
        status_code: int,
        outcome: str,
        cookie_filename: Optional[str] = None,
        prompt_preview: str = "",
        error_message: str = "",
        latency_ms: int = 0,
    ) -> None:
        now = time.time()
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO request_logs (
                    api_id, provider, cookie_filename, status_code, outcome,
                    prompt_preview, error_message, latency_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    api_id,
                    provider,
                    cookie_filename,
                    status_code,
                    outcome,
                    prompt_preview[:160],
                    error_message[:300],
                    latency_ms,
                    now,
                ),
            )
            if outcome == "success":
                await self.conn.execute(
                    "UPDATE apis SET total_requests = total_requests + 1, last_request_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, api_id),
                )
            elif outcome == "failed":
                await self.conn.execute(
                    "UPDATE apis SET failed_requests = failed_requests + 1, last_request_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, api_id),
                )
            elif outcome == "blocked":
                await self.conn.execute(
                    "UPDATE apis SET blocked_requests = blocked_requests + 1, updated_at = ? WHERE id = ?",
                    (now, api_id),
                )
            await self.conn.commit()

    async def get_api_rolling_usage(self, api_id: int) -> Dict[str, Any]:
        now = time.time()
        windows = {
            "minute": now - 60,
            "hour": now - 3600,
            "day": now - 86400,
        }
        result: Dict[str, Any] = {}
        for label, since in windows.items():
            async with self.conn.execute(
                """
                SELECT COUNT(*) AS cnt, MIN(created_at) AS oldest
                FROM request_logs
                WHERE api_id = ? AND outcome = 'success' AND created_at >= ?
                """,
                (api_id, since),
            ) as cur:
                row = await cur.fetchone()
                result[f"{label}_used"] = int(row["cnt"]) if row else 0
                result[f"{label}_oldest"] = float(row["oldest"]) if (row and row["oldest"]) else None
        return result

    async def get_recent_logs(self, api_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT * FROM request_logs
            WHERE api_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (api_id, limit),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_global_stats(self) -> Dict[str, Any]:
        await self.auto_unfreeze_expired_apis()
        now = time.time()
        apis = await self.list_apis()
        active_apis = sum(1 for a in apis if a["status"] == "active")
        frozen_apis = sum(1 for a in apis if a["status"] == "frozen")
        disabled_apis = sum(1 for a in apis if a["status"] == "disabled")
        dedicated_ports = [a["dedicated_port"] for a in apis if a.get("dedicated_port")]

        async with self.conn.execute(
            "SELECT COUNT(*) AS c FROM request_logs WHERE outcome = 'success' AND created_at >= ?",
            (now - 3600,),
        ) as cur:
            req_last_hour = int((await cur.fetchone())["c"])

        async with self.conn.execute(
            "SELECT COUNT(*) AS c FROM request_logs WHERE outcome = 'success' AND created_at >= ?",
            (now - 86400,),
        ) as cur:
            req_last_day = int((await cur.fetchone())["c"])

        async with self.conn.execute(
            "SELECT COUNT(*) AS c FROM request_logs WHERE outcome = 'success'"
        ) as cur:
            req_all_time = int((await cur.fetchone())["c"])

        cookies_summary: Dict[str, Dict[str, int]] = {}
        for prov in VALID_COOKIE_PROVIDERS:
            c_list = await self.list_cookies(prov)
            cookies_summary[prov] = {
                "total": len(c_list),
                "enabled": sum(1 for c in c_list if c["is_enabled"]),
                "healthy": sum(1 for c in c_list if c["is_enabled"] and c["status"] == "healthy"),
                "exhausted": sum(
                    1 for c in c_list if c["is_enabled"] and c["status"] == "exhausted" and c["exhausted_until"] > now
                ),
                "broken": sum(1 for c in c_list if c["status"] in ("expired", "error")),
                "unknown": sum(1 for c in c_list if c["status"] == "unknown"),
            }

        return {
            "total_apis": len(apis),
            "active_apis": active_apis,
            "frozen_apis": frozen_apis,
            "disabled_apis": disabled_apis,
            "dedicated_ports": dedicated_ports,
            "requests_last_hour": req_last_hour,
            "requests_last_day": req_last_day,
            "requests_all_time": req_all_time,
            "cookies": cookies_summary,
        }

    # ------------------------------------------------------------------
    # Cookie Metadata Management
    # ------------------------------------------------------------------
    async def upsert_cookie(
        self,
        provider: str,
        filename: str,
        display_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = time.time()
        clean_name = (display_name or "").strip()[:64]
        await self.conn.execute(
            """
            INSERT INTO cookies (provider, filename, display_name, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(provider, filename) DO NOTHING
            """,
            (provider, filename, clean_name, now),
        )
        if display_name is not None:
            await self.conn.execute(
                "UPDATE cookies SET display_name = ? WHERE provider = ? AND filename = ?",
                (clean_name, provider, filename),
            )
        await self.conn.commit()
        cookie = await self.get_cookie(provider, filename)
        assert cookie is not None
        return cookie

    async def rename_cookie(self, provider: str, filename: str, display_name: str) -> Optional[Dict[str, Any]]:
        clean = display_name.strip()[:64]
        await self.conn.execute(
            "UPDATE cookies SET display_name = ? WHERE provider = ? AND filename = ?",
            (clean, provider, filename),
        )
        await self.conn.commit()
        return await self.get_cookie(provider, filename)

    async def rename_cookie_by_id(self, cookie_id: int, display_name: str) -> Optional[Dict[str, Any]]:
        clean = display_name.strip()[:64]
        await self.conn.execute(
            "UPDATE cookies SET display_name = ? WHERE id = ?",
            (clean, cookie_id),
        )
        await self.conn.commit()
        return await self.get_cookie_by_id(cookie_id)

    async def get_cookie(self, provider: str, filename: str) -> Optional[Dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM cookies WHERE provider = ? AND filename = ?",
            (provider, filename),
        ) as cur:
            return self._row_to_cookie(await cur.fetchone())

    async def get_cookie_by_id(self, cookie_id: int) -> Optional[Dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM cookies WHERE id = ?", (cookie_id,)) as cur:
            return self._row_to_cookie(await cur.fetchone())

    @staticmethod
    def _cookie_natural_sort_key(cookie: Dict[str, Any]) -> Tuple[str, int, str]:
        fname = cookie.get("filename", "")
        m = re.search(r"(\d+)", fname)
        num = int(m.group(1)) if m else 10**9
        return (cookie.get("provider", ""), num, fname.lower())

    async def list_cookies(self, provider: Optional[str] = None) -> List[Dict[str, Any]]:
        now = time.time()
        async with self._write_lock:
            await self.conn.execute(
                """
                UPDATE cookies
                SET status = 'healthy', exhausted_until = 0
                WHERE status = 'exhausted' AND exhausted_until > 0 AND exhausted_until <= ?
                """,
                (now,),
            )
            await self.conn.commit()

        if provider:
            query = "SELECT * FROM cookies WHERE provider = ?"
            params: Tuple[Any, ...] = (provider,)
        else:
            query = "SELECT * FROM cookies"
            params = ()
        async with self.conn.execute(query, params) as cur:
            items = [self._row_to_cookie(r) for r in await cur.fetchall() if r is not None]
        items.sort(key=self._cookie_natural_sort_key)
        return items

    async def prune_old_request_logs(self, retention_days: int = 30) -> int:
        cutoff = time.time() - (max(1, retention_days) * 86400)
        cur = await self.conn.execute("DELETE FROM request_logs WHERE created_at < ?", (cutoff,))
        await self.conn.commit()
        return cur.rowcount

    async def delete_cookie_record(self, provider: str, filename: str) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM cookies WHERE provider = ? AND filename = ?",
            (provider, filename),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def set_cookie_enabled(self, provider: str, filename: str, enabled: bool) -> Optional[Dict[str, Any]]:
        await self.conn.execute(
            "UPDATE cookies SET is_enabled = ? WHERE provider = ? AND filename = ?",
            (1 if enabled else 0, provider, filename),
        )
        await self.conn.commit()
        return await self.get_cookie(provider, filename)

    async def mark_cookie_exhausted(
        self,
        provider: str,
        filename: str,
        cooldown_seconds: int,
        error_message: str = "Rate limit reached",
    ) -> None:
        until = time.time() + cooldown_seconds
        async with self._write_lock:
            await self.conn.execute(
                """
                UPDATE cookies
                SET status = 'exhausted', exhausted_until = ?, last_error = ?, last_used_at = ?
                WHERE provider = ? AND filename = ?
                """,
                (until, error_message[:300], time.time(), provider, filename),
            )
            await self.conn.commit()

    async def clear_cookie_cooldown(self, provider: str, filename: str) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                UPDATE cookies
                SET status = 'healthy', exhausted_until = 0, last_error = ''
                WHERE provider = ? AND filename = ?
                """,
                (provider, filename),
            )
            await self.conn.commit()

    async def update_cookie_health(
        self,
        provider: str,
        filename: str,
        status: str,
        latency_ms: Optional[int] = None,
        response_preview: str = "",
        error_message: str = "",
        exhausted_until: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        now = time.time()
        async with self._write_lock:
            await self.conn.execute(
                """
                UPDATE cookies
                SET status = ?,
                    exhausted_until = ?,
                    last_checked_at = ?,
                    last_check_latency_ms = ?,
                    last_response_preview = ?,
                    last_error = ?
                WHERE provider = ? AND filename = ?
                """,
                (
                    status,
                    exhausted_until,
                    now,
                    latency_ms,
                    response_preview[:160],
                    error_message[:300],
                    provider,
                    filename,
                ),
            )
            await self.conn.commit()
        return await self.get_cookie(provider, filename)

    async def record_cookie_usage(
        self,
        provider: str,
        filename: str,
        success: bool,
        error_message: str = "",
        mark_status: Optional[str] = None,
    ) -> None:
        now = time.time()
        async with self._write_lock:
            if success:
                await self.conn.execute(
                    """
                    UPDATE cookies
                    SET total_requests = total_requests + 1,
                        success_requests = success_requests + 1,
                        status = 'healthy',
                        exhausted_until = 0,
                        last_error = '',
                        last_used_at = ?
                    WHERE provider = ? AND filename = ?
                    """,
                    (now, provider, filename),
                )
            else:
                if mark_status:
                    await self.conn.execute(
                        """
                        UPDATE cookies
                        SET total_requests = total_requests + 1,
                            error_count = error_count + 1,
                            status = ?,
                            last_error = ?,
                            last_used_at = ?
                        WHERE provider = ? AND filename = ?
                        """,
                        (mark_status, error_message[:300], now, provider, filename),
                    )
                else:
                    await self.conn.execute(
                        """
                        UPDATE cookies
                        SET total_requests = total_requests + 1,
                            error_count = error_count + 1,
                            last_error = ?,
                            last_used_at = ?
                        WHERE provider = ? AND filename = ?
                        """,
                        (error_message[:300], now, provider, filename),
                    )
            await self.conn.commit()

    async def prune_missing_cookies(self, provider: str, existing_filenames: Set[str]) -> int:
        rows = await self.list_cookies(provider)
        removed = 0
        for r in rows:
            if r["filename"] not in existing_filenames:
                await self.delete_cookie_record(provider, r["filename"])
                removed += 1
        return removed
