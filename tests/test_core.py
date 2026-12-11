import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from app.bot import formatters as fmt
from app.bot import keyboards as kb
from app.bot.telegram_bot import TelegramController, normalize_digits
from app.config import settings
from app.cookie_manager import CookieValidationError, parse_and_normalize_cookie_input
from app.cookie_shield import has_critical_auth, is_transient_error, merge_and_validate_state
from app.providers.base import (
    CookieExpiredError,
    ProviderError,
    ResourceExhaustedError,
    build_low_ram_browser_args,
    should_block_request,
)
from app.runtime import AppRuntime, get_process_ram_mb


SAMPLE_COOKIE_ARRAY = json.dumps(
    [
        {
            "name": "sessionKey",
            "value": "sk-ant-test-123",
            "domain": ".claude.ai",
            "path": "/",
            "expirationDate": 1999999999,
            "httpOnly": True,
            "secure": True,
            "sameSite": "no_restriction",
        }
    ]
)

SAMPLE_STORAGE_STATE = json.dumps(
    {
        "cookies": [
            {
                "name": "ds_token",
                "value": "ds-test-456",
                "domain": ".deepseek.com",
                "path": "/",
                "expires": 1999999999,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        "origins": [],
    }
)

SAMPLE_DEVTOOLS_GEMINI = """__Secure-1PSID\tg.a000test1\t.google.com\t/\t2027-12-16T23:31:27.590Z\t167\t✓\t✓\t\t\t\tHigh\t
__Secure-1PSIDTS\tsidts-test2\t.google.com\t/\t2027-11-27T00:23:16.209Z\t94\t✓\t✓\t\t\t\tHigh\t
SID\tg.a000test3\t.google.com\t/\t2027-12-16T23:31:27.590Z\t156\t\t\t\t\t\tHigh\t
OSID\tg.a000osid\tgemini.google.com\t/\t2028-01-01T00:22:14.817Z\t157\t✓\t✓\t\t\t\tMedium\t"""


class CoreSystemTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        base = Path(self._tmpdir.name)
        self._orig_c1 = settings.COOKIES1_DIR
        self._orig_c2 = settings.COOKIES2_DIR
        self._orig_c3 = settings.COOKIES3_DIR
        self._orig_min_gap = settings.COOKIE_MIN_INTERVAL_SECONDS
        settings.COOKIES1_DIR = base / "COOKIES1"
        settings.COOKIES2_DIR = base / "COOKIES2"
        settings.COOKIES3_DIR = base / "COOKIES3"
        settings.COOKIE_MIN_INTERVAL_SECONDS = 0
        settings.COOKIES1_DIR.mkdir(parents=True, exist_ok=True)
        settings.COOKIES2_DIR.mkdir(parents=True, exist_ok=True)
        settings.COOKIES3_DIR.mkdir(parents=True, exist_ok=True)

        self.runtime = AppRuntime(db_path=base / "test.db")
        await self.runtime.startup(start_dedicated_servers=False)

    async def asyncTearDown(self) -> None:
        await self.runtime.shutdown()
        settings.COOKIES1_DIR = self._orig_c1
        settings.COOKIES2_DIR = self._orig_c2
        settings.COOKIES3_DIR = self._orig_c3
        settings.COOKIE_MIN_INTERVAL_SECONDS = self._orig_min_gap
        self._tmpdir.cleanup()

    async def test_cookie_parsers_naming_and_delete(self) -> None:
        # 1. JSON array normalization
        state, meta = parse_and_normalize_cookie_input(SAMPLE_COOKIE_ARRAY, provider="claude")
        self.assertEqual(state["cookies"][0]["sameSite"], "None")
        self.assertEqual(state["cookies"][0]["expires"], 1999999999.0)
        self.assertTrue(meta["has_session_key"])

        # 2. Chrome DevTools F12 TSV parsing for Gemini
        g_state, g_meta = parse_and_normalize_cookie_input(SAMPLE_DEVTOOLS_GEMINI, provider="gemini")
        self.assertEqual(g_meta["source_format"], "devtools_f12")
        self.assertEqual(g_meta["cookie_count"], 4)
        self.assertTrue(g_meta["has_gemini_psid"])
        # Non-secure SID must default to Lax, not None
        sid_cookie = next(c for c in g_state["cookies"] if c["name"] == "SID")
        self.assertEqual(sid_cookie["sameSite"], "Lax")

        # 3. Bare Claude sessionKey + DeepSeek userToken localStorage
        c_bare, _ = parse_and_normalize_cookie_input("sk-ant-sid01-barevalue", provider="claude")
        self.assertEqual(c_bare["cookies"][0]["name"], "sessionKey")
        ds_kv, _ = parse_and_normalize_cookie_input("ds_session_id=abc\nuserToken=tok123", provider="deepseek")
        self.assertEqual(len(ds_kv["origins"]), 1)
        self.assertEqual(ds_kv["origins"][0]["localStorage"][0]["name"], "userToken")

        with self.assertRaises(CookieValidationError):
            parse_and_normalize_cookie_input("{invalid json")

        # 4. Add with custom display_name across COOKIES1, COOKIES2, COOKIES3 + rename
        rec1, _ = await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY, display_name="کلاد اصلی")
        rec2, _ = await self.runtime.cookie_manager.add_cookie("deepseek", SAMPLE_STORAGE_STATE, display_name="دیپ سیک ۱")
        rec3, _ = await self.runtime.cookie_manager.add_cookie("gemini", SAMPLE_DEVTOOLS_GEMINI, display_name="جمنای متین")

        self.assertTrue((settings.COOKIES1_DIR / rec1["filename"]).exists())
        self.assertTrue((settings.COOKIES2_DIR / rec2["filename"]).exists())
        self.assertTrue((settings.COOKIES3_DIR / rec3["filename"]).exists())
        self.assertEqual(rec3["display_name"], "جمنای متین")

        renamed = await self.runtime.db.rename_cookie_by_id(rec3["id"], "جمنای ۲")
        self.assertEqual(renamed["display_name"], "جمنای ۲")

        deleted = await self.runtime.cookie_manager.delete_cookie("claude", rec1["filename"])
        self.assertTrue(deleted)
        self.assertFalse((settings.COOKIES1_DIR / rec1["filename"]).exists())

    async def test_pin_authentication_flow(self) -> None:
        # Default PIN is Dcodeadmin
        pin = await self.runtime.db.get_bot_pin(settings.BOT_PIN)
        self.assertEqual(pin, "Dcodeadmin")
        self.assertFalse(await self.runtime.db.is_user_authorized(1001))

        await self.runtime.db.authorize_user(1001, username="matin", full_name="Matin")
        await self.runtime.db.authorize_user(1002, username="guest", full_name="Guest")
        self.assertTrue(await self.runtime.db.is_user_authorized(1001))
        self.assertEqual(len(await self.runtime.db.list_authorized_users()), 2)

        removed = await self.runtime.db.revoke_other_users(1001)
        self.assertEqual(removed, 1)
        self.assertFalse(await self.runtime.db.is_user_authorized(1002))
        self.assertTrue(await self.runtime.db.is_user_authorized(1001))

        await self.runtime.db.set_bot_pin("NewSecret99")
        self.assertEqual(await self.runtime.db.get_bot_pin(settings.BOT_PIN), "NewSecret99")

    async def test_api_limits_freeze_disable_and_all_three_providers(self) -> None:
        await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY)
        await self.runtime.cookie_manager.add_cookie("deepseek", SAMPLE_STORAGE_STATE)
        await self.runtime.cookie_manager.add_cookie("gemini", SAMPLE_DEVTOOLS_GEMINI)

        self.runtime.providers.get("claude").execute_with_cookie = AsyncMock(return_value="Hello from Claude!")
        self.runtime.providers.get("deepseek").execute_with_cookie = AsyncMock(return_value="Hello from DeepSeek!")
        self.runtime.providers.get("gemini").execute_with_cookie = AsyncMock(return_value="Hello from Gemini!")

        api_c = await self.runtime.db.create_api(
            name="Claude Client", provider="claude", slug="client-c", total_limit=2, hourly_limit=2, require_auth=True
        )
        await self.runtime.db.create_api(
            name="Pooya DeepSeek", provider="deepseek", slug="pooya", total_limit=100, hourly_limit=10, require_auth=False
        )
        api_g = await self.runtime.db.create_api(
            name="Gemini Pro", provider="gemini", slug="gem1", total_limit=50, hourly_limit=10, require_auth=True
        )

        transport = httpx.ASGITransport(app=self.runtime.main_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.get("/health")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["apis"]["total"], 3)
            self.assertIn("COOKIES3_gemini", r.json()["cookies"])

            # Gemini dedicated route + OpenAI route
            g_headers = {"Authorization": f"Bearer {api_g['api_key']}"}
            rg = await client.post("/api/gemini/gem1", json={"prompt": "hi"}, headers=g_headers)
            self.assertEqual(rg.status_code, 200)
            self.assertEqual(rg.json()["provider"], "gemini")
            self.assertEqual(rg.json()["response"], "Hello from Gemini!")

            # Missing auth -> 401
            self.assertEqual((await client.post("/api/client-c/ask", json={"prompt": "hi"})).status_code, 401)

            headers = {"Authorization": f"Bearer {api_c['api_key']}"}
            self.assertEqual((await client.post("/api/client-c/ask", json={"prompt": "1"}, headers=headers)).status_code, 200)
            self.assertEqual((await client.post("/api/client-c/ask", json={"prompt": "2"}, headers=headers)).status_code, 200)

            # Exceeds total_limit=2 -> 429
            r3 = await client.post("/api/client-c/ask", json={"prompt": "3"}, headers=headers)
            self.assertEqual(r3.status_code, 429)
            self.assertEqual(r3.json()["error"], "total_limit_exceeded")

            # Increase limits live -> works again
            await self.runtime.db.adjust_api_limit(api_c["id"], "total_limit", delta=5)
            await self.runtime.db.adjust_api_limit(api_c["id"], "hourly_limit", delta=5)
            self.assertEqual((await client.post("/api/client-c/ask", json={"prompt": "4"}, headers=headers)).status_code, 200)

            # Freeze -> 423, auto-unfreeze -> 200, disable -> 403
            await self.runtime.db.freeze_api(api_c["id"], duration_seconds=60)
            self.assertEqual((await client.post("/api/client-c/ask", json={"prompt": "f"}, headers=headers)).status_code, 423)
            await self.runtime.db.update_api(api_c["id"], frozen_until=time.time() - 5)
            self.assertEqual((await client.post("/api/client-c/ask", json={"prompt": "u"}, headers=headers)).status_code, 200)
            await self.runtime.db.set_api_status(api_c["id"], "disabled")
            self.assertEqual((await client.post("/api/client-c/ask", json={"prompt": "d"}, headers=headers)).status_code, 403)

            # DeepSeek route (no auth)
            rds = await client.post("/api/deepseek/pooya", json={"prompt1": "hello", "prompt2": "follow up"})
            self.assertEqual(rds.status_code, 200)
            self.assertEqual(rds.json()["response"], "Hello from DeepSeek!")

            # OpenAI /v1/models & SSE streaming (stream=True) & CORS headers
            rm = await client.get("/api/gemini/gem1/../gem1/v1/models") if False else await client.get("/api/gem1/v1/models", headers=g_headers)
            self.assertEqual(rm.status_code, 200)
            model_ids = [m["id"] for m in rm.json()["data"]]
            self.assertIn("gemini-2.5-flash", model_ids)

            rsse = await client.post(
                "/api/gem1/v1/chat/completions",
                json={"model": "gemini-2.5-flash", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                headers={**g_headers, "Origin": "https://example.com"},
            )
            self.assertEqual(rsse.status_code, 200)
            self.assertIn("text/event-stream", rsse.headers.get("content-type", ""))
            self.assertEqual(rsse.headers.get("access-control-allow-origin"), "*")
            self.assertIn("Hello from Gemini!", rsse.text)
            self.assertIn("[DONE]", rsse.text)

    async def test_natural_sort_scoped_allowlist_and_digits(self) -> None:
        # Natural sort order: cookie_1, cookie_2, cookie_10
        await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY, "cookie_10.json")
        await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY, "cookie_2.json")
        await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY, "cookie_1.json")
        await self.runtime.cookie_manager.add_cookie("gemini", SAMPLE_DEVTOOLS_GEMINI, "cookie_1.json")

        ordered = [c["filename"] for c in await self.runtime.db.list_cookies("claude")]
        self.assertEqual(ordered, ["cookie_1.json", "cookie_2.json", "cookie_10.json"])

        # Provider-scoped allowlist prevents collision between COOKIES1/cookie_1.json and COOKIES3/cookie_1.json
        c_cands = await self.runtime.cookie_manager.get_candidate_cookies("claude", allowed_filenames=["gemini:cookie_1.json"])
        g_cands = await self.runtime.cookie_manager.get_candidate_cookies("gemini", allowed_filenames=["gemini:cookie_1.json"])
        self.assertEqual(len(c_cands), 0)
        self.assertEqual(len(g_cands), 1)

        # Persian & Arabic digit normalization
        self.assertEqual(normalize_digits("۱۲۳۴۵"), "12345")
        self.assertEqual(normalize_digits(" ٦٧٨٩٠ "), "67890")

        # Expired report pagination keeps message strictly under Telegram 4096-char limit even with 50 broken cookies
        fake_expired = [
            {
                "id": i,
                "provider": "claude",
                "filename": f"cookie_{i}.json",
                "display_name": f"اکانت تست {i}",
                "status": "expired",
                "last_checked_at": time.time(),
                "last_error": "کوکی منقضی شده (انتقال به صفحه ورود)",
            }
            for i in range(1, 51)
        ]
        page_text = fmt.format_expired_cookies_report(fake_expired, page=0, page_size=10)
        self.assertLess(len(page_text), 3500)
        self.assertIn("صفحه 1/5", page_text)
        self.assertIn("اکانت تست 1", page_text)

    async def test_low_ram_resource_filter_and_global_browser_cap(self) -> None:
        # Heavy assets & trackers MUST be blocked
        self.assertTrue(should_block_request("https://claude.ai/assets/logo.png", "image"))
        self.assertTrue(should_block_request("https://fonts.gstatic.com/s/roboto/v1.woff2", "font"))
        self.assertTrue(should_block_request("https://www.googletagmanager.com/gtm.js", "script"))
        self.assertTrue(should_block_request("https://api-iam.intercom.io/messenger/web/ping", "xhr"))
        self.assertTrue(should_block_request("https://lh3.googleusercontent.com/a/avatar", "other"))

        # Essential document, API fetch/xhr, SSE, and app scripts MUST stay allowed
        self.assertFalse(should_block_request("https://claude.ai/new", "document"))
        self.assertFalse(should_block_request("https://claude.ai/api/organizations/123/chat_conversations", "fetch"))
        self.assertFalse(should_block_request("https://chat.deepseek.com/api/v0/chat/completion", "xhr"))
        self.assertFalse(should_block_request("https://gemini.google.com/app", "document"))
        self.assertFalse(should_block_request("https://claude.ai/_next/static/chunks/main.js", "script"))
        self.assertFalse(should_block_request("data:image/svg+xml;base64,abc", "image"))

        # Chromium Low-RAM flags present (and renderer-process-limit omitted under multi-context pool)
        args = build_low_ram_browser_args()
        self.assertIn("--blink-settings=imagesEnabled=false", args)
        self.assertNotIn("--renderer-process-limit=1", args)
        self.assertTrue(any(a.startswith("--js-flags=--max-old-space-size=") for a in args))

        # All 3 providers share the exact same global browser semaphore and SharedBrowserPool
        sem = self.runtime.providers.global_browser_semaphore
        pool = self.runtime.providers.browser_pool
        self.assertIs(self.runtime.providers.get("claude").global_semaphore, sem)
        self.assertIs(self.runtime.providers.get("deepseek").global_semaphore, sem)
        self.assertIs(self.runtime.providers.get("gemini").global_semaphore, sem)
        self.assertIs(self.runtime.providers.get("claude").browser_pool, pool)
        self.assertIs(self.runtime.providers.get("deepseek").browser_pool, pool)
        self.assertIs(self.runtime.providers.get("gemini").browser_pool, pool)

        # RAM monitor returns a positive float MB
        ram_mb = get_process_ram_mb()
        self.assertIsNotNone(ram_mb)
        self.assertGreater(ram_mb, 0)

    async def test_40_concurrent_requests_and_browser_pool(self) -> None:
        import asyncio
        from types import SimpleNamespace

        # 1. Stress-test SharedBrowserPool with 40 simultaneous context acquisitions (4 browsers x 10 contexts)
        pool = self.runtime.providers.browser_pool
        launched_count = 0

        async def fake_ensure_pw():
            return SimpleNamespace()

        async def fake_launch(p, headless, args):
            nonlocal launched_count
            launched_count += 1
            return SimpleNamespace(id=launched_count, is_connected=lambda: True, close=AsyncMock())

        pool._ensure_playwright = fake_ensure_pw
        pool._launch_browser = fake_launch

        peak_active = 0
        current_active = 0

        async def use_pool_slot(i: int):
            nonlocal peak_active, current_active
            async with pool.acquire_browser(headless=True, launch_args=[]):
                current_active += 1
                peak_active = max(peak_active, current_active)
                await asyncio.sleep(0.05)
                current_active -= 1

        await asyncio.gather(*(use_pool_slot(i) for i in range(40)))
        self.assertEqual(peak_active, 40)
        self.assertEqual(launched_count, settings.BROWSER_POOL_SIZE)  # Exactly 4 shared Chromium processes for 40 concurrent!
        self.assertEqual(pool.stats()["active_contexts"], 0)

        # 2. Stress-test 40 simultaneous HTTP requests through FastAPI + QuotaGuard + SQLite write lock
        for i in range(1, 21):
            await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY, f"cookie_{i}.json")
            await self.runtime.cookie_manager.add_cookie("gemini", SAMPLE_DEVTOOLS_GEMINI, f"cookie_{i}.json")

        async def fast_mock_exec(cookie_path, storage_state, prompt, **kwargs):
            await asyncio.sleep(0.02)
            return f"ok:{prompt}"

        self.runtime.providers.get("claude").execute_with_cookie = fast_mock_exec
        self.runtime.providers.get("gemini").execute_with_cookie = fast_mock_exec

        api_all = await self.runtime.db.create_api(
            name="Load40",
            provider="all",
            slug="load40",
            total_limit=40,
            hourly_limit=40,
            require_auth=True,
        )
        headers = {"Authorization": f"Bearer {api_all['api_key']}"}
        transport = httpx.ASGITransport(app=self.runtime.main_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async def send_one(idx: int):
                prov = "claude" if idx % 2 == 0 else "gemini"
                return await client.post(
                    "/api/load40/ask",
                    json={"prompt": f"req-{idx}", "provider": prov},
                    headers=headers,
                )

            responses = await asyncio.gather(*(send_one(i) for i in range(40)))
            statuses = [r.status_code for r in responses]
            self.assertEqual(statuses.count(200), 40, f"Expected 40x 200 OK, got: {statuses}")

            # 41st request must be cleanly rate-limited (429) — proving atomic quota under 40x concurrency!
            r41 = await client.post("/api/load40/ask", json={"prompt": "req-41", "provider": "claude"}, headers=headers)
            self.assertEqual(r41.status_code, 429)

        final_api = await self.runtime.db.get_api_by_id(api_all["id"])
        self.assertEqual(final_api["total_requests"], 40)

    async def test_telegram_bot_end_to_end_flows(self) -> None:
        from types import SimpleNamespace

        bot = TelegramController(self.runtime, "123456:FAKE_TOKEN_FOR_E2E")
        user = SimpleNamespace(id=99001, username="tester", full_name="Test Admin")
        ctx = SimpleNamespace(user_data={})

        def make_text_update(txt: str):
            msg = SimpleNamespace(
                text=txt,
                document=None,
                reply_text=AsyncMock(),
                delete=AsyncMock(),
            )
            chat = SimpleNamespace(send_message=AsyncMock())
            return SimpleNamespace(effective_user=user, effective_chat=chat, message=msg, callback_query=None)

        def make_cb_update(cb_data: str):
            q = SimpleNamespace(
                data=cb_data,
                from_user=user,
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock()),
            )
            return SimpleNamespace(effective_user=user, effective_chat=None, message=None, callback_query=q)

        # 1. Unauthorized /start asks for PIN
        u_start = make_text_update("/start")
        await bot.cmd_start(u_start, ctx)
        u_start.message.reply_text.assert_awaited_once()
        self.assertIn("پین", u_start.message.reply_text.call_args.args[0])

        # 2. Wrong PIN rejected
        u_bad = make_text_update("wrongpin")
        await bot.on_text(u_bad, ctx)
        self.assertFalse(await self.runtime.db.is_user_authorized(99001))

        # 3. Default PIN Dcodeadmin unlocks bot
        u_ok = make_text_update("Dcodeadmin")
        await bot.on_text(u_ok, ctx)
        self.assertTrue(await self.runtime.db.is_user_authorized(99001))
        u_ok.effective_chat.send_message.assert_awaited_once()

        # 4. Dashboard inline button displays live RAM MB (not "نامشخص")
        u_dash = make_cb_update("dash:view")
        await bot.on_callback(u_dash, ctx)
        dash_text = u_dash.callback_query.edit_message_text.call_args.kwargs["text"]
        self.assertIn("MB", dash_text)
        self.assertNotIn("رم فعلی (Idle/Core): نامشخص", dash_text)

        # 5. Full API Creation Wizard via Bot callbacks + text (including Persian digits!)
        await bot.on_callback(make_cb_update("api:new"), ctx)
        await bot.on_text(make_text_update("ربات تست"), ctx)
        await bot.on_callback(make_cb_update("wiz:prov:gemini"), ctx)
        await bot.on_callback(make_cb_update("wiz:slug:auto"), ctx)
        await bot.on_callback(make_cb_update("wiz:tot:custom"), ctx)
        await bot.on_text(make_text_update("۱۰۰"), ctx)
        await bot.on_callback(make_cb_update("wiz:hr:10"), ctx)
        await bot.on_callback(make_cb_update("wiz:auth:1"), ctx)
        await bot.on_callback(make_cb_update("wiz:port:none"), ctx)

        apis = await self.runtime.db.list_apis()
        self.assertEqual(len(apis), 1)
        aid = apis[0]["id"]
        self.assertEqual(apis[0]["total_limit"], 100)
        self.assertEqual(apis[0]["hourly_limit"], 10)

        # 6. Edit limits (+50) + Freeze (15m) + Unfreeze
        await bot.on_callback(make_cb_update(f"api:la:{aid}:total_limit:50"), ctx)
        self.assertEqual((await self.runtime.db.get_api_by_id(aid))["total_limit"], 150)

        await bot.on_callback(make_cb_update(f"api:frz:{aid}:900"), ctx)
        self.assertEqual((await self.runtime.db.get_api_by_id(aid))["status"], "frozen")

        await bot.on_callback(make_cb_update(f"api:st:{aid}:active"), ctx)
        self.assertEqual((await self.runtime.db.get_api_by_id(aid))["status"], "active")

        # 7. Add DeepSeek cookie with pure Local Storage TSV userToken + custom name
        await bot.on_callback(make_cb_update("ck:add:deepseek"), ctx)
        await bot.on_text(make_text_update("دیپ توکن تست"), ctx)
        u_ds = make_text_update('userToken\t{"value":"jwt-secret","__version":"0"}')
        await bot.on_text(u_ds, ctx)
        ds_cookies = await self.runtime.db.list_cookies("deepseek")
        self.assertEqual(len(ds_cookies), 1)
        self.assertEqual(ds_cookies[0]["display_name"], "دیپ توکن تست")

        # 8. Expired cookies view callback
        u_exp = make_cb_update("ck:expired:0")
        await bot.on_callback(u_exp, ctx)
        u_exp.callback_query.edit_message_text.assert_awaited_once()

    async def test_health_checker_across_all_three_providers(self) -> None:
        await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY, "c_bad.json")
        await self.runtime.cookie_manager.add_cookie("deepseek", SAMPLE_STORAGE_STATE, "d_lim.json")
        g_ok, _ = await self.runtime.cookie_manager.add_cookie("gemini", SAMPLE_DEVTOOLS_GEMINI, "g_ok.json", display_name="جمنای ۱")

        self.runtime.providers.get("claude").execute_with_cookie = AsyncMock(side_effect=CookieExpiredError("expired"))
        self.runtime.providers.get("deepseek").execute_with_cookie = AsyncMock(side_effect=ResourceExhaustedError("busy"))
        self.runtime.providers.get("gemini").execute_with_cookie = AsyncMock(return_value="Hi! How can I help?")

        rep_all = await self.runtime.health_checker.run(scope="all", prompt="hi")
        self.assertEqual(rep_all.total, 3)
        self.assertEqual(rep_all.healthy, 1)
        self.assertEqual(rep_all.expired, 1)
        self.assertEqual(rep_all.exhausted, 1)

        rep_gem = await self.runtime.health_checker.run(scope="gemini", prompt="hi")
        self.assertEqual(rep_gem.total, 1)
        self.assertEqual(rep_gem.healthy, 1)
        self.assertEqual(rep_gem.results[0]["filename"], g_ok["filename"])

    async def test_telegram_keyboards_guides_and_formatters(self) -> None:
        api = await self.runtime.db.create_api(name="Test <API>", provider="gemini", total_limit=100, hourly_limit=10)
        snap = await self.runtime.quota_guard.get_quota_snapshot(api)
        detail = fmt.format_api_detail(api, snap, "http://127.0.0.1:8000")
        self.assertIn("/api/gemini/", detail)

        # Verify F12 guide texts exist for all 3 providers with key cookie names
        self.assertIn("routingHint", fmt.format_cookie_f12_guide("claude", "کلاد ۱"))
        self.assertIn("aws-waf-token", fmt.format_cookie_f12_guide("deepseek", "دیپ ۱"))
        self.assertIn("Local Storage", fmt.format_cookie_f12_guide("deepseek", "دیپ ۱"))
        self.assertIn("__Secure-1PAPISID", fmt.format_cookie_f12_guide("gemini", "جمنای ۱"))

        # Verify hybrid DeepSeek paste (F12 Cookies TSV + userToken line)
        hybrid_ds = "ds_session_id\tabc123\tchat.deepseek.com\t/\tSession\t45\t✓\t✓\tStrict\nuserToken=my-jwt-token"
        h_state, h_meta = parse_and_normalize_cookie_input(hybrid_ds, provider="deepseek")
        self.assertTrue(h_meta["has_deepseek_user_token"])
        self.assertEqual(len(h_state["origins"]), 1)

        # Verify expired cookies view includes custom display names
        ck_exp, _ = await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY, display_name="کلاد منقضی تست")
        await self.runtime.db.update_cookie_health("claude", ck_exp["filename"], status="expired", error_message="login redirect")
        exp_list = [c for c in await self.runtime.db.list_cookies() if c["status"] == "expired"]
        exp_text = fmt.format_expired_cookies_report(exp_list)
        self.assertIn("کلاد منقضی تست", exp_text)

        bot = TelegramController(self.runtime, "123456:FAKE_TOKEN_FOR_BUILD_TEST")
        self.assertIsNotNone(bot.build_application())

        for markup in (
            kb.main_menu_kb(),
            kb.add_cookie_provider_kb(),
            kb.add_cookie_name_skip_kb("gemini"),
            kb.wizard_provider_kb(),
            kb.api_detail_kb(api),
            kb.api_freeze_kb(api["id"]),
            kb.api_limits_menu_kb(api),
            kb.api_limit_tuner_kb(api["id"], "total_limit"),
            kb.api_edit_settings_kb(api),
            kb.api_change_provider_kb(api["id"]),
            kb.cookie_home_kb(),
            kb.expired_cookies_kb(exp_list, 0),
            kb.health_home_kb(False, True),
            kb.settings_kb(True, True, True),
        ):
            for row in markup.inline_keyboard:
                for btn in row:
                    if btn.callback_data:
                        self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

    async def test_cookie_shield_protection_layer(self) -> None:
        from types import SimpleNamespace

        # 1. Validated state merge updates rotated tokens while NEVER wiping critical auth
        old_ds = {
            "cookies": [{"name": "ds_session_id", "value": "old-sid", "domain": "chat.deepseek.com", "path": "/"}],
            "origins": [
                {
                    "origin": "https://chat.deepseek.com",
                    "localStorage": [{"name": "userToken", "value": '{"value":"jwt-keep","__version":"0"}'}],
                }
            ],
        }
        new_ds_partial = {
            "cookies": [{"name": "ds_session_id", "value": "new-sid", "domain": "chat.deepseek.com", "path": "/"}],
            "origins": [
                {
                    "origin": "https://chat.deepseek.com",
                    "localStorage": [{"name": "userToken", "value": ""}],  # Accidental empty value
                }
            ],
        }
        merged, preserved = merge_and_validate_state("deepseek", old_ds, new_ds_partial)
        self.assertIsNotNone(merged)
        self.assertTrue(preserved)
        self.assertTrue(has_critical_auth("deepseek", merged))
        self.assertEqual(merged["cookies"][0]["value"], "new-sid")
        self.assertEqual(merged["origins"][0]["localStorage"][0]["value"], '{"value":"jwt-keep","__version":"0"}')

        # Completely empty new_state must be rejected
        rejected, _ = merge_and_validate_state("deepseek", old_ds, {"cookies": [], "origins": []})
        self.assertIsNone(rejected)

        # 2. Automatic backup + transparent auto-restore on corrupted JSON on disk
        rec, _ = await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY, "shield_c.json")
        cpath = self.runtime.cookie_manager.get_cookie_path("claude", rec["filename"])
        self.assertTrue(self.runtime.cookie_shield.backup_path_for("claude", rec["filename"]).exists())

        # Safe persist blocks empty overwrite
        fake_ctx_empty = SimpleNamespace(storage_state=AsyncMock(return_value={"cookies": [], "origins": []}))
        saved = await self.runtime.cookie_shield.safe_persist_context_state("claude", cpath, fake_ctx_empty)
        self.assertFalse(saved)
        self.assertGreaterEqual(self.runtime.cookie_shield.stats()["blocked_corrupt_saves"], 1)

        # Simulate disk corruption -> load_storage_state auto-restores from verified backup!
        cpath.write_text("{CORRUPT_TRUNCATED_JSON", encoding="utf-8")
        self.runtime.cookie_manager.invalidate_cache("claude", rec["filename"])
        restored_state = await self.runtime.cookie_manager.load_storage_state("claude", rec["filename"])
        self.assertTrue(has_critical_auth("claude", restored_state))
        self.assertGreaterEqual(self.runtime.cookie_shield.stats()["auto_restored"], 1)

        # 3. Strike-based quarantine: 1st CookieExpiredError quarantines, 2nd confirms permanent expired
        claude_prov = self.runtime.providers.get("claude")
        claude_prov.execute_with_cookie = AsyncMock(side_effect=CookieExpiredError("temp redirect"))
        with self.assertRaises(CookieExpiredError):
            await claude_prov.process_prompt("hi")
        after_strike1 = await self.runtime.db.get_cookie("claude", rec["filename"])
        self.assertEqual(after_strike1["status"], "exhausted")  # Quarantined, NOT permanently expired!

        # Expire quarantine window so 2nd strike can happen
        await self.runtime.db.update_cookie_health("claude", rec["filename"], status="healthy", exhausted_until=0.0)
        with self.assertRaises(CookieExpiredError):
            await claude_prov.process_prompt("hi")
        after_strike2 = await self.runtime.db.get_cookie("claude", rec["filename"])
        self.assertEqual(after_strike2["status"], "expired")  # Confirmed expired on 2nd strike!

        # 4. Transient proxy/timeout error quarantines instead of permanently marking 'error'
        rec2, _ = await self.runtime.cookie_manager.add_cookie("claude", SAMPLE_COOKIE_ARRAY, "shield_c2.json")
        self.assertTrue(is_transient_error(ProviderError("net::ERR_PROXY_CONNECTION_FAILED")))
        claude_prov.execute_with_cookie = AsyncMock(side_effect=ProviderError("net::ERR_PROXY_CONNECTION_FAILED"))
        with self.assertRaises(ProviderError):
            await claude_prov.process_prompt("hi", allowed_cookies=[rec2["filename"]])
        after_transient = await self.runtime.db.get_cookie("claude", rec2["filename"])
        self.assertEqual(after_transient["status"], "exhausted")  # Auto-recovers after short quarantine!

        # 5. /health exposes cookie_shield telemetry
        transport = httpx.ASGITransport(app=self.runtime.main_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            h = (await client.get("/health")).json()
            self.assertIn("cookie_shield", h)
            self.assertTrue(h["cookie_shield"]["enabled"])
            self.assertGreaterEqual(h["cookie_shield"]["auto_restored"], 1)


if __name__ == "__main__":
    unittest.main()
