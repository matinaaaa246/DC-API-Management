import os
from pathlib import Path
from typing import List
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _parse_bool(value: str | None, default: bool = True) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _parse_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _parse_admin_ids(value: str | None) -> List[int]:
    if not value:
        return []
    result: List[int] = []
    for part in value.split(","):
        part = part.strip()
        if part and part.lstrip("-").isdigit():
            result.append(int(part))
    return result


def _resolve_path(raw: str | None, default_path: Path) -> Path:
    if not raw or not raw.strip():
        return default_path
    p = Path(raw.strip())
    return p if p.is_absolute() else (BASE_DIR / p)


class Settings:
    def __init__(self) -> None:
        self.BASE_DIR: Path = BASE_DIR
        self.COOKIES1_DIR: Path = _resolve_path(os.getenv("COOKIES1_DIR"), BASE_DIR / "COOKIES1")
        self.COOKIES2_DIR: Path = _resolve_path(os.getenv("COOKIES2_DIR"), BASE_DIR / "COOKIES2")
        self.COOKIES3_DIR: Path = _resolve_path(os.getenv("COOKIES3_DIR"), BASE_DIR / "COOKIES3")
        self.DATA_DIR: Path = BASE_DIR / "data"
        self.DATABASE_PATH: Path = _resolve_path(os.getenv("DATABASE_PATH"), self.DATA_DIR / "dc_api_manager.db")

        # Telegram Bot & PIN Auth
        self.TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.BOT_PIN: str = os.getenv("BOT_PIN", "Dcodeadmin").strip() or "Dcodeadmin"
        self.ADMIN_IDS: List[int] = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))

        # Main FastAPI Gateway
        self.API_HOST: str = os.getenv("API_HOST", "0.0.0.0").strip()
        self.API_PORT: int = _parse_int(os.getenv("API_PORT"), 8000)
        self.PUBLIC_BASE_URL: str = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")

        # Browser & Provider Settings (Scalable Low-RAM Pooled Architecture — tuned for 40+ concurrent requests)
        self.CLAUDE_HEADLESS: bool = _parse_bool(os.getenv("CLAUDE_HEADLESS"), True)
        self.DEEPSEEK_HEADLESS: bool = _parse_bool(os.getenv("DEEPSEEK_HEADLESS"), True)
        self.GEMINI_HEADLESS: bool = _parse_bool(os.getenv("GEMINI_HEADLESS"), True)

        # Shared Browser Pool: e.g., 4 Chromium processes x 10 isolated contexts = 40 simultaneous requests!
        self.BROWSER_POOL_SIZE: int = max(1, _parse_int(os.getenv("BROWSER_POOL_SIZE"), 4))
        self.MAX_CONTEXTS_PER_BROWSER: int = max(1, _parse_int(os.getenv("MAX_CONTEXTS_PER_BROWSER"), 10))
        self.MAX_CONCURRENT_REQUESTS: int = max(
            1,
            _parse_int(
                os.getenv("MAX_CONCURRENT_REQUESTS"),
                self.BROWSER_POOL_SIZE * self.MAX_CONTEXTS_PER_BROWSER,
            ),
        )
        self.MAX_TOTAL_BROWSERS: int = self.BROWSER_POOL_SIZE
        self.CLAUDE_MAX_CONCURRENCY: int = max(1, _parse_int(os.getenv("CLAUDE_MAX_CONCURRENCY"), 20))
        self.DEEPSEEK_MAX_CONCURRENCY: int = max(1, _parse_int(os.getenv("DEEPSEEK_MAX_CONCURRENCY"), 20))
        self.GEMINI_MAX_CONCURRENCY: int = max(1, _parse_int(os.getenv("GEMINI_MAX_CONCURRENCY"), 20))
        self.QUEUE_WAIT_TIMEOUT_SECONDS: int = max(15, _parse_int(os.getenv("QUEUE_WAIT_TIMEOUT_SECONDS"), 120))

        # Low-RAM Chromium & Recycling tuning
        self.LOW_RAM_MODE: bool = _parse_bool(os.getenv("LOW_RAM_MODE"), True)
        self.BROWSER_PROXY_URL: str = os.getenv("BROWSER_PROXY_URL", "").strip()
        self.BROWSER_JS_MAX_HEAP_MB: int = max(192, _parse_int(os.getenv("BROWSER_JS_MAX_HEAP_MB"), 512))
        self.BROWSER_VIEWPORT_WIDTH: int = max(640, _parse_int(os.getenv("BROWSER_VIEWPORT_WIDTH"), 800))
        self.BROWSER_VIEWPORT_HEIGHT: int = max(480, _parse_int(os.getenv("BROWSER_VIEWPORT_HEIGHT"), 600))
        self.BLOCK_STYLESHEETS: bool = _parse_bool(os.getenv("BLOCK_STYLESHEETS"), False)
        self.BROWSER_MAX_REQUESTS_PER_PROCESS: int = max(
            10, _parse_int(os.getenv("BROWSER_MAX_REQUESTS_PER_PROCESS"), 80)
        )
        self.BROWSER_IDLE_SHUTDOWN_SECONDS: int = max(
            0, _parse_int(os.getenv("BROWSER_IDLE_SHUTDOWN_SECONDS"), 180)
        )
        self.COOKIE_SYNC_TTL_SECONDS: int = max(1, _parse_int(os.getenv("COOKIE_SYNC_TTL_SECONDS"), 15))

        self.CLAUDE_TIMEOUT_SECONDS: int = max(30, _parse_int(os.getenv("CLAUDE_TIMEOUT_SECONDS"), 120))
        self.DEEPSEEK_TIMEOUT_SECONDS: int = max(30, _parse_int(os.getenv("DEEPSEEK_TIMEOUT_SECONDS"), 300))
        self.GEMINI_TIMEOUT_SECONDS: int = max(30, _parse_int(os.getenv("GEMINI_TIMEOUT_SECONDS"), 120))

        self.CLAUDE_COOLDOWN_SECONDS: int = max(60, _parse_int(os.getenv("CLAUDE_COOLDOWN_SECONDS"), 18000))
        self.DEEPSEEK_COOLDOWN_SECONDS: int = max(60, _parse_int(os.getenv("DEEPSEEK_COOLDOWN_SECONDS"), 3600))
        self.GEMINI_COOLDOWN_SECONDS: int = max(60, _parse_int(os.getenv("GEMINI_COOLDOWN_SECONDS"), 3600))
        self.MAX_COOKIE_FAILOVER_RETRIES: int = max(1, _parse_int(os.getenv("MAX_COOKIE_FAILOVER_RETRIES"), 3))

        # CookieShield (Anti-Corruption, Quarantine, Pacing & Zero-Quota Session Keep-Alive)
        self.COOKIE_EXPIRED_STRIKES_THRESHOLD: int = max(1, _parse_int(os.getenv("COOKIE_EXPIRED_STRIKES_THRESHOLD"), 2))
        self.COOKIE_EXPIRED_GRACE_SECONDS: int = max(30, _parse_int(os.getenv("COOKIE_EXPIRED_GRACE_SECONDS"), 120))
        self.COOKIE_TRANSIENT_COOLDOWN_SECONDS: int = max(15, _parse_int(os.getenv("COOKIE_TRANSIENT_COOLDOWN_SECONDS"), 90))
        self.COOKIE_MIN_INTERVAL_SECONDS: int = max(0, _parse_int(os.getenv("COOKIE_MIN_INTERVAL_SECONDS"), 3))
        self.COOKIE_MAX_REQUESTS_PER_HOUR: int = max(0, _parse_int(os.getenv("COOKIE_MAX_REQUESTS_PER_HOUR"), 40))
        self.COOKIE_SOFT_COOLDOWN_SECONDS: int = max(60, _parse_int(os.getenv("COOKIE_SOFT_COOLDOWN_SECONDS"), 300))
        self.COOKIE_KEEPALIVE_ENABLED: bool = _parse_bool(os.getenv("COOKIE_KEEPALIVE_ENABLED"), True)
        self.COOKIE_KEEPALIVE_INTERVAL_SECONDS: int = max(600, _parse_int(os.getenv("COOKIE_KEEPALIVE_INTERVAL_SECONDS"), 10800))
        self.COOKIE_KEEPALIVE_STALE_SECONDS: int = max(600, _parse_int(os.getenv("COOKIE_KEEPALIVE_STALE_SECONDS"), 9000))

        # Cookie Health Check
        self.HEALTH_CHECK_PROMPT: str = os.getenv("HEALTH_CHECK_PROMPT", "hi").strip() or "hi"
        self.HEALTH_CHECK_TIMEOUT_SECONDS: int = max(30, _parse_int(os.getenv("HEALTH_CHECK_TIMEOUT_SECONDS"), 90))

        # Logging
        self.LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

    PROVIDER_LABELS = {
        "claude": "Claude (COOKIES1)",
        "deepseek": "DeepSeek (COOKIES2)",
        "gemini": "Gemini (COOKIES3)",
        "all": "همه سرویس‌ها (Claude + DeepSeek + Gemini)",
        "both": "همه سرویس‌ها (Claude + DeepSeek + Gemini)",
    }

    COOKIE_FOLDER_NAMES = {
        "claude": "COOKIES1",
        "deepseek": "COOKIES2",
        "gemini": "COOKIES3",
    }

    def get_cookie_dir(self, provider: str) -> Path:
        if provider == "claude":
            return self.COOKIES1_DIR
        if provider == "deepseek":
            return self.COOKIES2_DIR
        if provider == "gemini":
            return self.COOKIES3_DIR
        raise ValueError(f"Unknown provider: {provider}")

    def ensure_directories(self) -> None:
        self.COOKIES1_DIR.mkdir(parents=True, exist_ok=True)
        self.COOKIES2_DIR.mkdir(parents=True, exist_ok=True)
        self.COOKIES3_DIR.mkdir(parents=True, exist_ok=True)
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)

    def effective_base_url(self, db_override: str | None = None) -> str:
        if db_override and db_override.strip():
            return db_override.strip().rstrip("/")
        if self.PUBLIC_BASE_URL:
            return self.PUBLIC_BASE_URL
        host = "127.0.0.1" if self.API_HOST in ("0.0.0.0", "::", "") else self.API_HOST
        return f"http://{host}:{self.API_PORT}"


settings = Settings()
