import asyncio
import io
import logging
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.bot import formatters as fmt
from app.bot import keyboards as kb
from app.config import settings
from app.cookie_manager import CookieValidationError
from app.database import slugify
from app.health_checker import HealthCheckReport

logger = logging.getLogger(__name__)

_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_digits(text: str) -> str:
    return text.strip().translate(_DIGIT_TRANS)


LIMIT_FIELD_LABELS = {
    "total_limit": "لیمیت کل درخواست‌ها",
    "hourly_limit": "لیمیت ساعتی (هر ۱ ساعت)",
    "daily_limit": "لیمیت روزانه (هر ۲۴ ساعت)",
    "minute_limit": "لیمیت دقیقه‌ای (هر ۶۰ ثانیه)",
}

SOURCE_FORMAT_LABELS = {
    "json": "فایل/متن JSON",
    "devtools_f12": "جدول کروم F12 (Application ▸ Cookies)",
    "key_value": "متن کلید=مقدار (Cookie Header)",
}


class TelegramController:
    """Full interactive Persian Telegram management bot with PIN gate, F12 Cookie Guide, Cookie Naming, and Claude/DeepSeek/Gemini."""

    def __init__(self, runtime: Any, token: str):
        self.runtime = runtime
        self.token = token
        self.app: Optional[Application] = None
        self._hc_task: Optional[asyncio.Task[Any]] = None
        self._pin_failures: Dict[int, Tuple[int, float]] = {}

    def build_application(self) -> Application:
        app = Application.builder().token(self.token).build()

        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("menu", self.cmd_start))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("apis", self.cmd_apis))
        app.add_handler(CommandHandler("addcookie", self.cmd_addcookie))
        app.add_handler(CommandHandler("cookies", self.cmd_cookies))
        app.add_handler(CommandHandler("expired", self.cmd_expired))
        app.add_handler(CommandHandler("health", self.cmd_health))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_handler(MessageHandler(filters.Document.ALL, self.on_document))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))
        app.add_error_handler(self.on_error)

        self.app = app
        return app

    async def start(self) -> None:
        if not self.token:
            raise ValueError("TELEGRAM_BOT_TOKEN تنظیم نشده است!")
        app = self.build_application()
        await app.initialize()
        await app.start()
        try:
            await app.bot.set_my_commands(
                [
                    BotCommand("start", "منوی اصلی پنل مدیریت"),
                    BotCommand("status", "داشبورد وضعیت کلی سیستم"),
                    BotCommand("apis", "لیست و مدیریت APIها"),
                    BotCommand("addcookie", "افزودن کوکی جدید (با راهنمای F12)"),
                    BotCommand("cookies", "مدیریت کوکی‌های COOKIES1/2/3"),
                    BotCommand("expired", "کوکی‌های منقضی و خراب (با نام)"),
                    BotCommand("health", "تست سلامت کوکی‌ها (پرامپت hi)"),
                    BotCommand("cancel", "لغو عملیات جاری"),
                ]
            )
        except Exception as e:
            logger.debug("Could not register bot commands: %s", e)
        await app.updater.start_polling(drop_pending_updates=True)
        logger.info("Telegram management bot started successfully.")

    async def stop(self) -> None:
        if self._hc_task and not self._hc_task.done():
            self.runtime.health_checker.cancel()
            self._hc_task.cancel()
        if self.app is not None:
            try:
                if self.app.updater and self.app.updater.running:
                    await self.app.updater.stop()
                await self.app.stop()
                await self.app.shutdown()
            except Exception as e:
                logger.warning("Error while stopping Telegram bot: %s", e)

    # ------------------------------------------------------------------
    # PIN Authentication Gate & Helpers
    # ------------------------------------------------------------------
    async def _is_authorized(self, update: Update) -> bool:
        user = update.effective_user
        if not user:
            return False
        if user.id in settings.ADMIN_IDS:
            return True
        return await self.runtime.db.is_user_authorized(user.id)

    async def _prompt_pin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data["awaiting_pin"] = True
        msg = (
            "🔐 <b>ورود به پنل مدیریت DC API Management</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "برای دسترسی به ربات، لطفاً <b>پین ورود</b> را ارسال کنید:"
        )
        if update.message:
            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        elif update.callback_query:
            await update.callback_query.answer("🔐 ابتدا باید پین ورود را ارسال کنید.", show_alert=True)
            if update.callback_query.message:
                await update.callback_query.message.reply_text(msg, parse_mode=ParseMode.HTML)

    async def _handle_pin_attempt(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        if not user or not update.message or not update.message.text:
            return

        now = time.time()
        fails, lock_until = self._pin_failures.get(user.id, (0, 0.0))
        if lock_until > now:
            rem = int(lock_until - now) + 1
            await update.message.reply_text(
                f"⏳ به دلیل وارد کردن پین اشتباه متوالی، لطفاً <b>{rem} ثانیه</b> دیگر تلاش کنید.",
                parse_mode=ParseMode.HTML,
            )
            return

        entered = update.message.text.strip()
        expected_pin = await self.runtime.db.get_bot_pin(settings.BOT_PIN)

        if entered == expected_pin:
            self._pin_failures.pop(user.id, None)
            context.user_data.pop("awaiting_pin", None)
            self._clear_input_state(context)
            await self.runtime.db.authorize_user(
                user_id=user.id,
                username=user.username or "",
                full_name=user.full_name or "",
            )
            # Best-effort delete the PIN message so it doesn't linger in chat history
            try:
                await update.message.delete()
            except Exception:
                pass

            text = await self._main_menu_text()
            await update.effective_chat.send_message(
                "✅ <b>پین تایید شد! دسترسی شما به ربات فعال گردید.</b>\n\n" + text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb.main_menu_kb(),
            )
        else:
            fails += 1
            if fails >= 5:
                self._pin_failures[user.id] = (0, now + 30.0)
                await update.message.reply_text(
                    "❌ پین اشتباه است! به دلیل ۵ تلاش ناموفق، ۳۰ ثانیه صبر کنید و دوباره امتحان کنید."
                )
            else:
                self._pin_failures[user.id] = (fails, 0.0)
                await update.message.reply_text(
                    f"❌ پین اشتباه است! ({fails}/5) لطفاً پین صحیح را ارسال کنید:"
                )

    @staticmethod
    async def _safe_edit(query: Any, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
        safe_text = text
        if len(safe_text) > 4000:
            # Truncate cleanly on a line boundary to avoid splitting HTML tags
            lines = safe_text.splitlines()
            acc: List[str] = []
            total = 0
            for ln in lines:
                if total + len(ln) + 1 > 3920:
                    break
                acc.append(ln)
                total += len(ln) + 1
            safe_text = "\n".join(acc) + "\n\n<i>... (ادامه متن کوتاه شد)</i>"

        try:
            await query.edit_message_text(
                text=safe_text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except BadRequest as e:
            low = str(e).lower()
            if "message is not modified" in low:
                return
            logger.warning("Telegram edit_message_text error: %s", e)
            # Fallback to sending a fresh message if the original message cannot be edited
            if query.message:
                try:
                    await query.message.reply_text(
                        text=safe_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=reply_markup,
                        disable_web_page_preview=True,
                    )
                except Exception as fallback_err:
                    logger.warning("Telegram fallback reply_text error: %s", fallback_err)

    @staticmethod
    def _clear_input_state(context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data.pop("input_mode", None)
        context.user_data.pop("wizard", None)
        context.user_data.pop("cookie_upload_provider", None)
        context.user_data.pop("cookie_upload_name", None)

    async def _main_menu_text(self) -> str:
        stats = await self.runtime.db.get_global_stats()
        c1 = stats["cookies"]["claude"]
        c2 = stats["cookies"]["deepseek"]
        c3 = stats["cookies"]["gemini"]
        total_broken = c1["broken"] + c2["broken"] + c3["broken"]
        alert_line = f"\n⚠️ <b>{total_broken} کوکی منقضی/خراب</b> ثبت شده است (بخش «🔑 کوکی‌های منقضی»)." if total_broken > 0 else ""
        return (
            "🎛 <b>پنل مدیریت یکپارچه DC API Management</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"📡 APIها: <b>{stats['total_apis']}</b> (🟢 {stats['active_apis']} | ❄️ {stats['frozen_apis']} | 🔴 {stats['disabled_apis']})\n"
            f"🟠 Claude (<code>COOKIES1</code>): <b>{c1['total']}</b> (✅ {c1['healthy']} سالم | ❌ {c1['broken']} خراب)\n"
            f"🔵 DeepSeek (<code>COOKIES2</code>): <b>{c2['total']}</b> (✅ {c2['healthy']} سالم | ❌ {c2['broken']} خراب)\n"
            f"🟢 Gemini (<code>COOKIES3</code>): <b>{c3['total']}</b> (✅ {c3['healthy']} سالم | ❌ {c3['broken']} خراب)"
            f"{alert_line}\n\n"
            "یکی از گزینه‌های زیر را انتخاب کنید:"
        )

    async def _cookie_name_map(self) -> Dict[Tuple[str, str], str]:
        all_cookies = await self.runtime.db.list_cookies()
        return {
            (c["provider"], c["filename"]): c["display_name"]
            for c in all_cookies
            if c.get("display_name")
        }

    async def _render_api_detail_text(self, api_id: int) -> Tuple[Optional[Dict[str, Any]], str]:
        api = await self.runtime.db.get_api_by_id(api_id)
        if not api:
            return None, "❌ این API یافت نشد یا حذف شده است."
        snapshot = await self.runtime.quota_guard.get_quota_snapshot(api)
        base_url = await self.runtime.get_base_url()
        running_ports = set(self.runtime.server_manager.running_ports())
        ded_running = bool(api.get("dedicated_port") and api["dedicated_port"] in running_ports)
        return api, fmt.format_api_detail(api, snapshot, base_url, ded_running)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return
        self._clear_input_state(context)
        text = await self._main_menu_text()
        if update.message:
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb.main_menu_kb())

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return
        stats = await self.runtime.db.get_global_stats()
        base_url = await self.runtime.get_base_url()
        text = fmt.format_dashboard(
            stats,
            time.time() - self.runtime.started_at,
            base_url,
            self.runtime.server_manager.running_ports(),
            ram_mb=self.runtime.get_ram_mb(),
            pool_stats=self.runtime.providers.browser_pool.stats(),
            shield_stats=self.runtime.cookie_shield.stats(),
        )
        if update.message:
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb.back_to_main_kb())

    async def cmd_apis(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return
        self._clear_input_state(context)
        apis = await self.runtime.db.list_apis()
        if update.message:
            header = f"📡 <b>لیست APIها ({len(apis)} مورد)</b>" if apis else "📡 <b>مدیریت APIها</b>\n\nهنوز هیچ API ساخته نشده است."
            await update.message.reply_text(header, parse_mode=ParseMode.HTML, reply_markup=kb.api_list_kb(apis, 0))

    async def cmd_addcookie(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return
        self._clear_input_state(context)
        if update.message:
            await update.message.reply_text(
                "➕ <b>افزودن کوکی جدید</b>\n━━━━━━━━━━━━━━━━━━\nسرویس مقصد را انتخاب کنید:",
                parse_mode=ParseMode.HTML,
                reply_markup=kb.add_cookie_provider_kb(),
            )

    async def cmd_cookies(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return
        self._clear_input_state(context)
        await self.runtime.cookie_manager.sync_all()
        stats = await self.runtime.db.get_global_stats()
        c1, c2, c3 = stats["cookies"]["claude"], stats["cookies"]["deepseek"], stats["cookies"]["gemini"]
        text = (
            "🍪 <b>مدیریت کوکی‌های پروژه</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"🟠 <b>COOKIES1 (Claude):</b> کل {c1['total']} | ✅ {c1['healthy']} | ❌ {c1['broken']}\n"
            f"🔵 <b>COOKIES2 (DeepSeek):</b> کل {c2['total']} | ✅ {c2['healthy']} | ❌ {c2['broken']}\n"
            f"🟢 <b>COOKIES3 (Gemini):</b> کل {c3['total']} | ✅ {c3['healthy']} | ❌ {c3['broken']}"
        )
        if update.message:
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb.cookie_home_kb())

    async def cmd_expired(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return
        self._clear_input_state(context)
        await self.runtime.cookie_manager.sync_all()
        expired = [c for c in await self.runtime.db.list_cookies() if c["status"] in ("expired", "error")]
        if update.message:
            await update.message.reply_text(
                fmt.format_expired_cookies_report(expired, page=0),
                parse_mode=ParseMode.HTML,
                reply_markup=kb.expired_cookies_kb(expired, 0),
            )

    async def cmd_health(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return
        self._clear_input_state(context)
        hc = self.runtime.health_checker
        if update.message:
            await update.message.reply_text(
                f"🩺 <b>سیستم تست سلامت کوکی‌ها</b>\nمحدوده تست را برای ارسال پرامپت <code>{fmt.esc(settings.HEALTH_CHECK_PROMPT)}</code> انتخاب کنید:",
                parse_mode=ParseMode.HTML,
                reply_markup=kb.health_home_kb(hc.is_running, hc.last_report is not None),
            )

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return
        self._clear_input_state(context)
        text = await self._main_menu_text()
        if update.message:
            await update.message.reply_text(
                "✅ عملیات فعلی لغو شد.\n\n" + text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb.main_menu_kb(),
            )

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.exception("Unhandled Telegram bot error: %s", context.error)

    # ------------------------------------------------------------------
    # Main Callback Router
    # ------------------------------------------------------------------
    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query:
            return
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return

        data = query.data or ""
        if data == "noop":
            await query.answer()
            return

        await query.answer()

        try:
            if data == "menu:main":
                self._clear_input_state(context)
                await self._safe_edit(query, await self._main_menu_text(), kb.main_menu_kb())
                return

            if data == "dash:view":
                self._clear_input_state(context)
                stats = await self.runtime.db.get_global_stats()
                base_url = await self.runtime.get_base_url()
                text = fmt.format_dashboard(
                    stats,
                    time.time() - self.runtime.started_at,
                    base_url,
                    self.runtime.server_manager.running_ports(),
                    ram_mb=self.runtime.get_ram_mb(),
                    pool_stats=self.runtime.providers.browser_pool.stats(),
                    shield_stats=self.runtime.cookie_shield.stats(),
                )
                markup = InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("🔄 بروزرسانی", callback_data="dash:view")],
                        [InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main")],
                    ]
                )
                await self._safe_edit(query, text, markup)
                return

            if data.startswith("wiz:"):
                await self._handle_wizard_cb(query, context, data)
                return

            if data.startswith("api:"):
                await self._handle_api_cb(query, context, data)
                return

            if data.startswith("ck:"):
                await self._handle_cookie_cb(query, context, data)
                return

            if data.startswith("hc:"):
                await self._handle_health_cb(query, context, data)
                return

            if data.startswith("cfg:"):
                await self._handle_settings_cb(query, context, data)
                return
        except Exception as exc:
            logger.exception("Callback handler error for data=%r: %s", data, exc)
            await self._safe_edit(
                query,
                f"❌ خطای غیرمنتظره رخ داد:\n<i>{fmt.esc(exc)}</i>",
                kb.back_to_main_kb(),
            )

    # ------------------------------------------------------------------
    # API Creation Wizard Callbacks
    # ------------------------------------------------------------------
    async def _handle_wizard_cb(self, query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
        parts = data.split(":")
        wiz: Dict[str, Any] = context.user_data.setdefault("wizard", {})

        if parts[1] == "prov":
            wiz["provider"] = parts[2]
            suggested = slugify(wiz.get("name", "api"))
            wiz["suggested_slug"] = suggested
            context.user_data["input_mode"] = "wiz_slug"
            await self._safe_edit(
                query,
                f"➕ <b>ساخت API جدید — مرحله ۳ از ۶</b>\n\n"
                f"نام: <b>{fmt.esc(wiz.get('name'))}</b>\n"
                f"سرویس: {fmt.provider_short_badge(wiz['provider'])}\n\n"
                f"مسیر URL (Slug) انگلیسی را تایپ کنید (مثلاً <code>pooya</code> یا <code>client1</code>) "
                f"یا دکمه مسیر پیشنهادی را بزنید:",
                kb.wizard_slug_kb(suggested),
            )
            return

        if parts[1] == "slug" and parts[2] == "auto":
            wiz["slug"] = wiz.get("suggested_slug") or slugify(wiz.get("name", "api"))
            context.user_data.pop("input_mode", None)
            await self._safe_edit(
                query,
                f"➕ <b>ساخت API جدید — مرحله ۴ از ۶</b>\n\n"
                f"مسیر انتخاب‌شده: <code>{fmt.esc(wiz['slug'])}</code>\n\n"
                f"🔢 <b>سقف کل درخواست‌ها (Total Limit)</b> را انتخاب کنید:\n"
                f"<i>(مثلاً ۱۰۰ درخواست به صورت کلی)</i>",
                kb.wizard_total_limit_kb(),
            )
            return

        if parts[1] == "tot":
            if parts[2] == "custom":
                context.user_data["input_mode"] = "wiz_total_limit"
                await self._safe_edit(
                    query,
                    "✏️ عدد دلخواه برای <b>سقف کل درخواست‌ها</b> را ارسال کنید (<code>0</code> برای نامحدود):",
                    kb.cancel_input_kb("menu:main"),
                )
                return
            val = int(parts[2])
            wiz["total_limit"] = val if val > 0 else None
            context.user_data.pop("input_mode", None)
            await self._safe_edit(
                query,
                f"➕ <b>ساخت API جدید — مرحله ۵ از ۶</b>\n\n"
                f"سقف کل: <b>{fmt.fmt_limit(wiz['total_limit'])}</b>\n\n"
                f"⏰ <b>محدودیت ساعتی (Hourly Limit)</b> را انتخاب کنید:\n"
                f"<i>(مثلاً ۱۰ درخواست در هر ساعت)</i>",
                kb.wizard_hourly_limit_kb(),
            )
            return

        if parts[1] == "hr":
            if parts[2] == "custom":
                context.user_data["input_mode"] = "wiz_hourly_limit"
                await self._safe_edit(
                    query,
                    "✏️ عدد دلخواه برای <b>محدودیت ساعتی</b> را ارسال کنید (<code>0</code> برای نامحدود):",
                    kb.cancel_input_kb("menu:main"),
                )
                return
            val = int(parts[2])
            wiz["hourly_limit"] = val if val > 0 else None
            context.user_data.pop("input_mode", None)
            await self._safe_edit(
                query,
                f"➕ <b>ساخت API جدید — مرحله ۶ از ۶</b>\n\n"
                f"سقف کل: <b>{fmt.fmt_limit(wiz.get('total_limit'))}</b>\n"
                f"لیمیت ساعتی: <b>{fmt.fmt_limit(wiz.get('hourly_limit'))}</b>\n\n"
                f"🔐 وضعیت احراز هویت با کلید API را انتخاب کنید:",
                kb.wizard_auth_kb(),
            )
            return

        if parts[1] == "auth":
            wiz["require_auth"] = parts[2] == "1"
            await self._safe_edit(
                query,
                "🔌 <b>حالت اجرای FastAPI</b> را انتخاب کنید:\n\n"
                "• <b>سرور اصلی</b>: مسیر اختصاصی روی پورت اصلی سرور (توصیه‌شده و کم‌مصرف)\n"
                "• <b>پورت جداگانه</b>: راه‌اندازی یک سرور FastAPI مستقل روی پورت دلخواه شما",
                kb.wizard_port_kb(),
            )
            return

        if parts[1] == "port":
            if parts[2] == "custom":
                context.user_data["input_mode"] = "wiz_dedicated_port"
                await self._safe_edit(
                    query,
                    f"🔌 شماره پورت اختصاصی (بین <code>1024</code> تا <code>65535</code>، غیر از پورت اصلی <code>{settings.API_PORT}</code>) را وارد کنید:",
                    kb.cancel_input_kb("menu:main"),
                )
                return
            wiz["dedicated_port"] = None
            await self._finalize_wizard(query, context)
            return

    async def _finalize_wizard(self, target_msg_or_query: Any, context: ContextTypes.DEFAULT_TYPE, is_query: bool = True) -> None:
        wiz: Dict[str, Any] = context.user_data.get("wizard", {})
        try:
            api = await self.runtime.db.create_api(
                name=wiz.get("name", "New API"),
                provider=wiz.get("provider", "claude"),
                slug=wiz.get("slug"),
                require_auth=wiz.get("require_auth", True),
                dedicated_port=wiz.get("dedicated_port"),
                total_limit=wiz.get("total_limit"),
                hourly_limit=wiz.get("hourly_limit"),
            )
            if api.get("dedicated_port"):
                try:
                    await self.runtime.server_manager.start_port(api["id"], api["dedicated_port"])
                except Exception as port_err:
                    await self.runtime.db.update_api(api["id"], dedicated_port=None)
                    api["dedicated_port"] = None
                    port_warn = f"\n⚠️ خطا در باز کردن پورت اختصاصی: {fmt.esc(port_err)} (روی سرور اصلی فعال شد)\n"
                else:
                    port_warn = ""
            else:
                port_warn = ""

            self._clear_input_state(context)
            api_ref, detail = await self._render_api_detail_text(api["id"])
            assert api_ref is not None
            msg = f"🎉 <b>API جدید با موفقیت ساخته شد!</b>{port_warn}\n\n{detail}"
            if is_query:
                await self._safe_edit(target_msg_or_query, msg, kb.api_detail_kb(api_ref))
            else:
                await target_msg_or_query.reply_text(
                    msg,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb.api_detail_kb(api_ref),
                    disable_web_page_preview=True,
                )
        except Exception as e:
            err_msg = f"❌ خطا در ساخت API: {fmt.esc(e)}"
            if is_query:
                await self._safe_edit(target_msg_or_query, err_msg, kb.back_to_main_kb())
            else:
                await target_msg_or_query.reply_text(err_msg, parse_mode=ParseMode.HTML, reply_markup=kb.back_to_main_kb())

    # ------------------------------------------------------------------
    # API Management Callbacks
    # ------------------------------------------------------------------
    async def _handle_api_cb(self, query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
        parts = data.split(":")
        action = parts[1]

        if action == "new":
            self._clear_input_state(context)
            context.user_data["wizard"] = {}
            context.user_data["input_mode"] = "wiz_name"
            await self._safe_edit(
                query,
                "➕ <b>ساخت API جدید — مرحله ۱ از ۶</b>\n\n"
                "نام دلخواه برای این API را تایپ و ارسال کنید:\n"
                "<i>(مثلاً: API مشتری علی یا pooya)</i>",
                kb.cancel_input_kb("menu:main"),
            )
            return

        if action == "list":
            self._clear_input_state(context)
            page = int(parts[2]) if len(parts) > 2 else 0
            apis = await self.runtime.db.list_apis()
            if not apis:
                await self._safe_edit(
                    query,
                    "📡 <b>مدیریت APIها</b>\n\nهنوز هیچ API ساخته نشده است. برای ایجاد اولین API دکمه زیر را بزنید:",
                    kb.api_list_kb([], 0),
                )
                return
            active_c = sum(1 for a in apis if a["status"] == "active")
            frozen_c = sum(1 for a in apis if a["status"] == "frozen")
            dis_c = sum(1 for a in apis if a["status"] == "disabled")
            await self._safe_edit(
                query,
                f"📡 <b>لیست APIها ({len(apis)} مورد)</b>\n"
                f"🟢 فعال: {active_c} | ❄️ فریز: {frozen_c} | 🔴 قطع: {dis_c}\n\n"
                "روی هر API کلیک کنید تا وضعیت، لیمیت‌ها و تنظیمات آن را مدیریت کنید:",
                kb.api_list_kb(apis, page),
            )
            return

        if action == "v":
            self._clear_input_state(context)
            aid = int(parts[2])
            api, text = await self._render_api_detail_text(aid)
            if not api:
                await self._safe_edit(query, text, kb.back_to_main_kb())
                return
            await self._safe_edit(query, text, kb.api_detail_kb(api))
            return

        if action == "st":
            aid = int(parts[2])
            new_status = parts[3]
            await self.runtime.db.set_api_status(aid, new_status)
            api, text = await self._render_api_detail_text(aid)
            if api:
                await self._safe_edit(query, text, kb.api_detail_kb(api))
            return

        if action == "frz_m":
            aid = int(parts[2])
            api = await self.runtime.db.get_api_by_id(aid)
            if not api:
                await self._safe_edit(query, "❌ API یافت نشد.", kb.back_to_main_kb())
                return
            await self._safe_edit(
                query,
                f"❄️ <b>فریز موقت API: {fmt.esc(api['name'])}</b>\n\n"
                "مدت زمان فریز را انتخاب کنید. پس از پایان زمان، API به‌صورت خودکار دوباره فعال می‌شود:",
                kb.api_freeze_kb(aid),
            )
            return

        if action == "frz":
            aid = int(parts[2])
            duration = int(parts[3])
            await self.runtime.db.freeze_api(aid, duration_seconds=duration if duration > 0 else None)
            api, text = await self._render_api_detail_text(aid)
            if api:
                await self._safe_edit(query, text, kb.api_detail_kb(api))
            return

        if action == "frz_c":
            aid = int(parts[2])
            context.user_data["input_mode"] = f"api_freeze_custom:{aid}"
            await self._safe_edit(
                query,
                "❄️ مدت زمان فریز را <b>به دقیقه</b> وارد کنید (مثلاً <code>45</code> یا <code>120</code>):",
                kb.cancel_input_kb(f"api:v:{aid}"),
            )
            return

        if action == "lim":
            self._clear_input_state(context)
            aid = int(parts[2])
            api = await self.runtime.db.get_api_by_id(aid)
            if not api:
                await self._safe_edit(query, "❌ API یافت نشد.", kb.back_to_main_kb())
                return
            snap = await self.runtime.quota_guard.get_quota_snapshot(api)
            text = (
                f"🎛 <b>تنظیم و ادیت لیمیت‌های {fmt.esc(api['name'])}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• کل: <code>{fmt.progress_bar(snap['total_used'], snap['total_limit'])}</code>\n"
                f"• ساعتی: <code>{fmt.progress_bar(snap['hourly_used'], snap['hourly_limit'])}</code>\n"
                f"• روزانه: <code>{fmt.progress_bar(snap['daily_used'], snap['daily_limit'])}</code>\n"
                f"• دقیقه‌ای: <code>{fmt.progress_bar(snap['minute_used'], snap['minute_limit'])}</code>\n\n"
                "روی هر محدودیت کلیک کنید تا آن را کم، زیاد یا نامحدود کنید:"
            )
            await self._safe_edit(query, text, kb.api_limits_menu_kb(api))
            return

        if action == "lt":
            aid = int(parts[2])
            field = parts[3]
            await self._show_limit_tuner(query, aid, field)
            return

        if action == "la":
            aid = int(parts[2])
            field = parts[3]
            delta = int(parts[4])
            await self.runtime.db.adjust_api_limit(aid, field, delta=delta)
            await self._show_limit_tuner(query, aid, field)
            return

        if action == "lu":
            aid = int(parts[2])
            field = parts[3]
            await self.runtime.db.adjust_api_limit(aid, field, unlimited=True)
            await self._show_limit_tuner(query, aid, field)
            return

        if action == "lc":
            aid = int(parts[2])
            field = parts[3]
            context.user_data["input_mode"] = f"api_limit_exact:{aid}:{field}"
            lbl = LIMIT_FIELD_LABELS.get(field, field)
            await self._safe_edit(
                query,
                f"✏️ مقدار دقیق برای <b>{lbl}</b> را ارسال کنید:\n<i>(عدد <code>0</code> به معنی نامحدود است)</i>",
                kb.cancel_input_kb(f"api:lt:{aid}:{field}"),
            )
            return

        if action == "rst_ask":
            aid = int(parts[2])
            await self._safe_edit(
                query,
                "⚠️ آیا مطمئن هستید که می‌خواهید <b>تمامی شمارنده‌های مصرف (کل + ساعتی + روزانه)</b> این API صفر شود؟",
                kb.confirm_kb(f"api:rst_do:{aid}", f"api:lim:{aid}", "✅ بله، ریست کن"),
            )
            return

        if action == "rst_do":
            aid = int(parts[2])
            await self.runtime.db.reset_api_usage(aid, clear_logs=True)
            api, text = await self._render_api_detail_text(aid)
            if api:
                await self._safe_edit(query, "✅ شمارنده‌های مصرف ریست شدند.\n\n" + text, kb.api_detail_kb(api))
            return

        if action == "ed":
            self._clear_input_state(context)
            aid = int(parts[2])
            api = await self.runtime.db.get_api_by_id(aid)
            if not api:
                await self._safe_edit(query, "❌ API یافت نشد.", kb.back_to_main_kb())
                return
            await self._safe_edit(
                query,
                f"✏️ <b>ادیت تنظیمات API: {fmt.esc(api['name'])}</b>\n"
                f"مسیر: <code>{fmt.esc(api['slug'])}</code> | سرویس: {fmt.provider_short_badge(api['provider'])}\n\n"
                "گزینه مورد نظر را انتخاب کنید:",
                kb.api_edit_settings_kb(api),
            )
            return

        if action == "ef":
            aid = int(parts[2])
            field = parts[3]
            prompts = {
                "name": "🏷 نام جدید برای API را ارسال کنید:",
                "slug": "🔗 مسیر (Slug) جدید انگلیسی را ارسال کنید (مثلاً <code>my-api</code>):",
                "max_prompt_length": "📏 حداکثر طول پرامپت (تعداد کاراکتر) را وارد کنید (<code>0</code> برای نامحدود):",
                "notes": "📝 یادداشت جدید را ارسال کنید (یا <code>-</code> برای پاک کردن):",
            }
            context.user_data["input_mode"] = f"api_edit_field:{aid}:{field}"
            await self._safe_edit(query, prompts.get(field, "مقدار جدید را ارسال کنید:"), kb.cancel_input_kb(f"api:ed:{aid}"))
            return

        if action == "ep":
            aid = int(parts[2])
            await self._safe_edit(query, "🔄 سرویس (Provider) جدید را انتخاب کنید:", kb.api_change_provider_kb(aid))
            return

        if action == "sp":
            aid = int(parts[2])
            new_prov = parts[3]
            await self.runtime.db.update_api(aid, provider=new_prov, allowed_cookies=None)
            api = await self.runtime.db.get_api_by_id(aid)
            if api:
                await self._safe_edit(
                    query,
                    f"✅ سرویس API به {fmt.provider_short_badge(new_prov)} تغییر یافت.",
                    kb.api_edit_settings_kb(api),
                )
            return

        if action == "tauth":
            aid = int(parts[2])
            api = await self.runtime.db.get_api_by_id(aid)
            if api:
                updated = await self.runtime.db.update_api(aid, require_auth=not api["require_auth"])
                assert updated is not None
                state_lbl = "روشن 🔐" if updated["require_auth"] else "خاموش 🔓"
                await self._safe_edit(
                    query,
                    f"✅ نیاز به کلید API اکنون <b>{state_lbl}</b> است.",
                    kb.api_edit_settings_kb(updated),
                )
            return

        if action == "rkey":
            aid = int(parts[2])
            updated = await self.runtime.db.regenerate_api_key(aid)
            if updated:
                await self._safe_edit(
                    query,
                    f"🔑 <b>کلید API جدید ساخته شد!</b>\n\n<code>{fmt.esc(updated['api_key'])}</code>",
                    kb.api_edit_settings_kb(updated),
                )
            return

        if action == "eport":
            aid = int(parts[2])
            api = await self.runtime.db.get_api_by_id(aid)
            if not api:
                return
            context.user_data["input_mode"] = f"api_edit_port:{aid}"
            cur = api.get("dedicated_port") or "ندارد"
            await self._safe_edit(
                query,
                f"🔌 پورت اختصاصی فعلی: <code>{cur}</code>\n\n"
                f"شماره پورت جدید (بین 1024 تا 65535، غیر از <code>{settings.API_PORT}</code>) را بفرستید، "
                f"یا <code>0</code> بفرستید تا پورت اختصاصی غیرفعال شود:",
                kb.cancel_input_kb(f"api:ed:{aid}"),
            )
            return

        if action == "eck":
            aid = int(parts[2])
            page = int(parts[3]) if len(parts) > 3 else 0
            await self._show_api_cookie_picker(query, aid, page)
            return

        if action == "eck_all":
            aid = int(parts[2])
            await self.runtime.db.update_api(aid, allowed_cookies=None)
            await self._show_api_cookie_picker(query, aid, 0)
            return

        if action == "eck_tg":
            aid = int(parts[2])
            cid = int(parts[3])
            page = int(parts[4])
            api = await self.runtime.db.get_api_by_id(aid)
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if api and ck:
                cur = list(api.get("allowed_cookies") or [])
                is_multi = api["provider"] in ("all", "both")
                entry = f"{ck['provider']}:{ck['filename']}" if is_multi else ck["filename"]
                alt_entry = ck["filename"] if is_multi else f"{ck['provider']}:{ck['filename']}"
                if entry in cur:
                    cur.remove(entry)
                elif alt_entry in cur:
                    cur.remove(alt_entry)
                else:
                    cur.append(entry)
                await self.runtime.db.update_api(aid, allowed_cookies=cur if cur else None)
            await self._show_api_cookie_picker(query, aid, page)
            return

        if action == "code":
            aid = int(parts[2])
            api = await self.runtime.db.get_api_by_id(aid)
            if not api:
                return
            base_url = await self.runtime.get_base_url()
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ بازگشت به API", callback_data=f"api:v:{aid}")]])
            await self._safe_edit(query, fmt.format_api_code_examples(api, base_url), markup)
            return

        if action == "logs":
            aid = int(parts[2])
            api = await self.runtime.db.get_api_by_id(aid)
            if not api:
                return
            logs = await self.runtime.db.get_recent_logs(aid, limit=10)
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔄 بروزرسانی لاگ", callback_data=f"api:logs:{aid}")],
                    [InlineKeyboardButton("⬅️ بازگشت به API", callback_data=f"api:v:{aid}")],
                ]
            )
            await self._safe_edit(query, fmt.format_api_logs(api, logs), markup)
            return

        if action == "del_ask":
            aid = int(parts[2])
            api = await self.runtime.db.get_api_by_id(aid)
            if not api:
                return
            await self._safe_edit(
                query,
                f"🗑 آیا مطمئن هستید که می‌خواهید API <b>{fmt.esc(api['name'])}</b> (<code>{fmt.esc(api['slug'])}</code>) را به‌طور کامل حذف کنید؟",
                kb.confirm_kb(f"api:del_do:{aid}", f"api:v:{aid}", "🗑 بله، حذف شود"),
            )
            return

        if action == "del_do":
            aid = int(parts[2])
            api = await self.runtime.db.get_api_by_id(aid)
            if api and api.get("dedicated_port"):
                await self.runtime.server_manager.stop_port(api["dedicated_port"])
            await self.runtime.db.delete_api(aid)
            self.runtime.quota_guard.release_api_resources(aid)
            apis = await self.runtime.db.list_apis()
            await self._safe_edit(
                query,
                "✅ API مورد نظر با موفقیت حذف شد.",
                kb.api_list_kb(apis, 0),
            )
            return

    async def _show_limit_tuner(self, query: Any, api_id: int, field: str) -> None:
        api = await self.runtime.db.get_api_by_id(api_id)
        if not api:
            await self._safe_edit(query, "❌ API یافت نشد.", kb.back_to_main_kb())
            return
        snap = await self.runtime.quota_guard.get_quota_snapshot(api)
        used_map = {
            "total_limit": snap["total_used"],
            "hourly_limit": snap["hourly_used"],
            "daily_limit": snap["daily_used"],
            "minute_limit": snap["minute_used"],
        }
        used = used_map.get(field, 0)
        cur_limit = api.get(field)
        lbl = LIMIT_FIELD_LABELS.get(field, field)
        text = (
            f"🎛 <b>تنظیم {lbl}</b>\n"
            f"API: <b>{fmt.esc(api['name'])}</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"• مقدار فعلی لیمیت: <b>{fmt.fmt_limit(cur_limit)}</b>\n"
            f"• مصرف فعلی: <code>{fmt.progress_bar(used, cur_limit)}</code>\n\n"
            "از دکمه‌های زیر برای کم و زیاد کردن سریع یا وارد کردن عدد دقیق استفاده کنید:"
        )
        await self._safe_edit(query, text, kb.api_limit_tuner_kb(api_id, field))

    async def _show_api_cookie_picker(self, query: Any, api_id: int, page: int) -> None:
        api = await self.runtime.db.get_api_by_id(api_id)
        if not api:
            return
        prov = None if api["provider"] in ("all", "both") else api["provider"]
        await self.runtime.cookie_manager.sync_all()
        cookies = await self.runtime.db.list_cookies(prov)
        sel = api.get("allowed_cookies")
        sel_text = "همه کوکی‌ها (آزاد)" if not sel else f"{len(sel)} کوکی انتخاب‌شده"
        await self._safe_edit(
            query,
            f"🍪 <b>انتخاب کوکی‌های مجاز برای {fmt.esc(api['name'])}</b>\n"
            f"وضعیت فعلی: <b>{sel_text}</b>\n\n"
            "کوکی‌های دلخواه را تیک بزنید یا گزینه «همه کوکی‌ها» را انتخاب کنید:",
            kb.api_allowed_cookies_kb(api, cookies, page),
        )

    # ------------------------------------------------------------------
    # Cookie Management & Add Cookie (with F12 Guide & Naming) Callbacks
    # ------------------------------------------------------------------
    async def _handle_cookie_cb(self, query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
        parts = data.split(":")
        action = parts[1]

        if action == "add_menu":
            self._clear_input_state(context)
            await self._safe_edit(
                query,
                "➕ <b>افزودن کوکی جدید</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "ابتدا مشخص کنید کوکی جدید مربوط به کدام سرویس است.\n"
                "<i>پس از انتخاب، می‌توانید برای کوکی نام دلخواه بگذارید و راهنمای دقیق کپی از کروم (F12 ▸ Application) برایتان نمایش داده می‌شود:</i>",
                kb.add_cookie_provider_kb(),
            )
            return

        if action == "add":
            prov = parts[2]
            folder = settings.COOKIE_FOLDER_NAMES[prov]
            self._clear_input_state(context)
            context.user_data["cookie_upload_provider"] = prov
            context.user_data["input_mode"] = "cookie_set_name"
            await self._safe_edit(
                query,
                f"🏷 <b>مرحله ۱ از ۲ — نام‌گذاری کوکی ({folder})</b>\n"
                f"سرویس: {fmt.provider_short_badge(prov)}\n\n"
                "یک <b>نام دلخواه</b> برای این کوکی بنویسید تا در مدیریت و تست سلامت راحت آن را بشناسید\n"
                "<i>(مثلاً: اکانت اصلی متین، جمنای ۱، کلاد فروشگاهی)</i>\n\n"
                "یا دکمه زیر را برای نام‌گذاری خودکار بزنید:",
                kb.add_cookie_name_skip_kb(prov),
            )
            return

        if action == "add_skipname":
            prov = parts[2]
            context.user_data["cookie_upload_provider"] = prov
            context.user_data["cookie_upload_name"] = ""
            context.user_data["input_mode"] = "cookie_upload"
            folder = settings.COOKIE_FOLDER_NAMES[prov]
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(f"✅ اتمام و مشاهده {folder}", callback_data=f"ck:list:{prov}:0")],
                    [InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main")],
                ]
            )
            await self._safe_edit(query, fmt.format_cookie_f12_guide(prov, ""), markup)
            return

        if action == "home":
            self._clear_input_state(context)
            await self.runtime.cookie_manager.sync_all()
            stats = await self.runtime.db.get_global_stats()
            c1 = stats["cookies"]["claude"]
            c2 = stats["cookies"]["deepseek"]
            c3 = stats["cookies"]["gemini"]
            text = (
                "🍪 <b>مدیریت کوکی‌های پروژه</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"🟠 <b>پوشه COOKIES1 (Claude):</b>\n"
                f"   کل: <b>{c1['total']}</b> | ✅ سالم: <b>{c1['healthy']}</b> | ⏳ لیمیت: <b>{c1['exhausted']}</b> | ❌ خراب: <b>{c1['broken']}</b> | ❔ تست‌نشده: <b>{c1['unknown']}</b>\n\n"
                f"🔵 <b>پوشه COOKIES2 (DeepSeek):</b>\n"
                f"   کل: <b>{c2['total']}</b> | ✅ سالم: <b>{c2['healthy']}</b> | ⏳ لیمیت: <b>{c2['exhausted']}</b> | ❌ خراب: <b>{c2['broken']}</b> | ❔ تست‌نشده: <b>{c2['unknown']}</b>\n\n"
                f"🟢 <b>پوشه COOKIES3 (Gemini):</b>\n"
                f"   کل: <b>{c3['total']}</b> | ✅ سالم: <b>{c3['healthy']}</b> | ⏳ لیمیت: <b>{c3['exhausted']}</b> | ❌ خراب: <b>{c3['broken']}</b> | ❔ تست‌نشده: <b>{c3['unknown']}</b>"
            )
            await self._safe_edit(query, text, kb.cookie_home_kb())
            return

        if action == "expired":
            self._clear_input_state(context)
            page = int(parts[2]) if len(parts) > 2 else 0
            await self.runtime.cookie_manager.sync_all()
            all_cookies = await self.runtime.db.list_cookies()
            expired = [c for c in all_cookies if c["status"] in ("expired", "error")]
            await self._safe_edit(
                query,
                fmt.format_expired_cookies_report(expired, page=page),
                kb.expired_cookies_kb(expired, page),
            )
            return

        if action == "sync":
            counts = await self.runtime.cookie_manager.sync_all()
            await self._safe_edit(
                query,
                f"🔄 همگام‌سازی انجام شد!\n"
                f"• <code>COOKIES1</code> (Claude): <b>{counts['claude']}</b> فایل\n"
                f"• <code>COOKIES2</code> (DeepSeek): <b>{counts['deepseek']}</b> فایل\n"
                f"• <code>COOKIES3</code> (Gemini): <b>{counts['gemini']}</b> فایل",
                kb.cookie_home_kb(),
            )
            return

        if action == "list":
            self._clear_input_state(context)
            prov = parts[2]
            page = int(parts[3]) if len(parts) > 3 else 0
            await self.runtime.cookie_manager.sync_provider(prov)
            cookies = await self.runtime.db.list_cookies(prov)
            folder = settings.COOKIE_FOLDER_NAMES[prov]
            text = (
                f"📂 <b>کوکی‌های پوشه <code>{folder}</code> ({len(cookies)} فایل)</b>\n"
                f"سرویس: {fmt.provider_short_badge(prov)}\n\n"
                "راهنما: ✅ سالم | ⏳ لیمیت | 🔑 منقضی | ❌ خطا | ❔ تست‌نشده | ⏸️ غیرفعال"
            )
            await self._safe_edit(query, text, kb.cookie_list_kb(prov, cookies, page))
            return

        if action == "v":
            self._clear_input_state(context)
            cid = int(parts[2])
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if not ck:
                await self._safe_edit(query, "❌ کوکی مورد نظر یافت نشد.", kb.cookie_home_kb())
                return
            info = await self.runtime.cookie_manager.inspect_cookie_file(ck["provider"], ck["filename"])
            await self._safe_edit(query, fmt.format_cookie_detail(ck, info), kb.cookie_detail_kb(ck))
            return

        if action == "ren":
            cid = int(parts[2])
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if not ck:
                return
            context.user_data["input_mode"] = f"cookie_rename:{cid}"
            await self._safe_edit(
                query,
                f"🏷 نام جدید برای کوکی <code>{fmt.esc(ck['filename'])}</code> را ارسال کنید:\n"
                f"<i>(نام فعلی: {fmt.esc(ck.get('display_name') or 'ندارد')} — برای حذف نام، <code>-</code> بفرستید)</i>",
                kb.cancel_input_kb(f"ck:v:{cid}"),
            )
            return

        if action == "tog":
            cid = int(parts[2])
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if ck:
                updated = await self.runtime.db.set_cookie_enabled(ck["provider"], ck["filename"], not ck["is_enabled"])
                if updated:
                    info = await self.runtime.cookie_manager.inspect_cookie_file(updated["provider"], updated["filename"])
                    await self._safe_edit(query, fmt.format_cookie_detail(updated, info), kb.cookie_detail_kb(updated))
            return

        if action == "rst":
            cid = int(parts[2])
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if ck:
                await self.runtime.db.clear_cookie_cooldown(ck["provider"], ck["filename"])
                updated = await self.runtime.db.get_cookie_by_id(cid)
                if updated:
                    info = await self.runtime.cookie_manager.inspect_cookie_file(updated["provider"], updated["filename"])
                    await self._safe_edit(query, fmt.format_cookie_detail(updated, info), kb.cookie_detail_kb(updated))
            return

        if action == "dl":
            cid = int(parts[2])
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if ck:
                path = self.runtime.cookie_manager.get_cookie_path(ck["provider"], ck["filename"])
                if path.exists():
                    with path.open("rb") as f:
                        await query.message.reply_document(
                            document=f,
                            filename=ck["filename"],
                            caption=f"📥 فایل کوکی {settings.COOKIE_FOLDER_NAMES[ck['provider']]}/{fmt.cookie_label(ck, True)}",
                        )
            return

        if action == "del_ask":
            cid = int(parts[2])
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if not ck:
                return
            folder = settings.COOKIE_FOLDER_NAMES[ck["provider"]]
            await self._safe_edit(
                query,
                f"🗑 آیا مطمئن هستید که کوکی <b>{fmt.esc(fmt.cookie_label(ck, True))}</b> از <code>{folder}</code> به‌طور کامل حذف شود؟",
                kb.confirm_kb(f"ck:del_do:{cid}", f"ck:v:{cid}", "🗑 بله، حذف شود"),
            )
            return

        if action == "del_do":
            cid = int(parts[2])
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if not ck:
                await self._safe_edit(query, "❌ کوکی یافت نشد.", kb.cookie_home_kb())
                return
            prov = ck["provider"]
            lbl = fmt.cookie_label(ck, True)
            await self.runtime.cookie_manager.delete_cookie(prov, ck["filename"])
            cookies = await self.runtime.db.list_cookies(prov)
            await self._safe_edit(
                query,
                f"✅ کوکی <b>{fmt.esc(lbl)}</b> با موفقیت حذف شد.",
                kb.cookie_list_kb(prov, cookies, 0),
            )
            return

        if action == "delbr_ask":
            scope = parts[2]
            prov = None if scope == "all" else scope
            cookies = await self.runtime.db.list_cookies(prov)
            broken = [c for c in cookies if c["status"] in ("expired", "error")]
            if not broken:
                await self._safe_edit(
                    query,
                    "✨ هیچ کوکی خراب یا منقضی‌شده‌ای برای حذف وجود ندارد!",
                    kb.cookie_home_kb() if scope == "all" else kb.cookie_list_kb(scope, cookies, 0),
                )
                return
            back_cb = "ck:home" if scope == "all" else f"ck:list:{scope}:0"
            names = ", ".join(fmt.cookie_label(c) for c in broken[:12])
            if len(broken) > 12:
                names += f" و {len(broken) - 12} مورد دیگر"
            await self._safe_edit(
                query,
                f"🧹 <b>{len(broken)} کوکی خراب/منقضی</b> پیدا شد:\n<code>{fmt.esc(names)}</code>\n\n"
                "آیا همه آن‌ها حذف شوند؟",
                kb.confirm_kb(f"ck:delbr_do:{scope}", back_cb, f"🗑 حذف {len(broken)} کوکی خراب"),
            )
            return

        if action == "delbr_do":
            scope = parts[2]
            prov = None if scope == "all" else scope
            removed = await self.runtime.cookie_manager.delete_broken_cookies(prov)
            await self._safe_edit(
                query,
                f"✅ تعداد <b>{len(removed)}</b> کوکی خراب/منقضی با موفقیت حذف شد.",
                kb.cookie_home_kb(),
            )
            return

    # ------------------------------------------------------------------
    # Cookie Health Check Callbacks
    # ------------------------------------------------------------------
    async def _handle_health_cb(self, query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
        parts = data.split(":")
        action = parts[1]
        hc = self.runtime.health_checker

        if action == "home":
            self._clear_input_state(context)
            text = (
                "🩺 <b>سیستم تست سلامت کوکی‌ها</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"با اجرای تست، پرامپت <code>{fmt.esc(settings.HEALTH_CHECK_PROMPT)}</code> به کوکی‌های انتخابی "
                "ارسال می‌شود تا از سالم و فعال بودن آن‌ها مطمئن شوید.\n\n"
                "می‌توانید همه کوکی‌ها (COOKIES1 + COOKIES2 + COOKIES3)، یک پوشه کامل، یا یک یا چند کوکی خاص را تست کنید:"
            )
            await self._safe_edit(query, text, kb.health_home_kb(hc.is_running, hc.last_report is not None))
            return

        if action == "cancel":
            hc.cancel()
            await self._safe_edit(query, "🛑 درخواست لغو تست ارسال شد. پس از پایان کوکی فعلی متوقف می‌شود...", kb.back_to_main_kb())
            return

        if action == "last":
            if not hc.last_report:
                await self._safe_edit(query, "هنوز هیچ تستی اجرا نشده است.", kb.health_home_kb(hc.is_running, False))
                return
            rep = hc.last_report
            nmap = await self._cookie_name_map()
            await self._safe_edit(
                query,
                fmt.format_health_report(rep, in_progress=hc.is_running, name_map=nmap),
                kb.health_running_kb()
                if hc.is_running
                else kb.health_finished_kb(len(rep.failed_targets), len(rep.all_unhealthy_targets)),
            )
            return

        if action == "pick":
            prov = parts[2]
            page = int(parts[3]) if len(parts) > 3 else 0
            await self._show_health_picker(query, context, prov, page)
            return

        if action == "tg":
            cid = int(parts[2])
            page = int(parts[3])
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if not ck:
                return
            selected: Set[Tuple[str, str]] = context.user_data.setdefault("hc_selected", set())
            key = (ck["provider"], ck["filename"])
            if key in selected:
                selected.remove(key)
            else:
                selected.add(key)
            await self._show_health_picker(query, context, ck["provider"], page)
            return

        if action == "selpg":
            prov = parts[2]
            page = int(parts[3])
            cookies = await self.runtime.db.list_cookies(prov)
            chunk = cookies[page * 10 : (page + 1) * 10]
            selected = context.user_data.setdefault("hc_selected", set())
            for ck in chunk:
                selected.add((ck["provider"], ck["filename"]))
            await self._show_health_picker(query, context, prov, page)
            return

        if action == "clr":
            prov = parts[2]
            page = int(parts[3])
            context.user_data["hc_selected"] = set()
            await self._show_health_picker(query, context, prov, page)
            return

        if action == "one":
            cid = int(parts[2])
            ck = await self.runtime.db.get_cookie_by_id(cid)
            if not ck:
                await self._safe_edit(query, "❌ کوکی یافت نشد.", kb.cookie_home_kb())
                return
            await self._launch_health_check(query, scope="custom", custom_targets=[(ck["provider"], ck["filename"])])
            return

        if action == "run":
            scope = parts[2]
            await self._launch_health_check(query, scope=scope)
            return

        if action == "run_sel":
            selected = sorted(context.user_data.get("hc_selected", set()))
            if not selected:
                await self._safe_edit(query, "⚠️ هیچ کوکی‌ای انتخاب نشده است.", kb.health_home_kb(hc.is_running, hc.last_report is not None))
                return
            context.user_data["hc_selected"] = set()
            await self._launch_health_check(query, scope="custom", custom_targets=selected)
            return

        if action == "retest_failed":
            if not hc.last_report or not hc.last_report.all_unhealthy_targets:
                await self._safe_edit(query, "کوکی ناموفقی در آخرین تست وجود ندارد.", kb.health_home_kb(hc.is_running, hc.last_report is not None))
                return
            targets = list(hc.last_report.all_unhealthy_targets)
            await self._launch_health_check(query, scope="custom", custom_targets=targets)
            return

        if action == "retest_broken":
            all_cookies = await self.runtime.db.list_cookies()
            targets = [(c["provider"], c["filename"]) for c in all_cookies if c["status"] in ("expired", "error")]
            if not targets:
                await self._safe_edit(query, "✨ هیچ کوکی منقضی یا خرابی برای تست مجدد وجود ندارد.", kb.cookie_home_kb())
                return
            await self._launch_health_check(query, scope="custom", custom_targets=targets)
            return

        if action == "del_failed_ask":
            if not hc.last_report or not hc.last_report.failed_targets:
                await self._safe_edit(query, "کوکی خرابی برای حذف وجود ندارد.", kb.health_home_kb(hc.is_running, hc.last_report is not None))
                return
            failed = hc.last_report.failed_targets
            preview = ", ".join(f"{settings.COOKIE_FOLDER_NAMES[p]}/{f}" for p, f in failed[:10])
            if len(failed) > 10:
                preview += f" و {len(failed) - 10} مورد دیگر"
            await self._safe_edit(
                query,
                f"🗑 آیا مطمئن هستید که <b>{len(failed)} کوکی خراب/منقضی</b> زیر حذف شوند؟\n\n<code>{fmt.esc(preview)}</code>",
                kb.confirm_kb("hc:del_failed_do", "hc:last", f"🗑 حذف {len(failed)} کوکی"),
            )
            return

        if action == "del_failed_do":
            if not hc.last_report:
                return
            deleted_pairs: Set[Tuple[str, str]] = set()
            for prov, fname in list(hc.last_report.failed_targets):
                if await self.runtime.cookie_manager.delete_cookie(prov, fname):
                    deleted_pairs.add((prov, fname))
            if deleted_pairs:
                hc.last_report.results = [
                    r for r in hc.last_report.results if (r["provider"], r["filename"]) not in deleted_pairs
                ]
            await self._safe_edit(
                query,
                f"✅ تعداد <b>{len(deleted_pairs)}</b> کوکی خراب با موفقیت حذف شد.",
                kb.health_home_kb(hc.is_running, bool(hc.last_report.results)),
            )
            return

    async def _show_health_picker(
        self,
        query: Any,
        context: ContextTypes.DEFAULT_TYPE,
        provider: str,
        page: int,
    ) -> None:
        await self.runtime.cookie_manager.sync_provider(provider)
        cookies = await self.runtime.db.list_cookies(provider)
        selected: Set[Tuple[str, str]] = context.user_data.setdefault("hc_selected", set())
        folder = settings.COOKIE_FOLDER_NAMES[provider]
        await self._safe_edit(
            query,
            f"🎯 <b>انتخاب کوکی برای تست سلامت — <code>{folder}</code></b>\n"
            f"تعداد انتخاب‌شده تا این لحظه: <b>{len(selected)}</b>\n\n"
            "می‌توانید یک یا چند کوکی (حتی ترکیبی از COOKIES1، COOKIES2 و COOKIES3) انتخاب کنید و دکمه «شروع تست» را بزنید:",
            kb.health_picker_kb(provider, cookies, selected, page),
        )

    async def _launch_health_check(
        self,
        query: Any,
        scope: str,
        custom_targets: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        hc = self.runtime.health_checker
        if hc.is_running:
            await self._safe_edit(
                query,
                "⚠️ یک تست سلامت هم‌اکنون در حال اجرا است. می‌توانید آن را لغو کنید یا منتظر پایان آن بمانید.",
                kb.health_running_kb(),
            )
            return

        label, targets = await hc.resolve_targets(scope, custom_targets)
        if not targets:
            await self._safe_edit(
                query,
                f"⚠️ هیچ کوکی‌ای در محدوده «{fmt.esc(label)}» پیدا نشد.",
                kb.health_home_kb(False, hc.last_report is not None),
            )
            return

        await self._safe_edit(
            query,
            f"⏳ <b>شروع تست سلامت...</b>\n"
            f"• محدوده: <b>{fmt.esc(label)}</b>\n"
            f"• تعداد کوکی: <b>{len(targets)}</b>\n"
            f"• پرامپت ارسالی: <code>{fmt.esc(settings.HEALTH_CHECK_PROMPT)}</code>\n\n"
            "لطفاً صبر کنید، گزارش به‌صورت زنده آپدیت می‌شود...",
            kb.health_running_kb(),
        )

        last_edit_ts = 0.0
        name_map = await self._cookie_name_map()

        async def _on_progress(report: HealthCheckReport, _last_res: Optional[Dict[str, Any]]) -> None:
            nonlocal last_edit_ts
            now = time.monotonic()
            if (now - last_edit_ts) >= 1.5 or report.completed == report.total:
                last_edit_ts = now
                await self._safe_edit(
                    query,
                    fmt.format_health_report(report, in_progress=True, name_map=name_map),
                    kb.health_running_kb(),
                )

        async def _runner() -> None:
            try:
                report = await hc.run(
                    scope=scope,
                    custom_targets=custom_targets,
                    prompt=settings.HEALTH_CHECK_PROMPT,
                    on_progress=_on_progress,
                )
                await self._safe_edit(
                    query,
                    fmt.format_health_report(report, in_progress=False, name_map=name_map),
                    kb.health_finished_kb(len(report.failed_targets), len(report.all_unhealthy_targets)),
                )

                if len(report.results) > 35 and query.message:
                    buf = io.StringIO()
                    buf.write(f"Health Check Report: {report.scope_label}\n")
                    buf.write(f"Prompt: {report.prompt}\n")
                    buf.write(
                        f"Healthy={report.healthy} Exhausted={report.exhausted} Expired={report.expired} Errors={report.errors}\n\n"
                    )
                    for r in report.results:
                        folder = settings.COOKIE_FOLDER_NAMES.get(r["provider"], r["provider"])
                        disp = name_map.get((r["provider"], r["filename"]), "")
                        lbl = f"{disp} ({r['filename']})" if disp else r["filename"]
                        buf.write(
                            f"[{r['status'].upper():9s}] {folder}/{lbl} ({r['latency_ms']}ms) "
                            f"reply={r.get('response_preview', '')} err={r.get('error', '')}\n"
                        )
                    doc = io.BytesIO(buf.getvalue().encode("utf-8"))
                    doc.name = "health_check_report.txt"
                    await query.message.reply_document(document=doc, caption="📄 گزارش کامل تست سلامت کوکی‌ها")

            except Exception as e:
                logger.exception("Health check background task failed: %s", e)
                await self._safe_edit(
                    query,
                    f"❌ خطا هنگام اجرای تست سلامت: {fmt.esc(e)}",
                    kb.health_home_kb(False, hc.last_report is not None),
                )

        self._hc_task = asyncio.create_task(_runner(), name="telegram-health-check")

    # ------------------------------------------------------------------
    # Settings, PIN & Authorized Users Callbacks
    # ------------------------------------------------------------------
    async def _handle_settings_cb(self, query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
        parts = data.split(":")
        action = parts[1]

        async def _get_bool(key: str, default: bool) -> bool:
            v = await self.runtime.db.get_setting(key)
            if v is None:
                return default
            return v.strip().lower() in ("1", "true", "yes", "on")

        async def _render_settings_home(prefix: str = "") -> None:
            c_hl = await _get_bool("claude_headless", settings.CLAUDE_HEADLESS)
            d_hl = await _get_bool("deepseek_headless", settings.DEEPSEEK_HEADLESS)
            g_hl = await _get_bool("gemini_headless", settings.GEMINI_HEADLESS)
            base_url = await self.runtime.get_base_url()
            cur_pin = await self.runtime.db.get_bot_pin(settings.BOT_PIN)
            users = await self.runtime.db.list_authorized_users()
            text = (
                f"{prefix}"
                "⚙️ <b>تنظیمات سیستم و امنیت</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"🔑 پین ورود فعلی: <code>{fmt.esc(cur_pin)}</code>\n"
                f"👥 تعداد کاربران واردشده: <b>{len(users)}</b>\n"
                f"🌐 آدرس عمومی سرور: <code>{fmt.esc(base_url)}</code>\n"
                f"🔌 پورت سرور اصلی: <code>{settings.API_PORT}</code>\n"
                f"📂 پوشه‌ها: <code>COOKIES1</code> (Claude) | <code>COOKIES2</code> (DeepSeek) | <code>COOKIES3</code> (Gemini)"
            )
            await self._safe_edit(query, text, kb.settings_kb(c_hl, d_hl, g_hl))

        if action == "home":
            self._clear_input_state(context)
            await _render_settings_home()
            return

        if action == "tog":
            key = parts[2]
            defaults = {
                "claude_headless": settings.CLAUDE_HEADLESS,
                "deepseek_headless": settings.DEEPSEEK_HEADLESS,
                "gemini_headless": settings.GEMINI_HEADLESS,
            }
            cur = await _get_bool(key, defaults.get(key, True))
            await self.runtime.db.set_setting(key, "false" if cur else "true")
            await _render_settings_home("✅ تنظیمات مرورگر ذخیره شد.\n\n")
            return

        if action == "set_url":
            context.user_data["input_mode"] = "cfg_base_url"
            cur = await self.runtime.get_base_url()
            await self._safe_edit(
                query,
                f"🌐 آدرس عمومی فعلی: <code>{fmt.esc(cur)}</code>\n\n"
                "آدرس جدید سرور را ارسال کنید (مثلاً <code>http://1.2.3.4:8000</code> یا <code>https://api.example.com</code>):",
                kb.cancel_input_kb("cfg:home"),
            )
            return

        if action == "set_pin":
            context.user_data["input_mode"] = "cfg_set_pin"
            cur_pin = await self.runtime.db.get_bot_pin(settings.BOT_PIN)
            await self._safe_edit(
                query,
                f"🔑 پین ورود فعلی: <code>{fmt.esc(cur_pin)}</code>\n\n"
                "پین جدید دلخواه را ارسال کنید (حداقل ۴ کاراکتر، بدون فاصله):",
                kb.cancel_input_kb("cfg:home"),
            )
            return

        if action == "logout_self":
            uid = query.from_user.id
            await self.runtime.db.revoke_user(uid)
            self._clear_input_state(context)
            context.user_data["awaiting_pin"] = True
            await self._safe_edit(
                query,
                "🔒 نشست شما قفل شد. برای ورود مجدد، <b>پین ورود</b> را ارسال کنید یا <code>/start</code> بزنید.",
                None,
            )
            return

        if action == "admins":
            users = await self.runtime.db.list_authorized_users()
            lines = [
                "👥 <b>کاربران مجاز (واردشده با پین)</b>",
                "━━━━━━━━━━━━━━━━━━",
            ]
            if not users:
                lines.append("هنوز کاربری در لیست ثبت نشده است.")
            else:
                for u in users:
                    uname = f"@{u['username']}" if u.get("username") else "-"
                    fname = u.get("full_name") or "-"
                    lines.append(f"• <code>{u['user_id']}</code> | {fmt.esc(fname)} ({fmt.esc(uname)})")
            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("➖ حذف دسترسی یک کاربر", callback_data="cfg:adm_del"),
                        InlineKeyboardButton("🚪 خروج همه کاربران دیگر", callback_data="cfg:kick_others"),
                    ],
                    [InlineKeyboardButton("⬅️ تنظیمات", callback_data="cfg:home")],
                ]
            )
            await self._safe_edit(query, "\n".join(lines), markup)
            return

        if action == "adm_del":
            context.user_data["input_mode"] = "cfg_adm_del"
            await self._safe_edit(
                query,
                "➖ آیدی عددی تلگرام کاربری که می‌خواهید دسترسی‌اش قطع شود را ارسال کنید:",
                kb.cancel_input_kb("cfg:admins"),
            )
            return

        if action == "kick_others":
            removed = await self.runtime.db.revoke_other_users(query.from_user.id)
            await self._safe_edit(
                query,
                f"🚪 دسترسی <b>{removed}</b> کاربر دیگر لغو شد (برای ورود مجدد باید پین بزنند).",
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ تنظیمات", callback_data="cfg:home")]]),
            )
            return

    # ------------------------------------------------------------------
    # Shared Cookie Save Helper (Used for both Documents & Pasted F12/JSON Text)
    # ------------------------------------------------------------------
    async def _save_uploaded_cookie(
        self,
        message: Any,
        context: ContextTypes.DEFAULT_TYPE,
        provider: str,
        raw_content: str | bytes,
        preferred_filename: Optional[str] = None,
    ) -> None:
        display_name = (context.user_data.get("cookie_upload_name") or "").strip()
        try:
            record, meta = await self.runtime.cookie_manager.add_cookie(
                provider=provider,
                raw_content=raw_content,
                preferred_filename=preferred_filename,
                display_name=display_name or None,
            )
            folder = settings.COOKIE_FOLDER_NAMES[provider]
            fmt_label = SOURCE_FORMAT_LABELS.get(meta.get("source_format", ""), meta.get("source_format", ""))
            # Clear single-use custom name so a second cookie uploaded next doesn't silently duplicate the same label
            context.user_data["cookie_upload_name"] = ""
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton('🩺 تست سلامت همین کوکی ("hi")', callback_data=f"hc:one:{record['id']}")],
                    [
                        InlineKeyboardButton("🏷 تغییر نام کوکی", callback_data=f"ck:ren:{record['id']}"),
                        InlineKeyboardButton("➕ افزودن کوکی بعدی", callback_data=f"ck:add:{provider}"),
                    ],
                    [InlineKeyboardButton(f"📂 مشاهده همه کوکی‌های {folder}", callback_data=f"ck:list:{provider}:0")],
                ]
            )
            extra_warn = ""
            if provider == "deepseek" and not meta.get("has_deepseek_user_token"):
                extra_warn = (
                    "\n⚠️ <b>هشدار مهم DeepSeek:</b> کلید <code>userToken</code> در این کوکی پیدا نشد! "
                    "اگر تست سلامت منقضی زد، کلید <code>userToken</code> را از بخش "
                    "<b>F12 ▸ Application ▸ Local Storage ▸ chat.deepseek.com</b> کپی کنید و همراه جدول Cookies بفرستید.\n"
                )
            await message.reply_text(
                f"✅ <b>کوکی با موفقیت ذخیره و فعال شد!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• نام کوکی: <b>{fmt.esc(fmt.cookie_label(record))}</b>\n"
                f"• مسیر فایل: <code>{folder}/{fmt.esc(record['filename'])}</code>\n"
                f"• فرمت تشخیص داده‌شده: <b>{fmt.esc(fmt_label)}</b>\n"
                f"• تعداد آیتم کوکی: <code>{meta['cookie_count']}</code>\n"
                f"• دامنه‌ها: <code>{fmt.esc(', '.join(meta['domains']) or '-')}</code>"
                f"{extra_warn}\n\n"
                "می‌توانید همین الان با دکمه زیر تست سلامت <code>hi</code> بگیرید:",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except CookieValidationError as e:
            await message.reply_text(f"❌ ورودی کوکی نامعتبر است:\n<i>{fmt.esc(e)}</i>", parse_mode=ParseMode.HTML)
        except Exception as e:
            await message.reply_text(f"❌ خطا در ذخیره کوکی: {fmt.esc(e)}", parse_mode=ParseMode.HTML)

    # ------------------------------------------------------------------
    # Document Upload Handler
    # ------------------------------------------------------------------
    async def on_document(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.message.document:
            return
        if not await self._is_authorized(update):
            await self._prompt_pin(update, context)
            return

        mode = context.user_data.get("input_mode")
        prov = context.user_data.get("cookie_upload_provider")

        if mode != "cookie_upload" or prov not in ("claude", "deepseek", "gemini"):
            await update.message.reply_text(
                "ℹ️ برای افزودن کوکی، ابتدا دکمه <b>➕ افزودن کوکی</b> را بزنید و سرویس مقصد را انتخاب کنید.",
                parse_mode=ParseMode.HTML,
                reply_markup=kb.add_cookie_provider_kb(),
            )
            return

        doc = update.message.document
        if doc.file_size and doc.file_size > 5 * 1024 * 1024:
            await update.message.reply_text("❌ حجم فایل نباید بیشتر از ۵ مگابایت باشد.")
            return

        tg_file = await doc.get_file()
        raw_bytes = await tg_file.download_as_bytearray()
        await self._save_uploaded_cookie(
            message=update.message,
            context=context,
            provider=prov,
            raw_content=bytes(raw_bytes),
            preferred_filename=doc.file_name,
        )

    # ------------------------------------------------------------------
    # Text Input Handler (PIN Gate, Add Cookie, Wizard, Limits, Settings)
    # ------------------------------------------------------------------
    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.message.text:
            return

        # Enforce PIN gate for all unauthorized users
        if not await self._is_authorized(update):
            await self._handle_pin_attempt(update, context)
            return

        text = update.message.text.strip()
        mode: Optional[str] = context.user_data.get("input_mode")

        if not mode:
            await update.message.reply_text(
                await self._main_menu_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=kb.main_menu_kb(),
            )
            return

        # --- Add Cookie Step 1: Set custom cookie name ---
        if mode == "cookie_set_name":
            prov = context.user_data.get("cookie_upload_provider")
            if prov not in ("claude", "deepseek", "gemini"):
                self._clear_input_state(context)
                return
            if len(text) > 64:
                await update.message.reply_text("⚠️ نام کوکی نباید بیشتر از ۶۴ کاراکتر باشد. دوباره ارسال کنید:")
                return
            context.user_data["cookie_upload_name"] = text
            context.user_data["input_mode"] = "cookie_upload"
            folder = settings.COOKIE_FOLDER_NAMES[prov]
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(f"✅ اتمام و مشاهده {folder}", callback_data=f"ck:list:{prov}:0")],
                    [InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main")],
                ]
            )
            await update.message.reply_text(
                fmt.format_cookie_f12_guide(prov, text),
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            return

        # --- Add Cookie Step 2: Receive pasted F12 DevTools / JSON / key=value ---
        if mode == "cookie_upload":
            prov = context.user_data.get("cookie_upload_provider")
            if prov in ("claude", "deepseek", "gemini"):
                await self._save_uploaded_cookie(
                    message=update.message,
                    context=context,
                    provider=prov,
                    raw_content=text,
                )
            return

        # --- Rename Existing Cookie ---
        if mode.startswith("cookie_rename:"):
            cid = int(mode.split(":")[1])
            new_name = "" if text == "-" else text[:64]
            updated = await self.runtime.db.rename_cookie_by_id(cid, new_name)
            self._clear_input_state(context)
            if updated:
                info = await self.runtime.cookie_manager.inspect_cookie_file(updated["provider"], updated["filename"])
                await update.message.reply_text(
                    "✅ نام کوکی بروزرسانی شد.\n\n" + fmt.format_cookie_detail(updated, info),
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb.cookie_detail_kb(updated),
                )
            else:
                await update.message.reply_text("❌ کوکی یافت نشد.", reply_markup=kb.cookie_home_kb())
            return

        # --- API Creation Wizard Text Steps ---
        wiz: Dict[str, Any] = context.user_data.setdefault("wizard", {})

        if mode == "wiz_name":
            if len(text) < 2 or len(text) > 64:
                await update.message.reply_text("⚠️ نام باید بین ۲ تا ۶۴ کاراکتر باشد. دوباره ارسال کنید:")
                return
            wiz["name"] = text
            context.user_data.pop("input_mode", None)
            await update.message.reply_text(
                f"➕ <b>ساخت API جدید — مرحله ۲ از ۶</b>\n\n"
                f"نام: <b>{fmt.esc(text)}</b>\n\n"
                "سرویس هوش مصنوعی این API را انتخاب کنید:",
                parse_mode=ParseMode.HTML,
                reply_markup=kb.wizard_provider_kb(),
            )
            return

        if mode == "wiz_slug":
            wiz["slug"] = slugify(text)
            context.user_data.pop("input_mode", None)
            await update.message.reply_text(
                f"➕ <b>ساخت API جدید — مرحله ۴ از ۶</b>\n\n"
                f"مسیر انتخاب‌شده: <code>{fmt.esc(wiz['slug'])}</code>\n\n"
                f"🔢 <b>سقف کل درخواست‌ها (Total Limit)</b> را انتخاب کنید:",
                parse_mode=ParseMode.HTML,
                reply_markup=kb.wizard_total_limit_kb(),
            )
            return

        num_text = normalize_digits(text)

        if mode == "wiz_total_limit":
            if not num_text.isdigit():
                await update.message.reply_text("⚠️ لطفاً فقط یک عدد صحیح غیرمنفی ارسال کنید (مثلاً <code>100</code> یا <code>0</code>):", parse_mode=ParseMode.HTML)
                return
            val = int(num_text)
            wiz["total_limit"] = val if val > 0 else None
            context.user_data.pop("input_mode", None)
            await update.message.reply_text(
                f"➕ <b>ساخت API جدید — مرحله ۵ از ۶</b>\n\n"
                f"سقف کل: <b>{fmt.fmt_limit(wiz['total_limit'])}</b>\n\n"
                f"⏰ <b>محدودیت ساعتی (Hourly Limit)</b> را انتخاب کنید:",
                parse_mode=ParseMode.HTML,
                reply_markup=kb.wizard_hourly_limit_kb(),
            )
            return

        if mode == "wiz_hourly_limit":
            if not num_text.isdigit():
                await update.message.reply_text("⚠️ لطفاً فقط یک عدد صحیح غیرمنفی ارسال کنید (مثلاً <code>10</code> یا <code>0</code>):", parse_mode=ParseMode.HTML)
                return
            val = int(num_text)
            wiz["hourly_limit"] = val if val > 0 else None
            context.user_data.pop("input_mode", None)
            await update.message.reply_text(
                f"➕ <b>ساخت API جدید — مرحله ۶ از ۶</b>\n\n"
                f"سقف کل: <b>{fmt.fmt_limit(wiz.get('total_limit'))}</b>\n"
                f"لیمیت ساعتی: <b>{fmt.fmt_limit(wiz.get('hourly_limit'))}</b>\n\n"
                f"🔐 وضعیت احراز هویت با کلید API را انتخاب کنید:",
                parse_mode=ParseMode.HTML,
                reply_markup=kb.wizard_auth_kb(),
            )
            return

        if mode == "wiz_dedicated_port":
            if not num_text.isdigit():
                await update.message.reply_text("⚠️ شماره پورت باید عدد باشد (مثلاً <code>8001</code>):", parse_mode=ParseMode.HTML)
                return
            port = int(num_text)
            if port < 1024 or port > 65535 or port == settings.API_PORT:
                await update.message.reply_text(
                    f"⚠️ پورت باید بین 1024 تا 65535 و غیر از پورت اصلی ({settings.API_PORT}) باشد."
                )
                return
            wiz["dedicated_port"] = port
            await self._finalize_wizard(update.message, context, is_query=False)
            return

        # --- API Exact Limit Input ---
        if mode.startswith("api_limit_exact:"):
            _, aid_s, field = mode.split(":")
            aid = int(aid_s)
            if not num_text.isdigit():
                await update.message.reply_text("⚠️ لطفاً یک عدد صحیح ارسال کنید (<code>0</code> برای نامحدود):", parse_mode=ParseMode.HTML)
                return
            val = int(num_text)
            await self.runtime.db.adjust_api_limit(aid, field, absolute=val, unlimited=(val == 0))
            self._clear_input_state(context)
            api = await self.runtime.db.get_api_by_id(aid)
            if api:
                snap = await self.runtime.quota_guard.get_quota_snapshot(api)
                used_map = {
                    "total_limit": snap["total_used"],
                    "hourly_limit": snap["hourly_used"],
                    "daily_limit": snap["daily_used"],
                    "minute_limit": snap["minute_used"],
                }
                lbl = LIMIT_FIELD_LABELS.get(field, field)
                bar = fmt.progress_bar(used_map.get(field, 0), api.get(field))
                await update.message.reply_text(
                    f"✅ <b>{lbl}</b> برای <b>{fmt.esc(api['name'])}</b> به <b>{fmt.fmt_limit(api.get(field))}</b> تغییر یافت.\n"
                    f"• مصرف فعلی: <code>{bar}</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb.api_limit_tuner_kb(aid, field),
                )
            return

        # --- API Custom Freeze Duration (minutes) ---
        if mode.startswith("api_freeze_custom:"):
            aid = int(mode.split(":")[1])
            if not num_text.isdigit() or int(num_text) <= 0:
                await update.message.reply_text("⚠️ لطفاً تعداد دقیقه را به‌صورت عدد مثبت ارسال کنید (مثلاً <code>45</code>):", parse_mode=ParseMode.HTML)
                return
            minutes = int(num_text)
            await self.runtime.db.freeze_api(aid, duration_seconds=minutes * 60)
            self._clear_input_state(context)
            api, detail = await self._render_api_detail_text(aid)
            if api:
                await update.message.reply_text(
                    f"❄️ API به مدت <b>{minutes} دقیقه</b> فریز شد.\n\n{detail}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb.api_detail_kb(api),
                    disable_web_page_preview=True,
                )
            return

        # --- API Edit Field ---
        if mode.startswith("api_edit_field:"):
            _, aid_s, field = mode.split(":")
            aid = int(aid_s)
            try:
                val: Any = text
                if field == "max_prompt_length":
                    if not num_text.isdigit():
                        await update.message.reply_text("⚠️ لطفاً یک عدد صحیح ارسال کنید (<code>0</code> برای نامحدود):", parse_mode=ParseMode.HTML)
                        return
                    val = int(num_text) if int(num_text) > 0 else None
                elif field == "notes" and text == "-":
                    val = ""
                updated = await self.runtime.db.update_api(aid, **{field: val})
                self._clear_input_state(context)
                if updated:
                    await update.message.reply_text(
                        "✅ تغییرات با موفقیت ذخیره شد.",
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb.api_edit_settings_kb(updated),
                    )
            except Exception as e:
                await update.message.reply_text(f"❌ خطا: {fmt.esc(e)}", parse_mode=ParseMode.HTML)
            return

        # --- API Edit Dedicated Port ---
        if mode.startswith("api_edit_port:"):
            aid = int(mode.split(":")[1])
            if not num_text.isdigit():
                await update.message.reply_text("⚠️ عدد پورت یا <code>0</code> برای حذف پورت ارسال کنید:", parse_mode=ParseMode.HTML)
                return
            new_port = int(num_text)
            if new_port == 0:
                new_port_opt: Optional[int] = None
            elif new_port < 1024 or new_port > 65535 or new_port == settings.API_PORT:
                await update.message.reply_text(
                    f"⚠️ پورت باید بین 1024 تا 65535 و غیر از پورت اصلی ({settings.API_PORT}) باشد."
                )
                return
            else:
                new_port_opt = new_port

            api = await self.runtime.db.get_api_by_id(aid)
            if not api:
                self._clear_input_state(context)
                return
            old_port = api.get("dedicated_port")
            try:
                updated = await self.runtime.db.update_api(aid, dedicated_port=new_port_opt)
                await self.runtime.server_manager.sync_port(aid, old_port, new_port_opt)
                self._clear_input_state(context)
                assert updated is not None
                msg = (
                    f"✅ پورت اختصاصی روی <code>{new_port_opt}</code> راه‌اندازی شد!"
                    if new_port_opt
                    else "✅ پورت اختصاصی متوقف و حذف شد."
                )
                await update.message.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=kb.api_edit_settings_kb(updated))
            except Exception as e:
                await self.runtime.db.update_api(aid, dedicated_port=old_port)
                await update.message.reply_text(f"❌ خطا در تغییر پورت: {fmt.esc(e)}", parse_mode=ParseMode.HTML)
            return

        # --- Settings Text Inputs ---
        if mode == "cfg_base_url":
            if not (text.startswith("http://") or text.startswith("https://")):
                await update.message.reply_text("⚠️ آدرس باید با <code>http://</code> یا <code>https://</code> شروع شود.", parse_mode=ParseMode.HTML)
                return
            await self.runtime.db.set_setting("public_base_url", text.rstrip("/"))
            self._clear_input_state(context)
            await update.message.reply_text(
                f"✅ آدرس عمومی سرور به <code>{fmt.esc(text.rstrip('/'))}</code> تغییر یافت.",
                parse_mode=ParseMode.HTML,
                reply_markup=kb.back_to_main_kb(),
            )
            return

        if mode == "cfg_set_pin":
            if len(text) < 4 or " " in text:
                await update.message.reply_text("⚠️ پین باید حداقل ۴ کاراکتر و بدون فاصله باشد. دوباره ارسال کنید:")
                return
            await self.runtime.db.set_bot_pin(text)
            self._clear_input_state(context)
            await update.message.reply_text(
                f"✅ پین ورود ربات به <code>{fmt.esc(text)}</code> تغییر یافت.",
                parse_mode=ParseMode.HTML,
                reply_markup=kb.back_to_main_kb(),
            )
            return

        if mode == "cfg_adm_del":
            if not num_text.lstrip("-").isdigit():
                await update.message.reply_text("⚠️ لطفاً فقط آیدی عددی تلگرام را وارد کنید.")
                return
            ok = await self.runtime.db.revoke_user(int(num_text))
            self._clear_input_state(context)
            msg = "✅ دسترسی کاربر لغو شد." if ok else "⚠️ این آیدی در لیست کاربران مجاز یافت نشد."
            await update.message.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=kb.back_to_main_kb())
            return
