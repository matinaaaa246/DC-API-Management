import datetime
import html
import time
from typing import Any, Dict, List, Optional

from app.config import settings
from app.health_checker import HealthCheckReport


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def cookie_label(cookie: Dict[str, Any], include_filename: bool = False) -> str:
    dn = (cookie.get("display_name") or "").strip()
    fn = cookie["filename"]
    if dn:
        return f"{dn} ({fn})" if include_filename else dn
    return fn


def fmt_limit(val: Optional[int]) -> str:
    if val is None or val <= 0:
        return "♾ نامحدود"
    return str(val)


def progress_bar(used: int, limit: Optional[int], width: int = 10) -> str:
    if limit is None or limit <= 0:
        return f"{used} / ♾"
    ratio = min(1.0, max(0.0, used / max(1, limit)))
    filled = int(round(ratio * width))
    bar = "█" * filled + "░" * (width - filled)
    pct = int(ratio * 100)
    return f"[{bar}] {used}/{limit} ({pct}%)"


def fmt_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "نامشخص"
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts: List[str] = []
    if days:
        parts.append(f"{days} روز")
    if hours:
        parts.append(f"{hours} ساعت")
    if mins:
        parts.append(f"{mins} دقیقه")
    if not parts or (days == 0 and hours == 0 and mins < 2):
        parts.append(f"{secs} ثانیه")
    return " و ".join(parts)


def fmt_time_ago(ts: Optional[float]) -> str:
    if not ts:
        return "هرگز"
    diff = max(0, int(time.time() - ts))
    if diff < 60:
        return f"{diff} ثانیه پیش"
    if diff < 3600:
        return f"{diff // 60} دقیقه پیش"
    if diff < 86400:
        return f"{diff // 3600} ساعت پیش"
    dt = datetime.datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m-%d %H:%M")


def api_status_badge(api: Dict[str, Any]) -> str:
    st = api.get("status", "active")
    if st == "active":
        return "🟢 فعال (وصل)"
    if st == "disabled":
        return "🔴 غیرفعال (قطع)"
    if st == "frozen":
        fu = api.get("frozen_until")
        if fu:
            rem = max(0, fu - time.time())
            return f"❄️ فریز موقت ({fmt_duration(rem)} مانده)"
        return "❄️ فریز موقت (دستی)"
    return esc(st)


def api_status_emoji(status: str) -> str:
    return {"active": "🟢", "disabled": "🔴", "frozen": "❄️"}.get(status, "⚪")


def provider_short_badge(provider: str) -> str:
    return {
        "claude": "🟠 Claude [COOKIES1]",
        "deepseek": "🔵 DeepSeek [COOKIES2]",
        "gemini": "🟢 Gemini [COOKIES3]",
        "all": "🟣 همه سرویس‌ها (Claude + DeepSeek + Gemini)",
        "both": "🟣 همه سرویس‌ها (Claude + DeepSeek + Gemini)",
    }.get(provider, esc(provider))


def cookie_status_emoji(cookie: Dict[str, Any]) -> str:
    if not cookie.get("is_enabled", True):
        return "⏸️"
    st = cookie.get("status", "unknown")
    if st == "exhausted" and cookie.get("exhausted_until", 0) <= time.time():
        st = "healthy"
    return {
        "healthy": "✅",
        "exhausted": "⏳",
        "expired": "🔑",
        "error": "❌",
        "unknown": "❔",
    }.get(st, "❔")


def cookie_status_label(cookie: Dict[str, Any]) -> str:
    if not cookie.get("is_enabled", True):
        return "⏸️ غیرفعال (دستی)"
    st = cookie.get("status", "unknown")
    now = time.time()
    if st == "exhausted":
        rem = cookie.get("exhausted_until", 0) - now
        if rem > 0:
            return f"⏳ محدودیت موقت ({fmt_duration(rem)} مانده)"
        return "✅ سالم (آزاد شده)"
    return {
        "healthy": "✅ سالم و فعال",
        "expired": "🔑 منقضی شده (نیاز به تعویض)",
        "error": "❌ خطادار / خراب",
        "unknown": "❔ تست نشده",
    }.get(st, esc(st))


def format_cookie_f12_guide(provider: str, display_name: str = "") -> str:
    folder = settings.COOKIE_FOLDER_NAMES[provider]
    name_line = f"🏷 نام انتخابی کوکی: <b>{esc(display_name)}</b>\n" if display_name else "🏷 نام کوکی: <i>خودکار</i>\n"

    if provider == "gemini":
        guide = (
            "📘 <b>دفترچه راهنمای دقیق استخراج کوکی Gemini از کروم (F12):</b>\n"
            "1️⃣ در یک پنجره <b>Incognito (ناشناس)</b> وارد <code>https://gemini.google.com/app</code> شوید و لاگین کنید.\n"
            "2️⃣ کلید <b>F12</b> را بزنید ▸ تب <b>Application</b> ▸ از منوی چپ <b>Storage ▸ Cookies ▸ https://gemini.google.com</b>.\n"
            "3️⃣ تمام ردیف‌های جدول کوکی را انتخاب و کپی کرده و همینجا بفرستید (بعد پنجره Incognito را ببندید تا توکن چرخش نکند).\n\n"
            "🔑 <b>نام فیلدهای ضروری و مهم در جدول Cookies جمنای:</b>\n"
            "• <code>__Secure-1PSID</code> | <code>__Secure-1PSIDTS</code> | <code>__Secure-1PSIDCC</code> <i>(ضروری)</i>\n"
            "• <code>__Secure-3PSID</code> | <code>__Secure-3PSIDTS</code> | <code>__Secure-3PSIDCC</code>\n"
            "• <code>__Secure-1PAPISID</code> | <code>SAPISID</code> | <code>APISID</code> | <code>SID</code> | <code>HSID</code> | <code>SSID</code>\n"
            "• <code>OSID</code> | <code>__Secure-OSID</code> | <code>COMPASS</code> <i>(دامنه gemini.google.com)</i>"
        )
    elif provider == "claude":
        guide = (
            "📘 <b>دفترچه راهنمای دقیق استخراج کوکی Claude از کروم (F12):</b>\n"
            "1️⃣ وارد سایت <code>https://claude.ai</code> شوید (لاگین باشید).\n"
            "2️⃣ کلید <b>F12</b> را بزنید ▸ تب <b>Application</b> ▸ از منوی چپ <b>Storage ▸ Cookies ▸ https://claude.ai</b>.\n"
            "3️⃣ تمام ردیف‌های جدول Cookies را انتخاب و کپی کرده و همینجا بفرستید.\n\n"
            "🔑 <b>نام فیلدهای ضروری و مهم در جدول Cookies کلاد:</b>\n"
            "• <code>sessionKey</code> و <code>sessionKeyV3</code> <i>(اصلی و ضروری — با <code>sk-ant-sid02-...</code> شروع می‌شود)</i>\n"
            "• <code>routingHint</code> <i>(ضروری — با <code>sk-ant-rh-...</code> شروع می‌شود)</i>\n"
            "• <code>lastActiveOrg</code> <i>(شناسه سازمان/اکانت)</i>\n"
            "• <code>cf_clearance</code> | <code>__cf_bm</code> | <code>_cfuvid</code> <i>(بسیار مهم برای عبور بدون خطا)</i>\n"
            "• <code>anthropic-device-id</code> | <code>activitySessionId</code> | <code>ion-vk</code>"
        )
    else:
        guide = (
            "📘 <b>دفترچه راهنمای دقیق استخراج کوکی DeepSeek از کروم (F12):</b>\n"
            "1️⃣ وارد سایت <code>https://chat.deepseek.com</code> شوید (لاگین باشید) و کلید <b>F12</b> ▸ تب <b>Application</b> را باز کنید.\n"
            "2️⃣ <b>بخش اول (Cookies):</b> از منوی چپ <b>Storage ▸ Cookies ▸ https://chat.deepseek.com</b> را باز کرده و کل جدول را کپی کنید.\n"
            "   • فیلدهای مهم Cookies: <code>ds_session_id</code> | <code>aws-waf-token</code> | <code>smidV2</code> | <code>ds_cookie_preference</code>\n"
            "3️⃣ <b>بخش دوم (ضروری برای لاگین — Local Storage!):</b>\n"
            "   از منوی چپ <b>Storage ▸ Local Storage ▸ https://chat.deepseek.com</b> را باز کنید و کلید <b><code>userToken</code></b> را پیدا کنید.\n"
            "   ⚠️ <i>توجه بسیار مهم: دیپ‌سیک بدون <code>userToken</code> لاگین نمی‌شود و به صفحه ورود برمی‌گردد!</i>\n\n"
            "💡 <b>روش ارسال ترکیبی در یک پیام:</b>\n"
            "اول جدول بخش Cookies را Paste کنید، یک خط جدید بروید و در انتها بنویسید:\n"
            "<code>userToken=مقدار_کپی_شده_از_LocalStorage</code>\n"
            "<i>(یا فایل JSON کامل storage_state را آپلود کنید.)</i>"
        )

    return (
        f"➕ <b>افزودن کوکی به پوشه <code>{folder}</code></b>\n"
        f"سرویس: {provider_short_badge(provider)}\n"
        f"{name_line}"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{guide}\n\n"
        "📤 <b>الان متن کپی‌شده از F12، یا <code>name=value</code>، یا فایل <code>.json</code> را ارسال کنید:</b>"
    )


def format_expired_cookies_report(
    expired_cookies: List[Dict[str, Any]],
    page: int = 0,
    page_size: int = 10,
) -> str:
    if not expired_cookies:
        return (
            "✨ <b>کوکی‌های منقضی و خراب</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "در حال حاضر هیچ کوکی منقضی یا خرابی در سیستم ثبت نشده است!"
        )

    exp_cnt = sum(1 for c in expired_cookies if c["status"] == "expired")
    err_cnt = sum(1 for c in expired_cookies if c["status"] == "error")
    total_pages = max(1, (len(expired_cookies) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = expired_cookies[page * page_size : (page + 1) * page_size]

    lines = [
        f"🔑 <b>لیست کوکی‌های منقضی و خراب ({len(expired_cookies)} مورد)</b>  —  صفحه {page + 1}/{total_pages}",
        f"🔑 منقضی: <b>{exp_cnt}</b> | ❌ خطادار: <b>{err_cnt}</b>",
        "━━━━━━━━━━━━━━━━━━",
    ]

    prov_headers = {
        "claude": "🟠 Claude (COOKIES1)",
        "deepseek": "🔵 DeepSeek (COOKIES2)",
        "gemini": "🟢 Gemini (COOKIES3)",
    }

    for ck in chunk:
        icon = "🔑" if ck["status"] == "expired" else "❌"
        lbl = cookie_label(ck, include_filename=True)
        when = fmt_time_ago(ck.get("last_checked_at") or ck.get("last_used_at"))
        err = (ck.get("last_error") or ck["status"]).replace("\n", " ")[:60]
        prov_lbl = prov_headers.get(ck["provider"], ck["provider"])
        lines.append(f"{icon} <b>{esc(lbl)}</b> [{prov_lbl}] ({when})\n   └ <i>{esc(err)}</i>")

    lines.append("")
    lines.append("برای مشاهده جزئیات، تغییر نام، تست مجدد یا حذف، روی دکمه هر کوکی بزنید:")
    return "\n".join(lines)


def format_api_detail(
    api: Dict[str, Any],
    snapshot: Dict[str, Any],
    base_url: str,
    dedicated_running: bool = False,
) -> str:
    slug = api["slug"]
    provider = api["provider"]
    auth_text = "🔐 فعال (نیازمند API Key)" if api["require_auth"] else "🔓 غیرفعال (آزاد)"
    allowed = api.get("allowed_cookies")
    allowed_text = "همه کوکی‌های پوشه" if not allowed else f"{len(allowed)} کوکی خاص: {', '.join(allowed[:5])}"
    if allowed and len(allowed) > 5:
        allowed_text += f" و {len(allowed) - 5} مورد دیگر"

    endpoints: List[str] = [
        f"• Universal: <code>{esc(base_url)}/api/{esc(slug)}/ask</code>",
        f"• OpenAI: <code>{esc(base_url)}/api/{esc(slug)}/v1/chat/completions</code>",
    ]
    if provider in ("claude", "all", "both"):
        endpoints.append(f"• Claude: <code>{esc(base_url)}/api/claude/{esc(slug)}</code>")
    if provider in ("deepseek", "all", "both"):
        endpoints.append(f"• DeepSeek: <code>{esc(base_url)}/api/deepseek/{esc(slug)}</code>")
    if provider in ("gemini", "all", "both"):
        endpoints.append(f"• Gemini: <code>{esc(base_url)}/api/gemini/{esc(slug)}</code>")

    port_line = "ندارد (روی پورت اصلی)"
    if api.get("dedicated_port"):
        port_state = "🟢 در حال اجرا" if dedicated_running else "🔴 متوقف"
        port_line = f"<code>{api['dedicated_port']}</code> ({port_state})"

    lines = [
        f"📡 <b>جزئیات API: {esc(api['name'])}</b>  (ID: <code>#{api['id']}</code>)",
        "━━━━━━━━━━━━━━━━━━",
        f"• وضعیت: {api_status_badge(api)}",
        f"• سرویس: {provider_short_badge(provider)}",
        f"• مسیر (Slug): <code>{esc(slug)}</code>",
        f"• پورت اختصاصی: {port_line}",
        f"• احراز هویت: {auth_text}",
        f"• کلید API:\n<code>{esc(api['api_key'])}</code>",
        f"• کوکی‌های مجاز: {esc(allowed_text)}",
    ]

    if api.get("max_prompt_length"):
        lines.append(f"• حداکثر طول پرامپت: <code>{api['max_prompt_length']}</code> کاراکتر")
    if api.get("notes"):
        lines.append(f"• یادداشت: <i>{esc(api['notes'])}</i>")

    lines.extend(
        [
            "",
            "📊 <b>مصرف و محدودیت‌ها:</b>",
            f"• کل: <code>{progress_bar(snapshot['total_used'], snapshot['total_limit'])}</code>",
            f"• ساعتی: <code>{progress_bar(snapshot['hourly_used'], snapshot['hourly_limit'])}</code>",
            f"• روزانه: <code>{progress_bar(snapshot['daily_used'], snapshot['daily_limit'])}</code>",
            f"• دقیقه‌ای: <code>{progress_bar(snapshot['minute_used'], snapshot['minute_limit'])}</code>",
            f"• ناموفق: <code>{snapshot['failed_requests']}</code> | بلاک‌شده: <code>{snapshot['blocked_requests']}</code> | درحال پردازش: <code>{snapshot['inflight']}</code>",
            f"• آخرین درخواست: {fmt_time_ago(api.get('last_request_at'))}",
            "",
            "🔗 <b>آدرس‌های اتصال:</b>",
            *endpoints,
        ]
    )
    return "\n".join(lines)


def format_api_code_examples(api: Dict[str, Any], base_url: str) -> str:
    slug = api["slug"]
    provider = api["provider"]
    key = api["api_key"]
    auth_header = f'  -H "Authorization: Bearer {key}" \\\n' if api["require_auth"] else ""
    py_headers = f'{{"Authorization": "Bearer {key}"}}' if api["require_auth"] else "{}"

    if provider == "deepseek":
        endpoint = f"{base_url}/api/deepseek/{slug}"
        body = '{"prompt1": "سلام! یک جمله کوتاه بگو.", "prompt2": ""}'
    elif provider == "gemini":
        endpoint = f"{base_url}/api/gemini/{slug}"
        body = '{"prompt": "سلام! یک جمله کوتاه بگو."}'
    else:
        endpoint = f"{base_url}/api/{slug}/ask"
        body = '{"prompt": "سلام! یک جمله کوتاه بگو."}'

    openai_endpoint = f"{base_url}/api/{slug}/v1/chat/completions"

    dedicated_note = ""
    if api.get("dedicated_port"):
        dedicated_note = (
            f"\n🔌 <b>پورت اختصاصی فعال است:</b> <code>http://YOUR_SERVER_IP:{api['dedicated_port']}/ask</code>\n"
        )

    return (
        f"📋 <b>نمونه کد اتصال برای {esc(api['name'])}</b>\n"
        f"{dedicated_note}\n"
        f"<b>1️⃣ فراخوانی ساده با cURL:</b>\n"
        f"<pre>curl -X POST \"{esc(endpoint)}\" \\\n"
        f"  -H \"Content-Type: application/json\" \\\n"
        f"{esc(auth_header)}"
        f"  -d '{esc(body)}'</pre>\n\n"
        f"<b>2️⃣ فراخوانی با Python (requests):</b>\n"
        f"<pre>import requests\n\n"
        f"r = requests.post(\n"
        f"    \"{esc(endpoint)}\",\n"
        f"    headers={esc(py_headers)},\n"
        f"    json={esc(body)},\n"
        f"    timeout=180,\n"
        f")\n"
        f"print(r.json())</pre>\n\n"
        f"<b>3️⃣ سازگار با OpenAI Format:</b>\n"
        f"<code>{esc(openai_endpoint)}</code>"
    )


def format_api_logs(api: Dict[str, Any], logs: List[Dict[str, Any]]) -> str:
    lines = [f"📜 <b>آخرین درخواست‌های {esc(api['name'])}</b>", "━━━━━━━━━━━━━━━━━━"]
    if not logs:
        lines.append("هنوز هیچ درخواستی ثبت نشده است.")
        return "\n".join(lines)

    for log in logs:
        icon = {"success": "✅", "failed": "❌", "blocked": "🚫"}.get(log["outcome"], "•")
        when = fmt_time_ago(log["created_at"])
        ck = log.get("cookie_filename") or "-"
        lat = f"{log['latency_ms'] / 1000:.1f}s" if log.get("latency_ms") else "-"
        line = f"{icon} <b>HTTP {log['status_code']}</b> | {esc(log['provider'])} | <code>{esc(ck)}</code> | {lat} | {when}"
        if log.get("error_message"):
            line += f"\n   └ <i>{esc(log['error_message'][:100])}</i>"
        lines.append(line)
    return "\n".join(lines)


def format_cookie_detail(cookie: Dict[str, Any], file_info: Dict[str, Any]) -> str:
    folder = settings.COOKIE_FOLDER_NAMES.get(cookie["provider"], cookie["provider"])
    size_kb = file_info.get("size_bytes", 0) / 1024
    domains = ", ".join(file_info.get("domains", [])) or "-"
    lat = f"{cookie['last_check_latency_ms'] / 1000:.2f} ثانیه" if cookie.get("last_check_latency_ms") else "-"

    lines = [
        f"🍪 <b>جزئیات کوکی: {esc(cookie_label(cookie))}</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"• نام اختصاصی: <b>{esc(cookie['display_name']) if cookie.get('display_name') else '<i>تعیین نشده</i>'}</b>",
        f"• نام فایل: <code>{esc(folder)}/{esc(cookie['filename'])}</code>",
        f"• سرویس: {provider_short_badge(cookie['provider'])}",
        f"• وضعیت: {cookie_status_label(cookie)}",
        f"• حجم فایل: <code>{size_kb:.1f} KB</code> | تعداد آیتم کوکی: <code>{file_info.get('cookie_count', 0)}</code>",
        f"• دامنه‌ها: <code>{esc(domains)}</code>",
    ]
    if cookie["provider"] == "claude":
        has_sk = "✅ بله" if file_info.get("has_session_key") else "⚠️ خیر"
        lines.append(f"• وجود sessionKey: {has_sk}")
    elif cookie["provider"] == "deepseek":
        has_ut = "✅ بله" if file_info.get("has_deepseek_user_token") else "⚠️ خیر (نیاز به userToken از Local Storage)"
        lines.append(f"• وجود userToken (لاگین): {has_ut}")
    elif cookie["provider"] == "gemini":
        has_psid = "✅ بله" if file_info.get("has_gemini_psid") else "⚠️ خیر"
        lines.append(f"• وجود __Secure-1PSID: {has_psid}")

    lines.extend(
        [
            "",
            "📈 <b>آمار استفاده:</b>",
            f"• کل درخواست‌ها: <code>{cookie['total_requests']}</code> | موفق: <code>{cookie['success_requests']}</code> | خطا: <code>{cookie['error_count']}</code>",
            f"• آخرین استفاده: {fmt_time_ago(cookie.get('last_used_at'))}",
            "",
            "🩺 <b>آخرین تست سلامت:</b>",
            f"• زمان تست: {fmt_time_ago(cookie.get('last_checked_at'))}",
            f"• سرعت پاسخ: <code>{lat}</code>",
        ]
    )
    if cookie.get("last_response_preview"):
        lines.append(f"• پاسخ دریافتی: <code>{esc(cookie['last_response_preview'][:100])}</code>")
    if cookie.get("last_error"):
        lines.append(f"• آخرین خطا: <i>{esc(cookie['last_error'][:180])}</i>")
    return "\n".join(lines)


def format_dashboard(
    stats: Dict[str, Any],
    uptime_sec: float,
    base_url: str,
    running_ports: List[int],
    ram_mb: Optional[float] = None,
    pool_stats: Optional[Dict[str, Any]] = None,
    shield_stats: Optional[Dict[str, Any]] = None,
) -> str:
    c1 = stats["cookies"]["claude"]
    c2 = stats["cookies"]["deepseek"]
    c3 = stats["cookies"]["gemini"]
    ports_str = ", ".join(str(p) for p in sorted(running_ports)) if running_ports else "ندارد"
    ram_str = f"<b>{ram_mb:.1f} MB</b>" if ram_mb is not None else "نامشخص"
    if pool_stats:
        pool_line = (
            f"⚡ استخر مرورگر: <b>{pool_stats['browsers_running']}/{pool_stats['browser_pool_max']}</b> مرورگر "
            f"| کانتکست فعال: <b>{pool_stats['active_contexts']}/{pool_stats['max_concurrent_requests']}</b> هم‌زمان"
        )
    else:
        pool_line = f"⚡ ظرفیت هم‌زمان: <b>{settings.MAX_CONCURRENT_REQUESTS}</b> درخواست"

    if shield_stats:
        proxy_badge = "WARP/Proxy فعال" if settings.BROWSER_PROXY_URL else "مستقیم"
        shield_line = (
            f"🛡 سپر محافظت کوکی: <b>فعال</b> ({proxy_badge}) | "
            f"بکاپ: <b>{shield_stats.get('backups_stored', 0)}</b> | "
            f"بازیابی خودکار: <b>{shield_stats.get('auto_restored', 0)}</b> | "
            f"قرنطینه: <b>{shield_stats.get('quarantine_events', 0)}</b>\n"
        )
    else:
        shield_line = ""

    return (
        "📊 <b>داشبورد وضعیت کلی DC API Management</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🌐 آدرس اصلی: <code>{esc(base_url)}</code>\n"
        f"⏱ مدت فعالیت سرور: <b>{fmt_duration(uptime_sec)}</b>\n"
        f"🧠 مصرف رم فعلی (Core): {ram_str}\n"
        f"{pool_line}\n"
        f"{shield_line}"
        f"🔌 پورت‌های اختصاصی فعال: <code>{esc(ports_str)}</code>\n\n"
        "📡 <b>وضعیت APIها:</b>\n"
        f"• کل: <b>{stats['total_apis']}</b> | 🟢 فعال: <b>{stats['active_apis']}</b> | ❄️ فریز: <b>{stats['frozen_apis']}</b> | 🔴 قطع: <b>{stats['disabled_apis']}</b>\n"
        f"• درخواست موفق ۱ ساعت اخیر: <b>{stats['requests_last_hour']}</b>\n"
        f"• درخواست موفق ۲۴ ساعت اخیر: <b>{stats['requests_last_day']}</b>\n"
        f"• کل درخواست‌های موفق: <b>{stats['requests_all_time']}</b>\n\n"
        "🟠 <b>سرویس ۱ — Claude (پوشه COOKIES1):</b>\n"
        f"• کل: <b>{c1['total']}</b> | ✅ سالم: <b>{c1['healthy']}</b> | ⏳ لیمیت: <b>{c1['exhausted']}</b> | ❌ خراب: <b>{c1['broken']}</b> | ❔ تست‌نشده: <b>{c1['unknown']}</b>\n\n"
        "🔵 <b>سرویس ۲ — DeepSeek (پوشه COOKIES2):</b>\n"
        f"• کل: <b>{c2['total']}</b> | ✅ سالم: <b>{c2['healthy']}</b> | ⏳ لیمیت: <b>{c2['exhausted']}</b> | ❌ خراب: <b>{c2['broken']}</b> | ❔ تست‌نشده: <b>{c2['unknown']}</b>\n\n"
        "🟢 <b>سرویس ۳ — Gemini (پوشه COOKIES3):</b>\n"
        f"• کل: <b>{c3['total']}</b> | ✅ سالم: <b>{c3['healthy']}</b> | ⏳ لیمیت: <b>{c3['exhausted']}</b> | ❌ خراب: <b>{c3['broken']}</b> | ❔ تست‌نشده: <b>{c3['unknown']}</b>"
    )


def format_health_report(
    report: HealthCheckReport,
    in_progress: bool = False,
    name_map: Optional[Dict[tuple, str]] = None,
) -> str:
    header = "⏳ <b>تست سلامت کوکی‌ها در حال اجرا...</b>" if in_progress else "🩺 <b>گزارش نهایی تست سلامت کوکی‌ها</b>"
    if report.cancelled:
        header = "🛑 <b>تست سلامت کوکی‌ها توسط کاربر لغو شد</b>"

    elapsed = (report.finished_at or time.time()) - report.started_at
    lines = [
        header,
        "━━━━━━━━━━━━━━━━━━",
        f"• محدوده: <b>{esc(report.scope_label)}</b>",
        f"• پرامپت تست: <code>{esc(report.prompt)}</code>",
        f"• پیشرفت: <code>{progress_bar(report.completed, report.total)}</code> ({fmt_duration(elapsed)})",
        f"• خلاصه: ✅ سالم: <b>{report.healthy}</b> | ⏳ لیمیت: <b>{report.exhausted}</b> | 🔑 منقضی: <b>{report.expired}</b> | ❌ خطا: <b>{report.errors}</b>",
    ]

    if report.results:
        lines.append("")
        lines.append("📋 <b>جزئیات کوکی‌ها:</b>")
        shown = report.results[-25:] if in_progress else report.results[:35]
        for r in shown:
            folder = settings.COOKIE_FOLDER_NAMES.get(r["provider"], r["provider"])
            icon = {"healthy": "✅", "exhausted": "⏳", "expired": "🔑", "error": "❌"}.get(r["status"], "•")
            lat = f"{r['latency_ms'] / 1000:.1f}s"
            disp = (name_map or {}).get((r["provider"], r["filename"]), "")
            label = f"{disp} ({r['filename']})" if disp else r["filename"]
            if r["ok"]:
                prev = esc((r.get("response_preview") or "OK")[:42])
                lines.append(f"{icon} <code>{folder}/{esc(label)}</code> ({lat}) — <i>{prev}</i>")
            else:
                err = esc((r.get("error") or r["status"])[:55])
                lines.append(f"{icon} <code>{folder}/{esc(label)}</code> ({lat}) — <i>{err}</i>")

        if not in_progress and len(report.results) > 35:
            lines.append(f"... و {len(report.results) - 35} کوکی دیگر (در گزارش کامل فایل ضمیمه).")

    return "\n".join(lines)
