#!/bin/sh
# Expose only the Kount webhook to the internet, through a Cloudflare quick tunnel or Tailscale Funnel.
#
#   sh scripts/kount_tunnel.sh up [cloudflare|funnel]   start the webhook gate and the tunnel, save its URL in Odoo
#   sh scripts/kount_tunnel.sh status                   show the public webhook URL and whether it answers
#   sh scripts/kount_tunnel.sh down                     stop the tunnel and the gate, clear the URL in Odoo
#
# Internet -> https://<public host> -> cloudflared or tailscaled (this machine)
#   -> 127.0.0.1:$KOUNT_GATE_PORT (kount-webhook-gate: POST /kount/webhook only) -> Odoo
# The storefront, login and admin are not reachable through either tunnel.
# cloudflare: no account needed, but the hostname changes on every start and cloudflared must
#   reach Cloudflare on port 7844, which guest and hotel networks often block.
# funnel: a fixed https://<machine>.<tailnet>.ts.net URL that works over port 443; needs Tailscale
#   connected and Funnel allowed for this machine in the tailnet policy.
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
MODEFILE=$STATE/mode
FUNNEL_LOG=$STATE/funnel.log
KOUNT_FUNNEL_PORT=${KOUNT_FUNNEL_PORT:-443}
TS=${TAILSCALE:-$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)}
# http2 runs over TCP 443, which works on networks that block QUIC (UDP 7844).
KOUNT_TUNNEL_PROTOCOL=${KOUNT_TUNNEL_PROTOCOL:-http2}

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

stop_gate() {
    docker compose --profile kount-tunnel stop kount-webhook-gate >/dev/null 2>&1 || true
    docker compose --profile kount-tunnel rm -f kount-webhook-gate >/dev/null 2>&1 || true
}

running() { test -f "$PIDFILE" && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

# Number of live connections from cloudflared to the Cloudflare edge (0 = unreachable).
edge_connections() {
    curl -s -m 5 "http://127.0.0.1:$METRICS_PORT/ready" 2>/dev/null |
        sed -n 's/.*"readyConnections":\([0-9]*\).*/\1/p'
}

# --- Tailscale Funnel -------------------------------------------------------------------------
ts_json() { "$TS" status --json 2>/dev/null; }

# "<BackendState> <DNSName without trailing dot>"
ts_self() {
    ts_json | python3 -I -c 'import json,sys
try: d = json.load(sys.stdin)
except Exception: d = {}
print(d.get("BackendState", "Unknown"), ((d.get("Self") or {}).get("DNSName") or "").rstrip("."))'
}

funnel_origin() {  # $1: DNS name
    if [ "$KOUNT_FUNNEL_PORT" = 443 ]; then echo "https://$1"; else echo "https://$1:$KOUNT_FUNNEL_PORT"; fi
}

# Prints "on" when Funnel is enabled for $1:$KOUNT_FUNNEL_PORT, "used" when that port has another
# serve config, "free" otherwise.
funnel_state() {
    "$TS" funnel status --json 2>/dev/null | python3 -I -c 'import json,sys
host, port, gate = sys.argv[1:4]
try: d = json.load(sys.stdin)
except Exception: d = {}
key = f"{host}:{port}"
handlers = ((d.get("Web") or {}).get(key) or {}).get("Handlers") or {}
ours = handlers.get("/", {}).get("Proxy", "").rstrip("/") == f"http://127.0.0.1:{gate}"
if str(port) in (d.get("TCP") or {}) or handlers:
    print("on" if ours and (d.get("AllowFunnel") or {}).get(key) else "used" if not ours else "off")
else:
    print("free")' "$1" "$KOUNT_FUNNEL_PORT" "$KOUNT_GATE_PORT"
}

funnel_up() {
    [ -x "$TS" ] || command -v "$TS" >/dev/null ||
        { echo "Tailscale not found: install the Tailscale app, or set TAILSCALE=/path/to/tailscale" >&2; exit 1; }
    case "$KOUNT_FUNNEL_PORT" in 443|8443|10000) ;; *)
        echo "KOUNT_FUNNEL_PORT must be 443, 8443 or 10000 (the ports Funnel allows)" >&2; exit 1 ;;
    esac
    set -- $(ts_self)
    [ "${1:-}" = Running ] && [ -n "${2:-}" ] ||
        { echo "Tailscale is not connected (state: ${1:-unknown}). Open the Tailscale app, log in and connect, then rerun." >&2; exit 1; }
    DNS=$2
    case "$(funnel_state "$DNS")" in
    used) echo "Port $KOUNT_FUNNEL_PORT on $DNS already serves something else (tailscale funnel status)." >&2
          echo "Pick another with KOUNT_FUNNEL_PORT=8443 or 10000." >&2; exit 1 ;;
    esac
    docker compose --profile kount-tunnel up -d kount-webhook-gate >/dev/null
    # Without Funnel allowed in the tailnet policy the CLI prints a link and waits: give it 20 s.
    "$TS" funnel --bg --yes --https="$KOUNT_FUNNEL_PORT" "http://127.0.0.1:$KOUNT_GATE_PORT" > "$FUNNEL_LOG" 2>&1 &
    PID=$!
    i=0
    while [ $i -lt 20 ] && kill -0 "$PID" 2>/dev/null; do sleep 1; i=$((i + 1)); done
    if kill -0 "$PID" 2>/dev/null; then kill "$PID" 2>/dev/null || true; fi
    if [ "$(funnel_state "$DNS")" != on ]; then
        "$TS" funnel --https="$KOUNT_FUNNEL_PORT" off >/dev/null 2>&1 || true
        echo "Funnel did not start. Tailscale said:" >&2
        sed 's/^/  /' "$FUNNEL_LOG" >&2
        echo "Allow Funnel for this machine in the Tailscale admin console (Access controls: the" >&2
        echo "\"funnel\" node attribute; HTTPS certificates on), then rerun." >&2
        stop_gate
        exit 1
    fi
    echo funnel > "$MODEFILE"
    URL=$(odoo_set_base_url "$(funnel_origin "$DNS")")
    echo "Funnel up. Register this webhook URL in the Kount portal (it stays the same across restarts):"
    echo "  $URL"
    echo "Only POST /kount/webhook is forwarded. Stop with: make kount-tunnel-stop"
}

public_checks() {  # $1: https origin
    # An unsigned business-shaped POST must be refused by Odoo (401/503), proving the path works.
    CODE=$(curl -s -m 15 -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
        --data '{}' "$1/kount/webhook" || true)
    echo "POST /kount/webhook without signature -> HTTP $CODE (401 or 503 expected)"
    CODE=$(curl -s -m 15 -o /dev/null -w '%{http_code}' "$1/web/login" || true)
    echo "GET /web/login -> HTTP $CODE (404 expected)"
}

# --- Cloudflare quick tunnel ----------------------------------------------------------------
MODE=$(cat "$MODEFILE" 2>/dev/null || echo cloudflare)

case "${1:-}" in
up)
    if grep -qs '^KOUNT_WEBHOOK_BASE_URL=.' kount.env; then
        echo "Note: KOUNT_WEBHOOK_BASE_URL in kount.env overrides the URL this script saves." >&2
    fi
    mkdir -p "$STATE"
    WANT=${2:-cloudflare}
    if [ -f "$MODEFILE" ] && [ "$MODE" != "$WANT" ]; then
        echo "A $MODE tunnel is already set up; run make kount-tunnel-stop first." >&2; exit 1
    fi
    case "$WANT" in
    funnel) funnel_up; exit 0 ;;
    cloudflare) ;;
    *) echo "unknown tunnel kind: $WANT (cloudflare or funnel)" >&2; exit 2 ;;
    esac
    command -v cloudflared >/dev/null || { echo "cloudflared not found: brew install cloudflared" >&2; exit 1; }
    docker compose --profile kount-tunnel up -d kount-webhook-gate >/dev/null
    if ! running; then
        # Empty config: ignore any ~/.cloudflared/config.yml so only the quick tunnel runs.
        : > "$STATE/empty.yml"
        nohup cloudflared tunnel --config "$STATE/empty.yml" --no-autoupdate \
            --protocol "$KOUNT_TUNNEL_PROTOCOL" \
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
    while [ $i -lt 60 ] && [ "$(edge_connections)" = 0 ]; do sleep 1; i=$((i + 1)); done
    [ "$(edge_connections)" != 0 ] ||
        { kill "$(cat "$PIDFILE")" 2>/dev/null; rm -f "$PIDFILE"
          echo "cloudflared cannot reach Cloudflare: this network probably blocks outbound port 7844," >&2
          echo "which Cloudflare tunnels require. Try another network, a VPN, or make kount-funnel. See $LOG" >&2
          stop_gate; exit 1; }
    echo "$HOST" | grep -Eq '^[a-z0-9-]+\.trycloudflare\.com$' ||
        { echo "Unexpected tunnel hostname; refusing to save it" >&2; exit 1; }
    echo cloudflare > "$MODEFILE"
    URL=$(odoo_set_base_url "https://$HOST")
    echo "Tunnel up. Register this webhook URL in the Kount portal:"
    echo "  $URL"
    echo "Only POST /kount/webhook is forwarded. Stop with: sh scripts/kount_tunnel.sh down"
    ;;
status)
    if [ "$MODE" = funnel ] && [ -f "$MODEFILE" ]; then
        set -- $(ts_self)
        STATE_NOW=$( [ "${1:-}" = Running ] && funnel_state "${2:-}" || echo "tailscale-${1:-unknown}" )
        ORIGIN=$(funnel_origin "${2:-?}")
        echo "Tailscale Funnel: $ORIGIN/kount/webhook (funnel $STATE_NOW)"
        if [ "$STATE_NOW" != on ]; then
            echo "Not serving: webhooks cannot arrive. Connect Tailscale, then make kount-funnel." >&2
            exit 1
        fi
        echo "(Checked from this machine, which reaches its own Funnel over the tailnet.)"
        public_checks "$ORIGIN"
    elif running; then
        HOST=$(curl -fsS "http://127.0.0.1:$METRICS_PORT/quicktunnel" 2>/dev/null |
            sed -n 's/.*"hostname":"\([^"]*\)".*/\1/p')
        echo "cloudflared running (pid $(cat "$PIDFILE")): https://$HOST/kount/webhook"
        CONNS=$(edge_connections)
        echo "Connections to Cloudflare: ${CONNS:-unknown}"
        if [ "${CONNS:-0}" = 0 ]; then
            echo "Not connected: webhooks cannot arrive. Restart with make kount-tunnel-stop kount-tunnel (new URL)." >&2
            exit 1
        fi
        public_checks "https://$HOST"
    else
        echo "Tunnel not running"
    fi
    ;;
down)
    if [ "$MODE" = funnel ] && [ -f "$MODEFILE" ]; then
        "$TS" funnel --https="$KOUNT_FUNNEL_PORT" off >/dev/null 2>&1 ||
            echo "Could not turn Funnel off (is Tailscale connected?); check: tailscale funnel status" >&2
    fi
    rm -f "$MODEFILE"
    if running; then kill "$(cat "$PIDFILE")"; fi
    rm -f "$PIDFILE"
    stop_gate
    URL=$(odoo_set_base_url '')
    echo "Tunnel stopped. Webhook URL in Odoo is back to: $URL"
    ;;
*)
    echo "usage: sh scripts/kount_tunnel.sh up [cloudflare|funnel]|status|down" >&2
    exit 2
    ;;
esac
