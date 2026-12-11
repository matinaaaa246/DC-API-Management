import ctypes
import os
import sys
import time
from pathlib import Path
from typing import Optional

from app.api_gateway import DynamicServerManager, build_main_app
from app.config import settings
from app.cookie_manager import CookieManager
from app.cookie_shield import CookieShield
from app.database import Database
from app.health_checker import HealthChecker
from app.providers.registry import ProviderRegistry
from app.rate_limiter import QuotaGuard


def get_process_ram_mb() -> Optional[float]:
    """Return current Python process resident memory (RSS / WorkingSet) in MB without heavy dependencies."""
    try:
        if sys.platform == "win32":
            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            get_proc = ctypes.windll.kernel32.GetCurrentProcess
            get_proc.restype = ctypes.c_void_p
            get_mem = ctypes.windll.psapi.GetProcessMemoryInfo
            get_mem.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
            get_mem.restype = ctypes.c_int
            handle = get_proc()
            if get_mem(handle, ctypes.byref(counters), counters.cb):
                return round(counters.WorkingSetSize / (1024 * 1024), 1)
        elif os.path.exists("/proc/self/status"):
            with open("/proc/self/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        kb = int(line.split()[1])
                        return round(kb / 1024.0, 1)
    except Exception:
        pass
    return None


class AppRuntime:
    """Shared runtime wiring DB, Cookies (COOKIES1, COOKIES2 & COOKIES3), Providers, QuotaGuard, HealthChecker, and FastAPI."""

    def __init__(self, db_path: Optional[Path] = None):
        settings.ensure_directories()
        self.started_at = time.time()
        resolved_db = Path(db_path or settings.DATABASE_PATH)
        self.db = Database(resolved_db)
        self.cookie_shield = CookieShield(backup_root=resolved_db.parent / "cookie_backups")
        self.cookie_manager = CookieManager(self.db, shield=self.cookie_shield)
        self.providers = ProviderRegistry(self.db, self.cookie_manager)
        self.quota_guard = QuotaGuard(self.db)
        self.health_checker = HealthChecker(self.db, self.cookie_manager, self.providers)
        self.server_manager = DynamicServerManager(self)
        self.main_app = build_main_app(self)

    async def startup(self, start_dedicated_servers: bool = True) -> None:
        await self.db.connect()
        await self.db.prune_old_request_logs(retention_days=30)
        await self.cookie_manager.sync_all()
        await self.providers.browser_pool.start()
        if start_dedicated_servers:
            await self.cookie_shield.start_keepalive(self)
            await self.server_manager.start_all_from_db()

    async def shutdown(self) -> None:
        await self.cookie_shield.stop_keepalive()
        await self.server_manager.stop_all()
        await self.providers.browser_pool.shutdown()
        await self.db.close()

    async def get_base_url(self) -> str:
        db_url = await self.db.get_setting("public_base_url")
        return settings.effective_base_url(db_url)

    @staticmethod
    def get_ram_mb() -> Optional[float]:
        return get_process_ram_mb()
