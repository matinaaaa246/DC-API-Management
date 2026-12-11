# DC API Management — مدیریت یکپارچه Claude + DeepSeek + Gemini با FastAPI و ربات تلگرام

پروژه یکپارچه مدیریت و ساخت پویای FastAPI برای سه سرویس هوش مصنوعی (**Claude**، **DeepSeek** و **Gemini**) با کنترل کامل از طریق ربات تلگرام و احراز هویت پین.

## ساختار پوشه‌ها

```text
DC API Management/
├── COOKIES1/          # کوکی‌های سرویس ۱ (Claude)
├── COOKIES2/          # کوکی‌های سرویس ۲ (DeepSeek)
├── COOKIES3/          # کوکی‌های سرویس ۳ (Gemini)
├── data/              # دیتابیس SQLite (APIها، آمار، لیمیت‌ها، کوکی‌ها و کاربران مجاز)
├── app/
│   ├── config.py
│   ├── database.py
│   ├── cookie_manager.py
│   ├── rate_limiter.py
│   ├── health_checker.py
│   ├── api_gateway.py
│   ├── runtime.py
│   ├── providers/
│   │   ├── base.py
│   │   ├── claude_provider.py
│   │   ├── deepseek_provider.py
│   │   ├── gemini_provider.py
│   │   └── registry.py
│   └── bot/
│       ├── telegram_bot.py
│       ├── keyboards.py
│       └── formatters.py
├── main.py            # اجرای هم‌زمان FastAPI + پورت‌های اختصاصی + ربات تلگرام
├── requirements.txt
├── .env
├── run.bat            # اجرای سریع در ویندوز
└── run.sh             # اجرای سریع در لینوکس/سرور
```

## امکانات اصلی

1. **ورود امن با پین (PIN Gate)**:
   - ربات از هر کاربری که `/start` می‌زند پین ورود می‌پرسد.
   - پین پیش‌فرض: `Dcodeadmin` (قابل تغییر از بخش **⚙️ تنظیمات و امنیت** در ربات یا `.env`).
   - امکان مشاهده کاربران واردشده، لغو دسترسی و قفل نشست از داخل ربات.

2. **بخش «➕ افزودن کوکی» با دفترچه راهنمای F12 کروم و نام‌گذاری دلخواه**:
   - انتخاب سرویس (`COOKIES1` کلاد، `COOKIES2` دیپ‌سیک، `COOKIES3` جمنای) و تعیین **نام دلخواه** برای هر کوکی (و امکان تغییر نام کوکی‌ها در هر زمان).
   - نمایش راهنمای دقیق استخراج کوکی از تب `Application ▸ Cookies` با `F12` کروم برای هر سرویس (از جمله `sessionKey` برای Claude، `ds_session_id` / `userToken` برای DeepSeek و `__Secure-1PSID` / `__Secure-1PAPISID` / `OSID` برای Gemini).
   - پشتیبانی خودکار از کپی-پیست مستقیم جدول DevTools کروم (F12)، متن `name=value` و فایل `.json`.

3. **ساخت و کنترل پویای FastAPI با لیمیت، قطع/وصل و فریز موقت**:
   - ساخت API با انتخاب سرویس (`Claude`، `DeepSeek`، `Gemini` یا `همه سرویس‌ها`)، مسیر اختصاصی (`slug`)، لیمیت کل و ساعتی/روزانه/دقیقه‌ای، احراز هویت اختیاری و پورت اختصاصی اختیاری.
   - مسیرهای `/api/{slug}/ask`، `/api/{slug}/v1/chat/completions`، `/api/claude/{slug}`، `/api/deepseek/{slug}` و `/api/gemini/{slug}`.
   - کم و زیاد کردن زنده لیمیت‌ها، وصل/قطع، فریز موقت زمان‌دار و دستی، مشاهده آمار و لاگ‌ها و حذف API.

4. **سیستم تست سلامت کوکی‌ها (پرامپت `"hi"`)**:
   - تست همه کوکی‌ها (`COOKIES1 + COOKIES2 + COOKIES3`)، هر پوشه به‌صورت جداگانه، یا انتخاب چندگانه کوکی‌های خاص با گزارش زنده و حذف یک‌کلیکه کوکی‌های خراب.

## نصب و اجرا

### ویندوز
روی `run.bat` دوبار کلیک کنید یا در ترمینال اجرا نمایید:
```powershell
.venv\Scripts\python.exe main.py
```

### لینوکس / سرور (VPS)
```bash
chmod +x run.sh
./run.sh
```
