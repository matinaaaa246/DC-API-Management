# AGENTS.md — Instructions for AI Agents Working on DC API Management

> Any AI coding agent (Antigravity, Claude Code, Cursor, Codex, Aider, Windsurf, etc.) handed this repository **MUST read this file and `DEPLOY_AND_SECURITY_RUNBOOK.md`** before making changes or deploying to the server.

## 1. Project Overview
**DC API Management** is a unified FastAPI + Persian Telegram Bot platform automating three web AI providers using isolated Playwright browser contexts:
- `COOKIES1/` → **Claude** (`claude.ai`)
- `COOKIES2/` → **DeepSeek** (`chat.deepseek.com` — requires `userToken` from `Local Storage` + `Cookies`)
- `COOKIES3/` → **Gemini** (`gemini.google.com`)

Key architecture modules:
- `app/browser_pool.py` — `SharedBrowserPool` (`4` shared Chromium processes × `10` isolated contexts = **40 concurrent requests**, auto-recycling every 80 requests, idle shutdown after 180s, optional SOCKS5 proxy via `BROWSER_PROXY_URL`).
- `app/cookie_shield.py` — **CookieShield** session integrity & anti-expiration protection layer (atomic merge + validated saves, Last-Known-Good backups + auto-restore, strike-based quarantine, LRU pacing + soft hourly budget, zero-quota keep-alive).
- `app/cookie_manager.py` — Disk sync, Chrome F12 DevTools TSV / hybrid `userToken` / JSON parsers, custom display names, mtime-validated cache, LRU candidate selection.
- `app/providers/` — `base.py`, `claude_provider.py`, `deepseek_provider.py`, `gemini_provider.py`, `registry.py`.
- `app/api_gateway.py` & `app/rate_limiter.py` — Dynamic FastAPI routes (`/api/{slug}/ask`, `/api/{slug}/v1/chat/completions`, dedicated ports) with atomic `QuotaReservation.commit_log(...)`.
- `app/bot/` — Telegram controller with PIN login gate (default PIN `Dcodeadmin`).

## 2. Production Server (`my-server`)
- **SSH Alias:** `my-server` (configured in `~/.ssh/config`, AWS Ubuntu 24.04, user `ubuntu`, IP `13.48.130.58`).
- **Remote Directory:** `/opt/dc-api-management`
- **Systemd Services:**
  1. `dc-api.service` — Main FastAPI (`:8000`) + Telegram Bot + CookieShield keep-alive.
  2. `warp-svc` — Cloudflare WARP daemon running in **safe SOCKS5 proxy mode** (`127.0.0.1:40000`).
  3. `warp-rotator.service` — Idle-aware random WARP rotator (`/usr/local/bin/warp-rotator.sh`, rotates every 8–15 minutes ONLY when `active_contexts == 0`).

## 3. Mandatory Rules & Invariants (DO NOT BREAK)
1. **NEVER enable full-tunnel WARP (`warp-cli mode warp`) on the VPS!** Always keep `warp-cli mode proxy` on `127.0.0.1:40000` and set `BROWSER_PROXY_URL=socks5://127.0.0.1:40000` in `.env` so SSH (`22`) and FastAPI (`8000`) remain 100% reachable.
2. **NEVER call `await context.storage_state(path=str(cookie_path))` directly in providers!** Always go through `await self.persist_refreshed_state(cookie_path, context, storage_state)` so `CookieShield` merges, validates critical auth tokens (`sessionKey`, `userToken`, `__Secure-1PSID`), backs up to `data/cookie_backups/`, and writes atomically via `os.replace()`.
3. **NEVER permanently mark a cookie `expired` or `error` on a single transient network/proxy hiccup!** Keep `CookieShield` strike-based quarantine (`COOKIE_EXPIRED_STRIKES_THRESHOLD=2`, transient backoff cooldown) intact.
4. **NEVER overwrite production `COOKIES1/`, `COOKIES2/`, `COOKIES3/`, `data/`, or `.env` blindly during code deployments** unless explicitly requested by the user.
5. **NEVER run both local Windows `main.py` and remote `dc-api.service` simultaneously** with the same `TELEGRAM_BOT_TOKEN` (causes Telegram `Conflict: terminated by other getUpdates request`).
6. **Always pass LF (`\n`) line endings** when uploading `.sh` scripts from Windows to Linux (`my-server`).
7. **Always run unit tests before deploying:**
   ```bash
   PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 .venv/Scripts/python.exe -m unittest -v tests/test_core.py
   ```
   (On Linux server: `.venv/bin/python -m unittest -v tests/test_core.py`).

## 4. Quick Server Setup & Deployment
For step-by-step commands to connect, deploy code, provision a fresh server, configure Cloudflare WARP + idle-aware rotator, and verify health, follow **`DEPLOY_AND_SECURITY_RUNBOOK.md`** and **`scripts/setup_server.sh`**.
