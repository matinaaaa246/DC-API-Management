# DC API Management — Server Deployment & Cookie Security Runbook

این فایل دستورالعمل کامل و مرحله‌به‌مرحله برای **اتصال به سرور، دیپلوی پروژه، راه‌اندازی لایه محافظت کوکی (`CookieShield`) و اتصال امن Cloudflare WARP با چرخش رندوم بدون قطعی** است. هر ایجنت هوش مصنوعی یا توسعه‌دهنده‌ای که این پروژه را تحویل بگیرد، با اجرای دقیق همین راهنما می‌تواند کل زیرساخت را روی سرور فعلی یا هر سرور لینوکسی جدید پیاده‌سازی و راستی‌آزمایی کند.

---

## ۱. مشخصات سرور فعلی و سرویس‌ها
- **SSH Host Alias:** `my-server` (تعریف‌شده در `~/.ssh/config`)
  - Host: `13.48.130.58` | User: `ubuntu` | OS: Ubuntu 24.04 LTS
- **مسیر پروژه روی سرور:** `/opt/dc-api-management`
- **سرویس‌های `systemd` فعال روی سرور:**
  1. `dc-api.service` — اجرای `main.py` (سرور FastAPI پورت `8000` + ربات تلگرام + سپر `CookieShield`)
  2. `warp-svc` — سرویس Cloudflare WARP در حالت **پروکسی امن `SOCKS5` روی `127.0.0.1:40000`**
  3. `warp-rotator.service` — اسکریپت `/usr/local/bin/warp-rotator.sh` برای تغییر رندوم آی‌پی WARP (فقط زمانی که هیچ درخواستی وسط اجرا نباشد!)

---

## ۲. لایه‌های محافظتی و امنیتی پیاده‌سازی‌شده (برای جلوگیری از خرابی و انقضای کوکی‌ها)

### الف) لایه نرم‌افزاری `CookieShield` (`app/cookie_shield.py`)
1. **ذخیره‌سازی اتمیک + ادغام هوشمند توکن‌ها (`merge_and_validate_state` & `safe_persist_context_state`):**
   - هیچ Providerای حق ندارد مستقیماً `context.storage_state(path=...)` صدا بزند؛ همه از `self.persist_refreshed_state(...)` استفاده می‌کنند.
   - توکن‌های چرخشی جدید سرور (`__Secure-1PSIDTS`, `ds_session_id`, `sessionKey`, `aws-waf-token`, `cf_clearance`) آپدیت می‌شوند، اما اگر مرورگر به‌علت اختلال/کرش یک توکن حیاتی (`sessionKey` کلاد، `userToken` دیپ‌سیک، `__Secure-1PSID`/`__Secure-3PSID` جمنای) را خالی برگرداند، عملیات بازنویسی مسدود شده یا توکن اصلی حفظ می‌شود.
   - نوشتن روی فایل موقت (`.tmp`) و جایگزینی اتمیک با `os.replace()` جلوی نصفه‌ماندن/خراب‌شدن JSON هنگام کرش را می‌گیرد.
2. **بکاپ خودکار Last-Known-Good و بازیابی شفاف (`data/cookie_backups/`):**
   - هر کوکی سالم هنگام افزودن یا پس از هر پاسخ موفق، در `data/cookie_backups/<provider>/<filename>.bak.json` بکاپ می‌شود.
   - در صورت خراب/ناقص شدن فایل JSON روی دیسک، `CookieManager.load_storage_state` به‌صورت خودکار فایل را از بکاپ سالم بازیابی می‌کند.
3. **قرنطینه مبتنی بر خطا (Strike-Based Quarantine) به‌جای انقضای فوری:**
   - خطاهای موقت شبکه/پروکسی/تایم‌اوت (مثل ری‌کانکت لحظه‌ای WARP یا `ERR_PROXY_*`) دیگر کوکی را دائماً `error` یا `expired` نمی‌کنند؛ کوکی برای مدت کوتاه (`COOKIE_TRANSIENT_COOLDOWN_SECONDS=90s` با Backoff تا ۱۰ دقیقه) قرنطینه و سپس خودکار به سرویس برمی‌گردد.
   - در خطای `CookieExpiredError` (ریدایرکت به لاگین)، ضربه اول فقط قرنطینه موقت (`COOKIE_EXPIRED_GRACE_SECONDS=120s`) اعمال می‌کند و تنها پس از **۲ خطای متوالی** (`COOKIE_EXPIRED_STRIKES_THRESHOLD=2`) کوکی دائماً `expired` ثبت می‌شود. هر پاسخ موفق، شمارنده خطا را صفر می‌کند.
4. **توزیع عادلانه LRU + فاصله استراحت هر کوکی + سقف نرم ساعتی:**
   - انتخاب کوکی بر اساس **کمترین استفاده اخیر (LRU)** انجام می‌شود تا یک کوکی پشت‌سرهم کوبیده نشود.
   - بین دو درخواست روی **یک کوکی یکسان** حداقل `COOKIE_MIN_INTERVAL_SECONDS=3` ثانیه (+ جیتر رندوم) فاصله استراحت اعمال می‌شود (بدون قفل کردن کوکی‌های دیگر در همزمانی ۴۰تایی).
   - با رسیدن یک کوکی به سقف نرم ساعتی (`COOKIE_MAX_REQUESTS_PER_HOUR=40`)، به‌صورت خودکار استراحت کوتاه (`COOKIE_SOFT_COOLDOWN_SECONDS=300s`) می‌گیرد تا اکانت لیمیت/لاگ‌اوت نشود.
5. **سرویس پس‌زمینه Keep-Alive بدون مصرف سهمیه پیام (`COOKIE_KEEPALIVE_ENABLED=true`):**
   - هر ۳ ساعت (`10800s`) یک‌بار، فقط وقتی استخر مرورگر بیکار باشد (`active_contexts == 0`)، کوکی‌های سالمی را که بیش از ۲.۵ ساعت (`9000s`) استفاده نشده‌اند بدون ارسال پرامپت باز می‌کند تا کوکی‌های چرخشی سمت سرور تازه‌سازی و اتمیک ذخیره شوند.
6. **بهداشت پروفایل کانتکست مرورگر:**
   - تنظیم یکنواخت `locale="en-US"` و `timezone_id="UTC"` روی تمام کانتکست‌ها و حذف User-Agent قدیمی هاردکدشده تا نسخه مرورگر با هسته واقعی Chromium همخوان باشد.

### ب) لایه شبکه و پروکسی روی سرور (Cloudflare WARP Proxy + Idle-Aware Rotator)
- **قانون طلایی VPS:** روی سرور همیشه از **`warp-cli mode proxy`** (پورت محلی `127.0.0.1:40000`) استفاده شود و **هرگز** `mode warp` (تانل کل سیستم) فعال نشود تا دسترسی SSH و پورت `8000` FastAPI قطع نشود.
- در `.env` سرور مقدار `BROWSER_PROXY_URL=socks5://127.0.0.1:40000` تنظیم است تا **فقط ترافیک مرورگرهای Playwright** از تانل WARP عبور کند.
- اسکریپت **`/usr/local/bin/warp-rotator.sh`** (سرویس `warp-rotator.service`) قبل از هر چرخش رندوم (بازه ۸ تا ۱۵ دقیقه)، اندپوینت `http://127.0.0.1:8000/health` را بررسی می‌کند و تا وقتی `browser_pool.active_contexts > 0` باشد صبر می‌کند (حداکثر ۹۰ ثانیه) تا هیچ درخواست یا کوکی وسط کار قطع نشود!

---

## ۳. دستورالعمل راه‌اندازی کامل روی سرور جدید (یا بازسازی سرور فعلی)

### گام ۱: تست محلی قبل از ارسال به سرور
```bash
PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 .venv/Scripts/python.exe -m unittest -v tests/test_core.py
```
همه تست‌ها (شامل `test_cookie_shield_protection_layer` و `test_40_concurrent_requests_and_browser_pool`) باید `OK` شوند.

### گام ۲: ارسال فایل‌های کد به سرور (بدون خراب کردن کوکی‌ها و `.env` سرور)
> نکته مهم: در آپدیت‌های بعدی فقط پوشه‌های `app/`، `scripts/`، `tests/` و فایل‌های `main.py`، `requirements.txt`، `.env.example`، `AGENTS.md` و `DEPLOY_AND_SECURITY_RUNBOOK.md` را منتقل کنید تا دیتابیس و کوکی‌های زنده سرور حفظ شوند.

```bash
# روی سرور جدید (نصب کامل اولیه شامل COOKIES و .env):
tar -czf project.tar.gz --exclude='.venv' --exclude='__pycache__' --exclude='logs/*' --exclude='*.tar.gz' \
    app scripts tests COOKIES1 COOKIES2 COOKIES3 main.py requirements.txt .env .env.example AGENTS.md DEPLOY_AND_SECURITY_RUNBOOK.md
scp project.tar.gz my-server:/tmp/project.tar.gz

# استخراج و اجرای اسکریپت خودکار نصب کل زیرساخت + WARP + CookieShield + systemd:
ssh my-server "sudo mkdir -p /opt/dc-api-management && sudo chown -R ubuntu:ubuntu /opt/dc-api-management && \
    tar -xzf /tmp/project.tar.gz -C /opt/dc-api-management && rm -f /tmp/project.tar.gz && \
    sed -i 's/\r$//' /opt/dc-api-management/scripts/setup_server.sh && \
    chmod +x /opt/dc-api-management/scripts/setup_server.sh && \
    bash /opt/dc-api-management/scripts/setup_server.sh"
```

### گام ۳: دیپلوی سریع آپدیت کد (Zero-Touch برای کوکی‌ها و دیتابیس سرور)
```bash
tar -czf code_update.tar.gz --exclude='__pycache__' \
    app scripts tests main.py requirements.txt .env.example AGENTS.md DEPLOY_AND_SECURITY_RUNBOOK.md
scp code_update.tar.gz my-server:/tmp/code_update.tar.gz
ssh my-server "tar -xzf /tmp/code_update.tar.gz -C /opt/dc-api-management && rm -f /tmp/code_update.tar.gz && \
    sed -i 's/\r$//' /opt/dc-api-management/scripts/setup_server.sh && \
    chmod +x /opt/dc-api-management/scripts/setup_server.sh && \
    bash /opt/dc-api-management/scripts/setup_server.sh"
```

---

## ۴. چک‌لیست راستی‌آزمایی پس از دیپلوی
هر ایجنت پس از دیپلوی باید این ۴ بررسی را اجرا و تأیید کند:

```bash
# 1. هر سه سرویس باید active باشند
ssh my-server "sudo systemctl is-active warp-svc warp-rotator.service dc-api.service"

# 2. تست تانل WARP SOCKS5 (باید warp=on برگرداند)
ssh my-server "curl -s --max-time 10 --socks5-hostname 127.0.0.1:40000 https://www.cloudflare.com/cdn-cgi/trace | grep -E '^(ip|colo|warp)='"

# 3. بررسی سلامت FastAPI + فعال بودن browser_proxy_enabled و cookie_shield
ssh my-server "curl -s http://127.0.0.1:8000/health"

# 4. اجرای تست‌های واحد روی سرور
ssh my-server "cd /opt/dc-api-management && PYTHONUTF8=1 .venv/bin/python -m unittest -v tests/test_core.py"
```

---

## ۵. تنظیمات قابل شخصی‌سازی در `.env`
| متغیر | پیش‌فرض | توضیح |
|---|---|---|
| `BROWSER_PROXY_URL` | `socks5://127.0.0.1:40000` | آدرس پروکسی WARP برای مرورگرهای Playwright |
| `COOKIE_EXPIRED_STRIKES_THRESHOLD` | `2` | تعداد خطای متوالی لاگین قبل از ثبت دائمی `expired` |
| `COOKIE_EXPIRED_GRACE_SECONDS` | `120` | مدت قرنطینه ضربه اول خطای لاگین (ثانیه) |
| `COOKIE_TRANSIENT_COOLDOWN_SECONDS` | `90` | مدت قرنطینه خطاهای موقت شبکه/پروکسی (با Backoff نمایی) |
| `COOKIE_MIN_INTERVAL_SECONDS` | `3` | حداقل فاصله استراحت بین دو درخواست روی یک کوکی یکسان |
| `COOKIE_MAX_REQUESTS_PER_HOUR` | `40` | سقف نرم درخواست ساعتی هر کوکی (`0` = نامحدود) |
| `COOKIE_SOFT_COOLDOWN_SECONDS` | `300` | استراحت محافظتی پس از رسیدن به سقف نرم ساعتی |
| `COOKIE_KEEPALIVE_ENABLED` | `true` | فعال/غیرفعال کردن تازه‌سازی پس‌زمینه بدون مصرف سهمیه |
| `COOKIE_KEEPALIVE_INTERVAL_SECONDS` | `10800` | بازه اجرای چرخه Keep-Alive (پیش‌فرض ۳ ساعت) |
| `COOKIE_KEEPALIVE_STALE_SECONDS` | `9000` | حداقل زمان بیکاری کوکی برای تازه‌سازی (پیش‌فرض ۲.۵ ساعت) |
