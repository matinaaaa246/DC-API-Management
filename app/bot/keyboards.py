from typing import Any, Dict, List, Set, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.formatters import api_status_emoji, cookie_label, cookie_status_emoji, fmt_limit


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ ساخت API جدید", callback_data="api:new"),
                InlineKeyboardButton("📡 مدیریت APIها", callback_data="api:list:0"),
            ],
            [
                InlineKeyboardButton("➕ افزودن کوکی", callback_data="ck:add_menu"),
                InlineKeyboardButton("🍪 مدیریت کوکی‌ها", callback_data="ck:home"),
            ],
            [
                InlineKeyboardButton("🩺 تست سلامت کوکی‌ها", callback_data="hc:home"),
                InlineKeyboardButton("🔑 کوکی‌های منقضی / خراب", callback_data="ck:expired:0"),
            ],
            [
                InlineKeyboardButton("📊 داشبورد کلی سیستم", callback_data="dash:view"),
                InlineKeyboardButton("⚙️ تنظیمات و امنیت", callback_data="cfg:home"),
            ],
        ]
    )


def back_to_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main")]])


def cancel_input_kb(back_cb: str = "menu:main") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ لغو و بازگشت", callback_data=back_cb)]])


# ------------------------------------------------------------------
# API Creation Wizard Keyboards
# ------------------------------------------------------------------
def wizard_provider_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🟠 سرویس ۱ — Claude (COOKIES1)", callback_data="wiz:prov:claude")],
            [InlineKeyboardButton("🔵 سرویس ۲ — DeepSeek (COOKIES2)", callback_data="wiz:prov:deepseek")],
            [InlineKeyboardButton("🟢 سرویس ۳ — Gemini (COOKIES3)", callback_data="wiz:prov:gemini")],
            [InlineKeyboardButton("🟣 همه سرویس‌ها (Claude + DeepSeek + Gemini)", callback_data="wiz:prov:all")],
            [InlineKeyboardButton("❌ لغو", callback_data="menu:main")],
        ]
    )


def wizard_slug_kb(suggested_slug: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"✅ استفاده از مسیر پیشنهادی: {suggested_slug}", callback_data="wiz:slug:auto")],
            [InlineKeyboardButton("❌ لغو", callback_data="menu:main")],
        ]
    )


def wizard_total_limit_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("♾ نامحدود", callback_data="wiz:tot:0"),
                InlineKeyboardButton("50", callback_data="wiz:tot:50"),
                InlineKeyboardButton("100", callback_data="wiz:tot:100"),
            ],
            [
                InlineKeyboardButton("500", callback_data="wiz:tot:500"),
                InlineKeyboardButton("1000", callback_data="wiz:tot:1000"),
                InlineKeyboardButton("✏️ عدد دلخواه", callback_data="wiz:tot:custom"),
            ],
            [InlineKeyboardButton("❌ لغو", callback_data="menu:main")],
        ]
    )


def wizard_hourly_limit_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("♾ نامحدود", callback_data="wiz:hr:0"),
                InlineKeyboardButton("5 / ساعت", callback_data="wiz:hr:5"),
                InlineKeyboardButton("10 / ساعت", callback_data="wiz:hr:10"),
            ],
            [
                InlineKeyboardButton("30 / ساعت", callback_data="wiz:hr:30"),
                InlineKeyboardButton("60 / ساعت", callback_data="wiz:hr:60"),
                InlineKeyboardButton("✏️ عدد دلخواه", callback_data="wiz:hr:custom"),
            ],
            [InlineKeyboardButton("❌ لغو", callback_data="menu:main")],
        ]
    )


def wizard_auth_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔐 نیازمند کلید API (پیشنهادی)", callback_data="wiz:auth:1")],
            [InlineKeyboardButton("🔓 بدون کلید (آزاد مثل /api/deepseek/pooya)", callback_data="wiz:auth:0")],
            [InlineKeyboardButton("❌ لغو", callback_data="menu:main")],
        ]
    )


def wizard_port_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🚀 سرور اصلی (توصیه‌شده - بدون پورت جدا)", callback_data="wiz:port:none")],
            [InlineKeyboardButton("🔌 اختصاص پورت FastAPI جداگانه", callback_data="wiz:port:custom")],
            [InlineKeyboardButton("❌ لغو", callback_data="menu:main")],
        ]
    )


# ------------------------------------------------------------------
# API Management Keyboards
# ------------------------------------------------------------------
def api_list_kb(apis: List[Dict[str, Any]], page: int = 0, page_size: int = 8) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(apis) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = apis[page * page_size : (page + 1) * page_size]

    rows: List[List[InlineKeyboardButton]] = []
    for api in chunk:
        emoji = api_status_emoji(api["status"])
        prov = {"claude": "C1", "deepseek": "D2", "gemini": "G3", "all": "ALL", "both": "ALL"}.get(api["provider"], "?")
        tot_str = f"{api['total_requests']}/{api['total_limit']}" if api.get("total_limit") else f"{api['total_requests']}/∞"
        label = f"{emoji} {api['name']} [{prov}] ({tot_str})"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"api:v:{api['id']}")])

    nav: List[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"api:list:{page - 1}"))
    if total_pages > 1:
        nav.append(InlineKeyboardButton(f"صفحه {page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"api:list:{page + 1}"))
    if nav:
        rows.append(nav)

    rows.append(
        [
            InlineKeyboardButton("➕ ساخت API جدید", callback_data="api:new"),
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def api_detail_kb(api: Dict[str, Any]) -> InlineKeyboardMarkup:
    aid = api["id"]
    status = api["status"]

    if status == "active":
        status_row = [
            InlineKeyboardButton("🔴 قطع کردن (Disable)", callback_data=f"api:st:{aid}:disabled"),
            InlineKeyboardButton("❄️ فریز موقت", callback_data=f"api:frz_m:{aid}"),
        ]
    elif status == "disabled":
        status_row = [
            InlineKeyboardButton("🟢 وصل کردن (Enable)", callback_data=f"api:st:{aid}:active"),
            InlineKeyboardButton("❄️ فریز موقت", callback_data=f"api:frz_m:{aid}"),
        ]
    else:
        status_row = [
            InlineKeyboardButton("☀️ رفع فریز (وصل)", callback_data=f"api:st:{aid}:active"),
            InlineKeyboardButton("🔴 قطع کامل", callback_data=f"api:st:{aid}:disabled"),
        ]

    return InlineKeyboardMarkup(
        [
            status_row,
            [
                InlineKeyboardButton("🎛 ادیت لیمیت‌ها (کم / زیاد)", callback_data=f"api:lim:{aid}"),
                InlineKeyboardButton("✏️ ادیت تنظیمات", callback_data=f"api:ed:{aid}"),
            ],
            [
                InlineKeyboardButton("📋 نمونه کد اتصال", callback_data=f"api:code:{aid}"),
                InlineKeyboardButton("📜 لاگ درخواست‌ها", callback_data=f"api:logs:{aid}"),
            ],
            [
                InlineKeyboardButton("🔄 بروزرسانی آمار", callback_data=f"api:v:{aid}"),
                InlineKeyboardButton("🗑 حذف API", callback_data=f"api:del_ask:{aid}"),
            ],
            [
                InlineKeyboardButton("⬅️ لیست APIها", callback_data="api:list:0"),
                InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main"),
            ],
        ]
    )


def api_freeze_kb(api_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("❄️ ۱۵ دقیقه", callback_data=f"api:frz:{api_id}:900"),
                InlineKeyboardButton("❄️ ۳۰ دقیقه", callback_data=f"api:frz:{api_id}:1800"),
            ],
            [
                InlineKeyboardButton("❄️ ۱ ساعت", callback_data=f"api:frz:{api_id}:3600"),
                InlineKeyboardButton("❄️ ۶ ساعت", callback_data=f"api:frz:{api_id}:21600"),
            ],
            [
                InlineKeyboardButton("❄️ ۲۴ ساعت", callback_data=f"api:frz:{api_id}:86400"),
                InlineKeyboardButton("❄️ نامحدود (تا رفع دستی)", callback_data=f"api:frz:{api_id}:0"),
            ],
            [InlineKeyboardButton("✏️ مدت دلخواه (به دقیقه)", callback_data=f"api:frz_c:{api_id}")],
            [InlineKeyboardButton("⬅️ بازگشت به API", callback_data=f"api:v:{api_id}")],
        ]
    )


def api_limits_menu_kb(api: Dict[str, Any]) -> InlineKeyboardMarkup:
    aid = api["id"]
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"🔢 لیمیت کل: {fmt_limit(api.get('total_limit'))}", callback_data=f"api:lt:{aid}:total_limit")],
            [InlineKeyboardButton(f"⏰ لیمیت ساعتی: {fmt_limit(api.get('hourly_limit'))}", callback_data=f"api:lt:{aid}:hourly_limit")],
            [InlineKeyboardButton(f"📅 لیمیت روزانه: {fmt_limit(api.get('daily_limit'))}", callback_data=f"api:lt:{aid}:daily_limit")],
            [InlineKeyboardButton(f"⏱ لیمیت دقیقه‌ای: {fmt_limit(api.get('minute_limit'))}", callback_data=f"api:lt:{aid}:minute_limit")],
            [InlineKeyboardButton("🔄 ریست شمارنده مصرف کل و پنجره زمانی", callback_data=f"api:rst_ask:{aid}")],
            [InlineKeyboardButton("⬅️ بازگشت به جزئیات API", callback_data=f"api:v:{aid}")],
        ]
    )


def api_limit_tuner_kb(api_id: int, field: str) -> InlineKeyboardMarkup:
    if field == "total_limit":
        step_rows = [
            [
                InlineKeyboardButton("-100", callback_data=f"api:la:{api_id}:{field}:-100"),
                InlineKeyboardButton("-50", callback_data=f"api:la:{api_id}:{field}:-50"),
                InlineKeyboardButton("-10", callback_data=f"api:la:{api_id}:{field}:-10"),
                InlineKeyboardButton("+10", callback_data=f"api:la:{api_id}:{field}:10"),
                InlineKeyboardButton("+50", callback_data=f"api:la:{api_id}:{field}:50"),
                InlineKeyboardButton("+100", callback_data=f"api:la:{api_id}:{field}:100"),
            ],
            [
                InlineKeyboardButton("-1", callback_data=f"api:la:{api_id}:{field}:-1"),
                InlineKeyboardButton("+1", callback_data=f"api:la:{api_id}:{field}:1"),
                InlineKeyboardButton("+500", callback_data=f"api:la:{api_id}:{field}:500"),
                InlineKeyboardButton("♾ نامحدود", callback_data=f"api:lu:{api_id}:{field}"),
            ],
        ]
    elif field == "hourly_limit":
        step_rows = [
            [
                InlineKeyboardButton("-10", callback_data=f"api:la:{api_id}:{field}:-10"),
                InlineKeyboardButton("-5", callback_data=f"api:la:{api_id}:{field}:-5"),
                InlineKeyboardButton("-1", callback_data=f"api:la:{api_id}:{field}:-1"),
                InlineKeyboardButton("+1", callback_data=f"api:la:{api_id}:{field}:1"),
                InlineKeyboardButton("+5", callback_data=f"api:la:{api_id}:{field}:5"),
                InlineKeyboardButton("+10", callback_data=f"api:la:{api_id}:{field}:10"),
            ],
            [
                InlineKeyboardButton("+25", callback_data=f"api:la:{api_id}:{field}:25"),
                InlineKeyboardButton("+50", callback_data=f"api:la:{api_id}:{field}:50"),
                InlineKeyboardButton("♾ نامحدود", callback_data=f"api:lu:{api_id}:{field}"),
            ],
        ]
    elif field == "daily_limit":
        step_rows = [
            [
                InlineKeyboardButton("-100", callback_data=f"api:la:{api_id}:{field}:-100"),
                InlineKeyboardButton("-50", callback_data=f"api:la:{api_id}:{field}:-50"),
                InlineKeyboardButton("-10", callback_data=f"api:la:{api_id}:{field}:-10"),
                InlineKeyboardButton("+10", callback_data=f"api:la:{api_id}:{field}:10"),
                InlineKeyboardButton("+50", callback_data=f"api:la:{api_id}:{field}:50"),
                InlineKeyboardButton("+100", callback_data=f"api:la:{api_id}:{field}:100"),
            ],
            [
                InlineKeyboardButton("+500", callback_data=f"api:la:{api_id}:{field}:500"),
                InlineKeyboardButton("♾ نامحدود", callback_data=f"api:lu:{api_id}:{field}"),
            ],
        ]
    else:
        step_rows = [
            [
                InlineKeyboardButton("-5", callback_data=f"api:la:{api_id}:{field}:-5"),
                InlineKeyboardButton("-1", callback_data=f"api:la:{api_id}:{field}:-1"),
                InlineKeyboardButton("+1", callback_data=f"api:la:{api_id}:{field}:1"),
                InlineKeyboardButton("+5", callback_data=f"api:la:{api_id}:{field}:5"),
                InlineKeyboardButton("+10", callback_data=f"api:la:{api_id}:{field}:10"),
            ],
            [
                InlineKeyboardButton("♾ نامحدود", callback_data=f"api:lu:{api_id}:{field}"),
            ],
        ]

    step_rows.append([InlineKeyboardButton("✏️ وارد کردن عدد دقیق", callback_data=f"api:lc:{api_id}:{field}")])
    step_rows.append(
        [
            InlineKeyboardButton("⬅️ منوی لیمیت‌ها", callback_data=f"api:lim:{api_id}"),
            InlineKeyboardButton("📡 جزئیات API", callback_data=f"api:v:{api_id}"),
        ]
    )
    return InlineKeyboardMarkup(step_rows)


def api_edit_settings_kb(api: Dict[str, Any]) -> InlineKeyboardMarkup:
    aid = api["id"]
    auth_label = "🔓 خاموش کردن نیاز به API Key" if api["require_auth"] else "🔐 روشن کردن نیاز به API Key"
    port_label = (
        f"🔌 پورت اختصاصی ({api['dedicated_port']})" if api.get("dedicated_port") else "🔌 تنظیم پورت اختصاصی"
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🏷 تغییر نام", callback_data=f"api:ef:{aid}:name"),
                InlineKeyboardButton("🔗 تغییر Slug", callback_data=f"api:ef:{aid}:slug"),
            ],
            [
                InlineKeyboardButton("🔄 تغییر سرویس (Provider)", callback_data=f"api:ep:{aid}"),
            ],
            [
                InlineKeyboardButton(auth_label, callback_data=f"api:tauth:{aid}"),
            ],
            [
                InlineKeyboardButton("🔑 ساخت کلید API جدید", callback_data=f"api:rkey:{aid}"),
                InlineKeyboardButton(port_label, callback_data=f"api:eport:{aid}"),
            ],
            [
                InlineKeyboardButton("🍪 انتخاب کوکی‌های مجاز", callback_data=f"api:eck:{aid}:0"),
                InlineKeyboardButton("📏 سقف طول پرامپت", callback_data=f"api:ef:{aid}:max_prompt_length"),
            ],
            [
                InlineKeyboardButton("📝 ویرایش یادداشت", callback_data=f"api:ef:{aid}:notes"),
            ],
            [InlineKeyboardButton("⬅️ بازگشت به جزئیات API", callback_data=f"api:v:{aid}")],
        ]
    )


def api_change_provider_kb(api_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🟠 Claude (COOKIES1)", callback_data=f"api:sp:{api_id}:claude")],
            [InlineKeyboardButton("🔵 DeepSeek (COOKIES2)", callback_data=f"api:sp:{api_id}:deepseek")],
            [InlineKeyboardButton("🟢 Gemini (COOKIES3)", callback_data=f"api:sp:{api_id}:gemini")],
            [InlineKeyboardButton("🟣 همه سرویس‌ها (Claude + DeepSeek + Gemini)", callback_data=f"api:sp:{api_id}:all")],
            [InlineKeyboardButton("⬅️ بازگشت", callback_data=f"api:ed:{api_id}")],
        ]
    )


def api_allowed_cookies_kb(
    api: Dict[str, Any],
    cookies: List[Dict[str, Any]],
    page: int = 0,
    page_size: int = 8,
) -> InlineKeyboardMarkup:
    aid = api["id"]
    allowed = set(api.get("allowed_cookies") or [])
    total_pages = max(1, (len(cookies) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = cookies[page * page_size : (page + 1) * page_size]

    rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton("🌐 استفاده از همه کوکی‌ها (بدون محدودیت)", callback_data=f"api:eck_all:{aid}")]
    ]
    prov_tag = {"claude": "C1", "deepseek": "D2", "gemini": "G3"}
    is_multi = api["provider"] in ("all", "both")
    for ck in chunk:
        scoped_key = f"{ck['provider']}:{ck['filename']}"
        checked = "☑️" if (scoped_key in allowed or ck["filename"] in allowed) else "⬜"
        em = cookie_status_emoji(ck)
        lbl = cookie_label(ck, include_filename=True)
        suffix = f" [{prov_tag.get(ck['provider'], '?')}]" if is_multi else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"{checked} {em} {lbl}{suffix}"[:58],
                    callback_data=f"api:eck_tg:{aid}:{ck['id']}:{page}",
                )
            ]
        )

    nav: List[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"api:eck:{aid}:{page - 1}"))
    if total_pages > 1:
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"api:eck:{aid}:{page + 1}"))
    if nav:
        rows.append(nav)

    rows.append([InlineKeyboardButton("⬅️ بازگشت به تنظیمات", callback_data=f"api:ed:{aid}")])
    return InlineKeyboardMarkup(rows)


def confirm_kb(yes_cb: str, no_cb: str, yes_label: str = "✅ بله، مطمئنم", no_label: str = "❌ خیر، بازگشت") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(yes_label, callback_data=yes_cb),
                InlineKeyboardButton(no_label, callback_data=no_cb),
            ]
        ]
    )


# ------------------------------------------------------------------
# Cookie Management & Add Cookie Keyboards
# ------------------------------------------------------------------
def add_cookie_provider_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🟠 افزودن کوکی Claude (COOKIES1)", callback_data="ck:add:claude")],
            [InlineKeyboardButton("🔵 افزودن کوکی DeepSeek (COOKIES2)", callback_data="ck:add:deepseek")],
            [InlineKeyboardButton("🟢 افزودن کوکی Gemini (COOKIES3)", callback_data="ck:add:gemini")],
            [InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main")],
        ]
    )


def add_cookie_name_skip_kb(provider: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⏭ بدون نام دلخواه (نام‌گذاری خودکار)", callback_data=f"ck:add_skipname:{provider}")],
            [InlineKeyboardButton("❌ لغو و بازگشت", callback_data="ck:add_menu")],
        ]
    )


def cookie_home_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🟠 مدیریت COOKIES1 (Claude)", callback_data="ck:list:claude:0")],
            [InlineKeyboardButton("🔵 مدیریت COOKIES2 (DeepSeek)", callback_data="ck:list:deepseek:0")],
            [InlineKeyboardButton("🟢 مدیریت COOKIES3 (Gemini)", callback_data="ck:list:gemini:0")],
            [
                InlineKeyboardButton("➕ افزودن کوکی جدید", callback_data="ck:add_menu"),
                InlineKeyboardButton("🔑 کوکی‌های منقضی/خراب", callback_data="ck:expired:0"),
            ],
            [
                InlineKeyboardButton("🧹 حذف همه کوکی‌های خراب", callback_data="ck:delbr_ask:all"),
                InlineKeyboardButton("🔄 همگام‌سازی دیسک", callback_data="ck:sync"),
            ],
            [InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main")],
        ]
    )


def expired_cookies_kb(
    expired_cookies: List[Dict[str, Any]],
    page: int = 0,
    page_size: int = 10,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(expired_cookies) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = expired_cookies[page * page_size : (page + 1) * page_size]

    prov_tag = {"claude": "C1", "deepseek": "D2", "gemini": "G3"}
    rows: List[List[InlineKeyboardButton]] = []
    pair: List[InlineKeyboardButton] = []
    for ck in chunk:
        icon = "🔑" if ck["status"] == "expired" else "❌"
        tag = prov_tag.get(ck["provider"], "?")
        lbl = cookie_label(ck)
        btn = InlineKeyboardButton(f"{icon} {lbl} [{tag}]"[:28], callback_data=f"ck:v:{ck['id']}")
        pair.append(btn)
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    nav: List[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"ck:expired:{page - 1}"))
    if total_pages > 1:
        nav.append(InlineKeyboardButton(f"صفحه {page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"ck:expired:{page + 1}"))
    if nav:
        rows.append(nav)

    if expired_cookies:
        rows.append(
            [
                InlineKeyboardButton("🔄 تست مجدد منقضی/خراب‌ها", callback_data="hc:retest_broken"),
                InlineKeyboardButton("🧹 حذف همه منقضی/خراب‌ها", callback_data="ck:delbr_ask:all"),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("🍪 مدیریت کوکی‌ها", callback_data="ck:home"),
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def cookie_list_kb(
    provider: str,
    cookies: List[Dict[str, Any]],
    page: int = 0,
    page_size: int = 10,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(cookies) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = cookies[page * page_size : (page + 1) * page_size]

    rows: List[List[InlineKeyboardButton]] = []
    pair: List[InlineKeyboardButton] = []
    for ck in chunk:
        em = cookie_status_emoji(ck)
        lbl = cookie_label(ck)
        btn = InlineKeyboardButton(f"{em} {lbl}"[:28], callback_data=f"ck:v:{ck['id']}")
        pair.append(btn)
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    nav: List[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"ck:list:{provider}:{page - 1}"))
    if total_pages > 1:
        nav.append(InlineKeyboardButton(f"صفحه {page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"ck:list:{provider}:{page + 1}"))
    if nav:
        rows.append(nav)

    rows.append(
        [
            InlineKeyboardButton("➕ افزودن کوکی جدید", callback_data=f"ck:add:{provider}"),
            InlineKeyboardButton("🩺 تست همه این پوشه", callback_data=f"hc:run:{provider}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🧹 حذف خراب‌های این پوشه", callback_data=f"ck:delbr_ask:{provider}"),
            InlineKeyboardButton("⬅️ منوی کوکی‌ها", callback_data="ck:home"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def cookie_detail_kb(cookie: Dict[str, Any]) -> InlineKeyboardMarkup:
    cid = cookie["id"]
    prov = cookie["provider"]
    toggle_label = "⏸️ غیرفعال کردن" if cookie["is_enabled"] else "▶️ فعال کردن"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton('🩺 تست سلامت همین کوکی (پرامپت "hi")', callback_data=f"hc:one:{cid}")],
            [
                InlineKeyboardButton("🏷 تغییر نام کوکی", callback_data=f"ck:ren:{cid}"),
                InlineKeyboardButton(toggle_label, callback_data=f"ck:tog:{cid}"),
            ],
            [
                InlineKeyboardButton("🔄 ریست کول‌داون / خطا", callback_data=f"ck:rst:{cid}"),
                InlineKeyboardButton("📥 دانلود فایل JSON", callback_data=f"ck:dl:{cid}"),
            ],
            [
                InlineKeyboardButton("🗑 حذف این کوکی", callback_data=f"ck:del_ask:{cid}"),
            ],
            [
                InlineKeyboardButton("⬅️ لیست کوکی‌ها", callback_data=f"ck:list:{prov}:0"),
                InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main"),
            ],
        ]
    )


# ------------------------------------------------------------------
# Health Check Keyboards
# ------------------------------------------------------------------
def health_home_kb(is_running: bool, has_last_report: bool) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    if is_running:
        rows.append([InlineKeyboardButton("🛑 لغو تست در حال اجرا", callback_data="hc:cancel")])
    else:
        rows.extend(
            [
                [InlineKeyboardButton("🌐 تست همه کوکی‌ها (COOKIES1 + COOKIES2 + COOKIES3)", callback_data="hc:run:all")],
                [
                    InlineKeyboardButton("🟠 تست COOKIES1 (Claude)", callback_data="hc:run:claude"),
                    InlineKeyboardButton("🔵 تست COOKIES2 (DeepSeek)", callback_data="hc:run:deepseek"),
                ],
                [
                    InlineKeyboardButton("🟢 تست COOKIES3 (Gemini)", callback_data="hc:run:gemini"),
                ],
                [
                    InlineKeyboardButton("🎯 انتخاب از COOKIES1", callback_data="hc:pick:claude:0"),
                    InlineKeyboardButton("🎯 انتخاب از COOKIES2", callback_data="hc:pick:deepseek:0"),
                    InlineKeyboardButton("🎯 انتخاب از COOKIES3", callback_data="hc:pick:gemini:0"),
                ],
            ]
        )

    if has_last_report:
        rows.append([InlineKeyboardButton("📋 مشاهده آخرین گزارش تست", callback_data="hc:last")])
    rows.append([InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


def health_picker_kb(
    provider: str,
    cookies: List[Dict[str, Any]],
    selected: Set[Tuple[str, str]],
    page: int = 0,
    page_size: int = 10,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(cookies) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = cookies[page * page_size : (page + 1) * page_size]

    rows: List[List[InlineKeyboardButton]] = []
    pair: List[InlineKeyboardButton] = []
    for ck in chunk:
        is_sel = (ck["provider"], ck["filename"]) in selected
        mark = "☑️" if is_sel else "⬜"
        em = cookie_status_emoji(ck)
        lbl = cookie_label(ck)
        btn = InlineKeyboardButton(
            f"{mark}{em} {lbl}"[:28],
            callback_data=f"hc:tg:{ck['id']}:{page}",
        )
        pair.append(btn)
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    nav: List[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"hc:pick:{provider}:{page - 1}"))
    if total_pages > 1:
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"hc:pick:{provider}:{page + 1}"))
    if nav:
        rows.append(nav)

    # Quick folder switcher across all 3 cookie folders
    switch_row = []
    if provider != "claude":
        switch_row.append(InlineKeyboardButton("🟠 COOKIES1", callback_data="hc:pick:claude:0"))
    if provider != "deepseek":
        switch_row.append(InlineKeyboardButton("🔵 COOKIES2", callback_data="hc:pick:deepseek:0"))
    if provider != "gemini":
        switch_row.append(InlineKeyboardButton("🟢 COOKIES3", callback_data="hc:pick:gemini:0"))

    rows.append(
        [
            InlineKeyboardButton("☑️ انتخاب همه صفحه", callback_data=f"hc:selpg:{provider}:{page}"),
            InlineKeyboardButton("🧹 پاک کردن انتخاب‌ها", callback_data=f"hc:clr:{provider}:{page}"),
        ]
    )
    rows.append(switch_row)

    if selected:
        rows.append(
            [InlineKeyboardButton(f'🚀 شروع تست {len(selected)} کوکی انتخاب‌شده ("hi")', callback_data="hc:run_sel")]
        )
    rows.append([InlineKeyboardButton("⬅️ بازگشت به تست سلامت", callback_data="hc:home")])
    return InlineKeyboardMarkup(rows)


def health_running_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🛑 لغو تست", callback_data="hc:cancel")]])


def health_finished_kb(failed_count: int, unhealthy_count: int) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    if failed_count > 0:
        rows.append(
            [InlineKeyboardButton(f"🗑 حذف {failed_count} کوکی خراب/منقضی این تست", callback_data="hc:del_failed_ask")]
        )
    if unhealthy_count > 0:
        rows.append(
            [InlineKeyboardButton(f"🔄 تست مجدد {unhealthy_count} کوکی ناموفق", callback_data="hc:retest_failed")]
        )
    rows.append(
        [
            InlineKeyboardButton("🩺 منوی تست سلامت", callback_data="hc:home"),
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main"),
        ]
    )
    return InlineKeyboardMarkup(rows)


# ------------------------------------------------------------------
# Settings & Security (PIN) Keyboards
# ------------------------------------------------------------------
def settings_kb(claude_headless: bool, deepseek_headless: bool, gemini_headless: bool) -> InlineKeyboardMarkup:
    c_lbl = "🟠 Claude Headless: ✅ روشن" if claude_headless else "🟠 Claude Headless: 🖥 خاموش"
    d_lbl = "🔵 DeepSeek Headless: ✅ روشن" if deepseek_headless else "🔵 DeepSeek Headless: 🖥 خاموش"
    g_lbl = "🟢 Gemini Headless: ✅ روشن" if gemini_headless else "🟢 Gemini Headless: 🖥 خاموش"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(c_lbl, callback_data="cfg:tog:claude_headless")],
            [InlineKeyboardButton(d_lbl, callback_data="cfg:tog:deepseek_headless")],
            [InlineKeyboardButton(g_lbl, callback_data="cfg:tog:gemini_headless")],
            [InlineKeyboardButton("🌐 تنظیم آدرس عمومی سرور (PUBLIC_BASE_URL)", callback_data="cfg:set_url")],
            [
                InlineKeyboardButton("🔑 تغییر پین ورود ربات", callback_data="cfg:set_pin"),
                InlineKeyboardButton("👥 کاربران مجاز", callback_data="cfg:admins"),
            ],
            [InlineKeyboardButton("🔒 قفل کردن نشست من (خروج)", callback_data="cfg:logout_self")],
            [InlineKeyboardButton("🏠 منوی اصلی", callback_data="menu:main")],
        ]
    )
