#!/bin/sh
set -eu

TURN_SECRET="${WEBDESK_TURN_SECRET:-}"
if [ -z "$TURN_SECRET" ] || [ "$TURN_SECRET" = "change_me_with_openssl_rand_hex_32" ]; then
    echo "ERROR: WEBDESK_TURN_SECRET must be set to a strong random secret." >&2
    exit 1
fi

is_ipv4() {
    printf '%s' "$1" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'
}

EXTERNAL_IP="${PUBLIC_IP:-}"
EXTERNAL_IP=$(printf '%s' "$EXTERNAL_IP" | tr -d '[:space:]')

if [ -z "$EXTERNAL_IP" ] && command -v wget >/dev/null 2>&1; then
    for url in "https://api.ipify.org" "https://ifconfig.me/ip"; do
        CANDIDATE=$(wget -qO- -T 4 "$url" 2>/dev/null || true)
        CANDIDATE=$(printf '%s' "$CANDIDATE" | tr -d '[:space:]')
        if is_ipv4 "$CANDIDATE"; then
            EXTERNAL_IP="$CANDIDATE"
            break
        fi
    done
fi

set -- \
    -n \
    --log-file=stdout \
    --listening-port=3478 \
    --min-port="${TURN_MIN_PORT:-49160}" \
    --max-port="${TURN_MAX_PORT:-49200}" \
    --fingerprint \
    --use-auth-secret \
    --static-auth-secret="$TURN_SECRET" \
    --realm="${WEBDESK_DOMAIN:-webdesk.local}" \
    --no-cli \
    --no-tls \
    --no-dtls \
    --no-multicast-peers \
    --no-loopback-peers \
    --denied-peer-ip=0.0.0.0-0.255.255.255 \
    --denied-peer-ip=10.0.0.0-10.255.255.255 \
    --denied-peer-ip=100.64.0.0-100.127.255.255 \
    --denied-peer-ip=127.0.0.0-127.255.255.255 \
    --denied-peer-ip=169.254.0.0-169.254.255.255 \
    --denied-peer-ip=172.16.0.0-172.31.255.255 \
    --denied-peer-ip=192.168.0.0-192.168.255.255 \
    --denied-peer-ip=::1 \
    --denied-peer-ip=fc00::-fdff:ffff:ffff:ffff:ffff:ffff:ffff:ffff \
    --denied-peer-ip=fe80::-febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff

if [ -n "$EXTERNAL_IP" ] && is_ipv4 "$EXTERNAL_IP"; then
    echo "INFO: Starting coturn with external-ip=${EXTERNAL_IP}, realm=${WEBDESK_DOMAIN:-webdesk.local}"
    set -- "$@" --external-ip="$EXTERNAL_IP"
else
    echo "WARN: PUBLIC_IP not set or invalid; starting coturn without --external-ip." >&2
fi

exec turnserver "$@"
