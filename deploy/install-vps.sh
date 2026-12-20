#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "LỖI: Vui lòng chạy script này với quyền root (ví dụ: sudo bash deploy/install-vps.sh desk.tenmien.com)." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${SCRIPT_DIR}/docker-compose.yml"
ENV_FILE="${SCRIPT_DIR}/.env"
ENTRYPOINT_FILE="${SCRIPT_DIR}/coturn-entrypoint.sh"

is_ipv4() {
    [[ "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

normalize_domain() {
    local raw="$1"
    # Loại bỏ khoảng trắng và dấu ngoặc
    raw="$(printf '%s' "$raw" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
    # Tự động bỏ giao thức nếu user lỡ dán cả URL (vd: https://desk.tenmien.com/)
    raw="${raw#http://}"
    raw="${raw#https://}"
    raw="${raw#ws://}"
    raw="${raw#wss://}"
    # Bỏ path, query, fragment và port
    raw="${raw%%/*}"
    raw="${raw%%\?*}"
    raw="${raw%%#*}"
    raw="${raw%%:*}"
    # Bỏ dấu chấm cuối cùng nếu có
    raw="${raw%.}"
    printf '%s' "$raw"
}

validate_domain() {
    local domain="$1"
    if [[ -z "$domain" ]]; then
        return 1
    fi
    if is_ipv4 "$domain"; then
        return 1
    fi
    [[ "$domain" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$ ]]
}

read_env_value() {
    local file="$1"
    local key="$2"
    if [[ ! -f "$file" ]]; then
        return 0
    fi
    local line
    line="$(grep -E "^${key}=" "$file" | tail -n 1 || true)"
    if [[ -n "$line" ]]; then
        local val="${line#*=}"
        val="${val%\"}"
        val="${val#\"}"
        val="${val%\'}"
        val="${val#\'}"
        printf '%s' "$val"
    fi
}

# 1. Lấy và chuẩn hóa tên miền
RAW_DOMAIN="${1:-}"
if [[ -z "$RAW_DOMAIN" ]]; then
    read -r -p "Nhập tên miền WebDesk (ví dụ: desk.tenmien.com): " RAW_DOMAIN
fi

WEBDESK_DOMAIN="$(normalize_domain "$RAW_DOMAIN")"
if ! validate_domain "$WEBDESK_DOMAIN"; then
    echo "LỖI: Tên miền không hợp lệ: '${RAW_DOMAIN}'." >&2
    echo "Ví dụ hợp lệ: desk.tenmien.com (không nhập địa chỉ IP)." >&2
    exit 1
fi
echo "==> Sử dụng tên miền: ${WEBDESK_DOMAIN}"

# 2. Cài các gói cơ bản và Docker Engine + Docker Compose plugin (nếu chưa có)
MISSING_PKGS=()
for cmd_pkg in "curl:curl" "openssl:openssl"; do
    cmd="${cmd_pkg%%:*}"
    pkg="${cmd_pkg##*:}"
    if ! command -v "$cmd" >/dev/null 2>&1; then
        MISSING_PKGS+=("$pkg")
    fi
done
if [[ ! -d /etc/ssl/certs ]]; then
    MISSING_PKGS+=("ca-certificates")
fi

if [[ ${#MISSING_PKGS[@]} -gt 0 ]]; then
    echo "==> Cài đặt các gói hệ thống: ${MISSING_PKGS[*]} ca-certificates..."
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y
    apt-get install -y --no-install-recommends ca-certificates curl openssl
fi

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
    echo "==> Chưa thấy Docker Engine hoặc Docker Compose plugin. Đang cài đặt từ get.docker.com..."
    curl -fsSL https://get.docker.com | sh
    if command -v systemctl >/dev/null 2>&1; then
        systemctl enable --now docker || true
    fi
fi

# 3. Tự phát hiện IPv4 Public của VPS
PUBLIC_IP=""
for url in "https://api.ipify.org" "https://ifconfig.me/ip"; do
    CANDIDATE="$(curl -4fsSL --max-time 5 "$url" 2>/dev/null | tr -d '[:space:]' || true)"
    if is_ipv4 "$CANDIDATE"; then
        PUBLIC_IP="$CANDIDATE"
        break
    fi
done

if [[ -z "$PUBLIC_IP" ]]; then
    CANDIDATE="$(hostname -I 2>/dev/null | awk '{print $1}' | tr -d '[:space:]' || true)"
    if is_ipv4 "$CANDIDATE"; then
        PUBLIC_IP="$CANDIDATE"
    fi
fi

if [[ -n "$PUBLIC_IP" ]]; then
    echo "==> Phát hiện PUBLIC_IP: ${PUBLIC_IP}"
else
    echo "CẢNH BÁO: Không tự phát hiện được IPv4 Public. Coturn sẽ tự thử dò lại khi khởi động." >&2
fi

# 4. Tạo hoặc cập nhật deploy/.env (giữ nguyên WEBDESK_TURN_SECRET cũ nếu hợp lệ)
EXISTING_SECRET="$(read_env_value "$ENV_FILE" "WEBDESK_TURN_SECRET")"
if [[ -n "$EXISTING_SECRET" && "$EXISTING_SECRET" != "change_me_with_openssl_rand_hex_32" ]]; then
    WEBDESK_TURN_SECRET="$EXISTING_SECRET"
    echo "==> Giữ nguyên WEBDESK_TURN_SECRET hiện có trong deploy/.env."
else
    WEBDESK_TURN_SECRET="$(openssl rand -hex 32)"
    echo "==> Đã sinh WEBDESK_TURN_SECRET mới (64 hex)."
fi

TURN_MIN_PORT="$(read_env_value "$ENV_FILE" "TURN_MIN_PORT")"
TURN_MIN_PORT="${TURN_MIN_PORT:-49160}"
TURN_MAX_PORT="$(read_env_value "$ENV_FILE" "TURN_MAX_PORT")"
TURN_MAX_PORT="${TURN_MAX_PORT:-49200}"
WEBDESK_MAX_SESSIONS_PER_HOST="$(read_env_value "$ENV_FILE" "WEBDESK_MAX_SESSIONS_PER_HOST")"
WEBDESK_MAX_SESSIONS_PER_HOST="${WEBDESK_MAX_SESSIONS_PER_HOST:-4}"

(
    umask 077
    cat >"$ENV_FILE" <<EOF
# Tên miền trỏ về IP VPS trên Cloudflare (chế độ DNS Only - Đám mây xám)
WEBDESK_DOMAIN=${WEBDESK_DOMAIN}

# Địa chỉ IPv4 Public của VPS
PUBLIC_IP=${PUBLIC_IP}

# Khóa bí mật HMAC dùng chung giữa WebDesk Server và Coturn
WEBDESK_TURN_SECRET=${WEBDESK_TURN_SECRET}

# Cổng relay UDP của Coturn (khớp với firewall)
TURN_MIN_PORT=${TURN_MIN_PORT}
TURN_MAX_PORT=${TURN_MAX_PORT}

# Số phiên đồng thời tối đa trên mỗi máy Host
WEBDESK_MAX_SESSIONS_PER_HOST=${WEBDESK_MAX_SESSIONS_PER_HOST}
EOF
)
chmod 600 "$ENV_FILE"

# 5. Đảm bảo quyền thực thi cho coturn-entrypoint.sh
chmod +x "$ENTRYPOINT_FILE"

# 6. Tự mở cổng trên UFW nếu firewall đang bật
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    echo "==> Phát hiện UFW đang bật. Đang mở các cổng WebDesk & Coturn..."
    ufw allow 80/tcp comment "WebDesk Caddy HTTP" >/dev/null
    ufw allow 443/tcp comment "WebDesk Caddy HTTPS" >/dev/null
    ufw allow 443/udp comment "WebDesk Caddy HTTP/3" >/dev/null
    ufw allow 3478/tcp comment "WebDesk Coturn STUN/TURN TCP" >/dev/null
    ufw allow 3478/udp comment "WebDesk Coturn STUN/TURN UDP" >/dev/null
    ufw allow "${TURN_MIN_PORT}:${TURN_MAX_PORT}/udp" comment "WebDesk Coturn Relay UDP" >/dev/null
else
    echo "==> UFW không bật hoặc chưa cài (bỏ qua bước mở cổng UFW)."
fi

# 7. Build và khởi chạy stack Docker Compose
echo "==> Đang build và khởi chạy webdesk-server, webdesk-caddy, webdesk-coturn..."
docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d --build

# 8. Chờ và kiểm tra trạng thái các container
echo "==> Chờ các dịch vụ ổn định (5 giây)..."
sleep 5
docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" ps

ALL_RUNNING=true
for cname in webdesk-server webdesk-caddy webdesk-coturn; do
    status="$(docker inspect --format '{{.State.Status}}' "$cname" 2>/dev/null || echo "missing")"
    if [[ "$status" != "running" ]]; then
        echo "CẢNH BÁO: Container ${cname} đang ở trạng thái '${status}'." >&2
        ALL_RUNNING=false
    fi
done

# Xác định giá trị Tên (Name) gợi ý cho Cloudflare DNS
IFS='.' read -r -a DOMAIN_PARTS <<<"$WEBDESK_DOMAIN"
if [[ ${#DOMAIN_PARTS[@]} -ge 3 ]]; then
    DNS_NAME="${DOMAIN_PARTS[0]}"
else
    DNS_NAME="@"
fi
DISPLAY_IP="${PUBLIC_IP:-<IPv4_VPS_CUA_BAN>}"

echo ""
echo "========================================================================"
if [[ "$ALL_RUNNING" == "true" ]]; then
    echo " HOÀN TẤT CÀI ĐẶT WEBDESK VPS (CẢ 3 CONTAINER ĐỀU ĐANG CHẠY)"
else
    echo " CÀI ĐẶT XONG NHƯNG CÓ CONTAINER CHƯA RUNNING — HÃY XEM LOG BÊN DƯỚI"
fi
echo "========================================================================"
echo ""
echo "1) Bản ghi Cloudflare DNS cần tạo/kiểm tra:"
echo "   Loại: A  |  Tên: ${DNS_NAME}  |  IPv4: ${DISPLAY_IP}  |  Proxy: DNS only (Đám mây xám)"
echo ""
echo "2) Địa chỉ mở trên điện thoại 4G/5G hoặc máy tính khác:"
echo "   https://${WEBDESK_DOMAIN}"
echo ""
echo "3) Địa chỉ điền vào ô 'Signaling Server URL' trên WebDeskHost.exe (Windows):"
echo "   wss://${WEBDESK_DOMAIN}/ws   (hoặc gõ thẳng: https://${WEBDESK_DOMAIN})"
echo "   Sau đó bấm Reconnect."
echo ""
echo "4) Nếu VPS dùng Cloud Firewall bên ngoài (AWS/Oracle/Vultr/DO...), nhớ mở:"
echo "   TCP: 80, 443, 3478   |   UDP: 443, 3478, ${TURN_MIN_PORT}-${TURN_MAX_PORT}"
echo ""
echo "5) Lệnh xem log khi cần kiểm tra:"
echo "   docker compose -f deploy/docker-compose.yml --env-file deploy/.env logs -f"
echo "========================================================================"
