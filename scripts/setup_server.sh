#!/usr/bin/env bash
# ==============================================================================
# DC API Management — Idempotent Server Provisioning, WARP Proxy & Security Setup
# Target OS: Ubuntu 22.04 / 24.04 (e.g. AWS Lightsail / VPS)
# Usage: bash /opt/dc-api-management/scripts/setup_server.sh
# ==============================================================================
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

APP_DIR="${APP_DIR:-/opt/dc-api-management}"
APP_USER="${APP_USER:-ubuntu}"
API_PORT="${API_PORT:-8000}"
WARP_PROXY_PORT="${WARP_PROXY_PORT:-40000}"
WARP_ROTATE_MIN_SEC="${WARP_ROTATE_MIN_SEC:-480}"
WARP_ROTATE_MAX_SEC="${WARP_ROTATE_MAX_SEC:-900}"

echo "=== [1/6] Ensuring system packages & Python venv ==="
sudo mkdir -p "$APP_DIR"
sudo chown -R "$APP_USER:$APP_USER" "$APP_DIR"
cd "$APP_DIR"

sudo apt-get update -y
sudo apt-get install -y software-properties-common curl jq gpg lsb-release
sudo add-apt-repository -y universe || true
sudo apt-get update -y
sudo apt-get install -y python3-venv python3-pip

if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo "=== [2/6] Installing Playwright Chromium & system deps ==="
.venv/bin/playwright install chromium
sudo .venv/bin/playwright install-deps chromium

mkdir -p logs data/cookie_backups COOKIES1 COOKIES2 COOKIES3

echo "=== [3/6] Installing & configuring Cloudflare WARP (Safe SOCKS5 Proxy Mode) ==="
# CRITICAL: ALWAYS use `mode proxy` on a VPS so SSH (22) and FastAPI (8000) stay untouched!
if ! command -v warp-cli >/dev/null 2>&1; then
    curl -fsSL https://pkg.cloudflareclient.com/pubkey.gpg \
        | sudo gpg --yes --dearmor --output /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg
    CODENAME="$(lsb_release -cs)"
    echo "deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ $CODENAME main" \
        | sudo tee /etc/apt/sources.list.d/cloudflare-client.list >/dev/null
    sudo apt-get update -y
    sudo apt-get install -y cloudflare-warp
fi

sudo systemctl enable --now warp-svc
sleep 2

warp-cli --accept-tos registration new || warp-cli --accept-tos register || true
sleep 1
warp-cli --accept-tos mode proxy || warp-cli --accept-tos set-mode proxy
warp-cli --accept-tos proxy port "$WARP_PROXY_PORT" || warp-cli --accept-tos set-proxy-port "$WARP_PROXY_PORT"
warp-cli --accept-tos connect
sleep 3

echo "=== [4/6] Updating .env with WARP SOCKS5 proxy & CookieShield defaults ==="
ENV_FILE="$APP_DIR/.env"
if [ ! -f "$ENV_FILE" ] && [ -f "$APP_DIR/.env.example" ]; then
    cp "$APP_DIR/.env.example" "$ENV_FILE"
fi

ensure_env() {
    local key="$1"
    local val="$2"
    if grep -q "^${key}=" "$ENV_FILE"; then
        sed -i "s|^${key}=.*|${key}=${val}|" "$ENV_FILE"
    else
        echo "${key}=${val}" >> "$ENV_FILE"
    fi
}

ensure_env "BROWSER_PROXY_URL" "socks5://127.0.0.1:${WARP_PROXY_PORT}"
grep -q "^COOKIE_EXPIRED_STRIKES_THRESHOLD=" "$ENV_FILE" || echo "COOKIE_EXPIRED_STRIKES_THRESHOLD=2" >> "$ENV_FILE"
grep -q "^COOKIE_EXPIRED_GRACE_SECONDS=" "$ENV_FILE"     || echo "COOKIE_EXPIRED_GRACE_SECONDS=120" >> "$ENV_FILE"
grep -q "^COOKIE_TRANSIENT_COOLDOWN_SECONDS=" "$ENV_FILE" || echo "COOKIE_TRANSIENT_COOLDOWN_SECONDS=90" >> "$ENV_FILE"
grep -q "^COOKIE_MIN_INTERVAL_SECONDS=" "$ENV_FILE"      || echo "COOKIE_MIN_INTERVAL_SECONDS=3" >> "$ENV_FILE"
grep -q "^COOKIE_MAX_REQUESTS_PER_HOUR=" "$ENV_FILE"     || echo "COOKIE_MAX_REQUESTS_PER_HOUR=40" >> "$ENV_FILE"
grep -q "^COOKIE_SOFT_COOLDOWN_SECONDS=" "$ENV_FILE"     || echo "COOKIE_SOFT_COOLDOWN_SECONDS=300" >> "$ENV_FILE"
grep -q "^COOKIE_KEEPALIVE_ENABLED=" "$ENV_FILE"         || echo "COOKIE_KEEPALIVE_ENABLED=true" >> "$ENV_FILE"
grep -q "^COOKIE_KEEPALIVE_INTERVAL_SECONDS=" "$ENV_FILE" || echo "COOKIE_KEEPALIVE_INTERVAL_SECONDS=10800" >> "$ENV_FILE"
grep -q "^COOKIE_KEEPALIVE_STALE_SECONDS=" "$ENV_FILE"   || echo "COOKIE_KEEPALIVE_STALE_SECONDS=9000" >> "$ENV_FILE"

echo "=== [5/6] Installing Idle-Aware Random WARP Rotator systemd service ==="
sudo tee /usr/local/bin/warp-rotator.sh >/dev/null << 'EOF'
#!/usr/bin/env bash
set -u
MIN_SEC="${WARP_ROTATE_MIN_SEC:-480}"
MAX_SEC="${WARP_ROTATE_MAX_SEC:-900}"
PROXY_PORT="${WARP_PROXY_PORT:-40000}"
HEALTH_URL="${APP_HEALTH_URL:-http://127.0.0.1:8000/health}"
MAX_IDLE_WAIT="${WARP_MAX_IDLE_WAIT_SEC:-90}"

get_active_contexts() {
    curl -s --max-time 3 "$HEALTH_URL" 2>/dev/null \
        | python3 -c "import sys, json; d=json.load(sys.stdin); print(int(d.get('browser_pool',{}).get('active_contexts',0)))" 2>/dev/null \
        || echo "0"
}

while true; do
    RANGE=$((MAX_SEC - MIN_SEC + 1))
    SLEEP_SEC=$((MIN_SEC + RANDOM % RANGE))
    echo "[warp-rotator] Sleeping ${SLEEP_SEC}s before next WARP rotation..."
    sleep "$SLEEP_SEC"

    # Wait gracefully until active browser requests finish so in-flight cookies/sessions NEVER drop mid-request!
    waited=0
    while [ "$waited" -lt "$MAX_IDLE_WAIT" ]; do
        active="$(get_active_contexts)"
        if [ "${active:-0}" -le 0 ]; then
            break
        fi
        echo "[warp-rotator] ${active} active context(s) in flight; waiting 3s before rotating..."
        sleep 3
        waited=$((waited + 3))
    done

    echo "[warp-rotator] Rotating WARP tunnel..."
    warp-cli --accept-tos disconnect >/dev/null 2>&1 || true
    sleep 2
    warp-cli --accept-tos mode proxy >/dev/null 2>&1 || true
    warp-cli --accept-tos proxy port "$PROXY_PORT" >/dev/null 2>&1 || true
    warp-cli --accept-tos connect >/dev/null 2>&1 || true
    sleep 3

    TRACE="$(curl -s --max-time 10 --socks5-hostname "127.0.0.1:${PROXY_PORT}" https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null || true)"
    NEW_IP="$(echo "$TRACE" | grep '^ip=' | cut -d= -f2)"
    NEW_LOC="$(echo "$TRACE" | grep '^colo=' | cut -d= -f2)"
    NEW_WARP="$(echo "$TRACE" | grep '^warp=' | cut -d= -f2)"
    echo "[warp-rotator] Rotated -> ip=${NEW_IP:-unknown} colo=${NEW_LOC:-unknown} warp=${NEW_WARP:-unknown}"
done
EOF
sudo chmod +x /usr/local/bin/warp-rotator.sh

sudo tee /etc/systemd/system/warp-rotator.service >/dev/null << EOF
[Unit]
Description=Cloudflare WARP Idle-Aware Random Rotator (Proxy Mode)
After=network-online.target warp-svc.service dc-api.service
Wants=warp-svc.service

[Service]
Type=simple
User=${APP_USER}
Environment=WARP_ROTATE_MIN_SEC=${WARP_ROTATE_MIN_SEC}
Environment=WARP_ROTATE_MAX_SEC=${WARP_ROTATE_MAX_SEC}
Environment=WARP_PROXY_PORT=${WARP_PROXY_PORT}
Environment=APP_HEALTH_URL=http://127.0.0.1:${API_PORT}/health
ExecStart=/usr/local/bin/warp-rotator.sh
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

echo "=== [6/6] Installing & starting dc-api.service ==="
sudo tee /etc/systemd/system/dc-api.service >/dev/null << EOF
[Unit]
Description=DC API Management (FastAPI + Telegram Bot + CookieShield)
After=network-online.target warp-svc.service
Wants=warp-svc.service

[Service]
Type=simple
User=${APP_USER}
WorkingDirectory=${APP_DIR}
ExecStart=${APP_DIR}/.venv/bin/python main.py
Restart=always
RestartSec=5
Environment=PYTHONUTF8=1
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now warp-rotator.service
sudo systemctl enable dc-api.service
sudo systemctl restart dc-api.service
sleep 3

echo "=== Verification ==="
sudo systemctl is-active warp-svc warp-rotator.service dc-api.service
TRACE="$(curl -s --max-time 10 --socks5-hostname "127.0.0.1:${WARP_PROXY_PORT}" https://www.cloudflare.com/cdn-cgi/trace || true)"
echo "WARP: $(echo "$TRACE" | grep -E '^(ip|colo|warp)=' | tr '\n' ' ')"
echo "HEALTH: $(curl -s --max-time 5 "http://127.0.0.1:${API_PORT}/health" || echo 'UNREACHABLE')"
