#!/bin/sh
# Expose only the Kount webhook through a Cloudflare quick tunnel.
#
#   sh scripts/kount_tunnel.sh up       start the webhook gate and the tunnel, save its URL in Odoo
#   sh scripts/kount_tunnel.sh status   show the public webhook URL and whether it answers
#   sh scripts/kount_tunnel.sh down     stop the tunnel and the gate, clear the URL in Odoo
#
# Internet -> https://<random>.trycloudflare.com -> cloudflared (this machine)
#   -> 127.0.0.1:$KOUNT_GATE_PORT (kount-webhook-gate: POST /kount/webhook only) -> Odoo
# The storefront, login and admin are not reachable through the tunnel.
# A quick tunnel needs no Cloudflare account, but its hostname changes on every start: register
# the printed URL in the Kount portal each time. For a fixed URL use a named tunnel (KOUNT.md).
set -eu
cd "$(dirname "$0")/.."
test -f .env || { echo "Run make env first" >&2; exit 1; }
PORT=$(sed -n 's/^PORT=//p' .env | tail -1)
PORT=${PORT:-8069}
DB=${DB:-reference}
KOUNT_GATE_PORT=${KOUNT_GATE_PORT:-$((PORT + 1000))}
METRICS_PORT=$((KOUNT_GATE_PORT + 1))
export KOUNT_GATE_PORT
STATE=.kount-tunnel
PIDFILE=$STATE/cloudflared.pid
LOG=$STATE/cloudflared.log

odoo_set_base_url() {  # $1: https origin or empty
    printf '%s\n' \
        "w = env['website'].search([], order='id', limit=1)" \
        "w.sudo().write({'kount_webhook_base_url': '$1' or False})" \
        "env.cr.commit()" \
        "env.registry.signal_changes()" \
        "print('KOUNT_WEBHOOK_URL', w.sudo().kount_webhook_url())" |
        docker compose exec -T web /entrypoint.sh odoo shell -d "$DB" --no-http --log-level=error 2>/dev/null |
        sed -n 's/^KOUNT_WEBHOOK_URL //p'
}

running() { test -f "$PIDFILE" && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

case "${1:-}" in
up)
    command -v cloudflared >/dev/null || { echo "cloudflared not found: brew install cloudflared" >&2; exit 1; }
    if grep -qs '^KOUNT_WEBHOOK_BASE_URL=.' kount.env; then
        echo "Note: KOUNT_WEBHOOK_BASE_URL in kount.env overrides the URL this script saves." >&2
    fi
    mkdir -p "$STATE"
    docker compose --profile kount-tunnel up -d kount-webhook-gate >/dev/null
    if ! running; then
        # Empty config: ignore any ~/.cloudflared/config.yml so only the quick tunnel runs.
        : > "$STATE/empty.yml"
        nohup cloudflared tunnel --config "$STATE/empty.yml" --no-autoupdate \
            --metrics "127.0.0.1:$METRICS_PORT" --url "http://127.0.0.1:$KOUNT_GATE_PORT" \
            > "$LOG" 2>&1 &
        echo $! > "$PIDFILE"
    fi
    HOST=''
    i=0
    while [ $i -lt 60 ] && [ -z "$HOST" ]; do
        HOST=$(curl -fsS "http://127.0.0.1:$METRICS_PORT/quicktunnel" 2>/dev/null |
            sed -n 's/.*"hostname":"\([^"]*\)".*/\1/p')
        [ -n "$HOST" ] || { sleep 1; i=$((i + 1)); }
        running || { echo "cloudflared exited; see $LOG" >&2; exit 1; }
    done
    [ -n "$HOST" ] || { echo "No tunnel hostname after 60s; see $LOG" >&2; exit 1; }
    echo "$HOST" | grep -Eq '^[a-z0-9-]+\.trycloudflare\.com$' ||
        { echo "Unexpected tunnel hostname; refusing to save it" >&2; exit 1; }
    URL=$(odoo_set_base_url "https://$HOST")
    echo "Tunnel up. Register this webhook URL in the Kount portal:"
    echo "  $URL"
    echo "Only POST /kount/webhook is forwarded. Stop with: sh scripts/kount_tunnel.sh down"
    ;;
status)
    if running; then
        HOST=$(curl -fsS "http://127.0.0.1:$METRICS_PORT/quicktunnel" 2>/dev/null |
            sed -n 's/.*"hostname":"\([^"]*\)".*/\1/p')
        echo "cloudflared running (pid $(cat "$PIDFILE")): https://$HOST/kount/webhook"
        # An unsigned business-shaped POST must be refused by Odoo (401/503), proving the path works.
        CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
            --data '{}' "https://$HOST/kount/webhook" || true)
        echo "Public POST /kount/webhook without signature -> HTTP $CODE (401 or 503 expected)"
        CODE=$(curl -s -o /dev/null -w '%{http_code}' "https://$HOST/web/login" || true)
        echo "Public GET /web/login -> HTTP $CODE (404 expected)"
    else
        echo "Tunnel not running"
    fi
    ;;
down)
    if running; then kill "$(cat "$PIDFILE")"; fi
    rm -f "$PIDFILE"
    docker compose --profile kount-tunnel stop kount-webhook-gate >/dev/null 2>&1 || true
    docker compose --profile kount-tunnel rm -f kount-webhook-gate >/dev/null 2>&1 || true
    URL=$(odoo_set_base_url '')
    echo "Tunnel stopped. Webhook URL in Odoo is back to: $URL"
    ;;
*)
    echo "usage: sh scripts/kount_tunnel.sh up|status|down" >&2
    exit 2
    ;;
esac
