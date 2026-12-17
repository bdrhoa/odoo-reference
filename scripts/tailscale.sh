#!/bin/sh
# Tailscale access for the Authorize.Net store.
#
#   sh scripts/tailscale.sh up       serve the store on the tailnet, open the webhook Funnel,
#                                    register the Authorize.Net webhook
#   sh scripts/tailscale.sh status   show the URLs and check that each one answers
#   sh scripts/tailscale.sh down     remove this store's Serve and Funnel entries
#
# Tailnet only (Tailscale Serve, trusted ts.net certificate):
#   https://<machine>.<tailnet>.ts.net:$TS_STORE_PORT -> 127.0.0.1:$PORT (Odoo)
# Internet (Tailscale Funnel), webhook only:
#   https://<machine>.<tailnet>.ts.net:$TS_WEBHOOK_PORT -> 127.0.0.1:$WEBHOOK_RELAY_PORT
#   -> Caddy relay (POST /payment/authorize/webhook only, everything else 404) -> Odoo
# Authorize.Net delivers webhooks only to port 443 (notifications to :10000 stayed RetryPending),
# so the webhook takes 443. The Kount branches' Funnel uses 443 too: one store runs at a time,
# `up` repoints both entries at the current checkout and `down` (make stop) releases them.
set -eu
cd "$(dirname "$0")/.."
test -f .env || { echo "Run make env first" >&2; exit 1; }
setting() { sed -n "s/^$1=//p" .env | tail -1; }
PORT=$(setting PORT); PORT=${PORT:-8069}
RELAY=$(setting WEBHOOK_RELAY_PORT); RELAY=${RELAY:-9443}
TS_STORE_PORT=${TS_STORE_PORT:-8443}
TS_WEBHOOK_PORT=${TS_WEBHOOK_PORT:-443}
WEBHOOK_PATH=/payment/authorize/webhook
TS=${TAILSCALE:-$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)}

case "$TS_WEBHOOK_PORT" in 443|8443|10000) ;; *)
    echo "TS_WEBHOOK_PORT must be 443, 8443 or 10000 (the ports Funnel allows)" >&2; exit 1 ;;
esac
[ "$TS_STORE_PORT" != "$TS_WEBHOOK_PORT" ] || { echo "Store and webhook need different ports" >&2; exit 1; }

# "<BackendState> <DNSName without trailing dot>"
ts_self() {
    "$TS" status --json 2>/dev/null | python3 -I -c 'import json,sys
try: d = json.load(sys.stdin)
except Exception: d = {}
print(d.get("BackendState", "Unknown"), ((d.get("Self") or {}).get("DNSName") or "").rstrip("."))'
}

# Proxy target currently configured for $1:$2 ("" when none), and whether Funnel is on there.
ts_entry() {
    "$TS" serve status --json 2>/dev/null | python3 -I -c 'import json,sys
host, port = sys.argv[1:3]
try: d = json.load(sys.stdin)
except Exception: d = {}
key = f"{host}:{port}"
proxy = (((d.get("Web") or {}).get(key) or {}).get("Handlers") or {}).get("/", {}).get("Proxy", "")
print(proxy.rstrip("/") or "-", "funnel" if (d.get("AllowFunnel") or {}).get(key) else "tailnet")' "$1" "$2"
}

public_origin() {
    if [ "$TS_WEBHOOK_PORT" = 443 ]; then echo "https://$DNS"; else echo "https://$DNS:$TS_WEBHOOK_PORT"; fi
}

connected() {
    if ! [ -x "$TS" ] && ! command -v "$TS" >/dev/null 2>&1; then
        echo "Tailscale not found: install the Tailscale app, or set TAILSCALE=/path/to/tailscale" >&2
        return 1
    fi
    set -- $(ts_self)
    if [ "${1:-}" != Running ] || [ -z "${2:-}" ]; then
        echo "Tailscale is not connected (state: ${1:-unknown}). Open the Tailscale app and connect." >&2
        return 1
    fi
    DNS=$2
}

# Register (or reuse) the Authorize.Net webhook for $1 and save its ID in Odoo.
register_webhook() {
    printf '%s\n' \
        "from odoo.addons.payment_authorize import const" \
        "url = '$1'" \
        "p = env.ref('payment.payment_provider_authorize')" \
        "if not (p.authorize_login and p.authorize_transaction_key and p.authorize_signature_key):" \
        "    print('WEBHOOK skipped: no AUTHORIZE_* sandbox credentials')" \
        "else:" \
        "    body = {'url': url, 'eventTypes': sorted(const.HANDLED_WEBHOOK_EVENTS), 'status': 'active'}" \
        "    hooks = p._send_api_request('GET', '/rest/v1/webhooks') or []" \
        "    match = [h for h in hooks if h.get('url') == url]" \
        "    if match:" \
        "        hook_id = match[0]['webhookId']" \
        "        # Authorize.Net answers MISSING_DATA to an update that changes nothing." \
        "        change = {k: v for k, v in body.items() if k != 'url' and (sorted(match[0].get(k) or []) if k == 'eventTypes' else match[0].get(k)) != v}" \
        "        if change:" \
        "            p._send_api_request('PUT', '/rest/v1/webhooks/' + hook_id, json=change)" \
        "        state = 'updated' if change else 'reused'" \
        "    else:" \
        "        name = 'odoo_' + env.company.name.replace(' ', '_')" \
        "        hook_id = p._send_api_request('POST', '/rest/v1/webhooks', json=dict(body, name=''.join(c for c in name if c.isalnum() or c == '_')))['webhookId']" \
        "        state = 'created'" \
        "    p.authorize_webhook_id = hook_id" \
        "    env.cr.commit()" \
        "    print('WEBHOOK', state, hook_id)" |
        docker compose exec -T web /entrypoint.sh odoo shell -d reference --no-http --log-level=error 2>&1 |
        sed -n 's/^WEBHOOK //p'
}

up() {
    connected || { echo "Skipping Tailscale setup; https://localhost:${HTTPS_PORT:-8443} still works." >&2; return 0; }
    set -- $(ts_entry "$DNS" "$TS_STORE_PORT")
    if [ "$1" != - ] && [ "$1" != "http://127.0.0.1:$PORT" ]; then
        echo "Repointing tailnet port $TS_STORE_PORT (was $1, $2)"
    fi
    "$TS" serve --bg --yes --https="$TS_STORE_PORT" "http://127.0.0.1:$PORT" >/dev/null
    # Without Funnel allowed in the tailnet policy the CLI prints a link and waits: give it 20 s.
    set -- $(ts_entry "$DNS" "$TS_WEBHOOK_PORT")
    if [ "$1" != - ] && [ "$1" != "http://127.0.0.1:$RELAY" ]; then
        echo "Taking public port $TS_WEBHOOK_PORT for the webhook (was $1, $2)"
    fi
    log=$(mktemp)
    "$TS" funnel --bg --yes --https="$TS_WEBHOOK_PORT" "http://127.0.0.1:$RELAY" > "$log" 2>&1 &
    pid=$!
    i=0
    while [ $i -lt 20 ] && kill -0 "$pid" 2>/dev/null; do sleep 1; i=$((i + 1)); done
    kill "$pid" 2>/dev/null || true
    set -- $(ts_entry "$DNS" "$TS_WEBHOOK_PORT")
    if [ "$1" != "http://127.0.0.1:$RELAY" ] || [ "$2" != funnel ]; then
        echo "Funnel did not start on port $TS_WEBHOOK_PORT. Tailscale said:" >&2
        sed 's/^/  /' "$log" >&2
        echo "Allow Funnel for this machine in the Tailscale admin console, then run make tunnel." >&2
        rm -f "$log"
        return 1
    fi
    rm -f "$log"
    hook="$(public_origin)$WEBHOOK_PATH"
    result=$(register_webhook "$hook")
    echo "Store (tailnet only, trusted https): https://$DNS:$TS_STORE_PORT/shop"
    echo "Webhook (internet, POST only):       $hook"
    echo "Authorize.Net webhook:               ${result:-registration failed, see make logs}"
}

check() {  # $1 label, $2 expected code, rest curl args
    label=$1; want=$2; shift 2
    code=$(curl -s -m 15 -o /dev/null -w '%{http_code}' "$@" || true)
    if [ "$code" = "$want" ]; then mark=ok; else mark=FAIL; fi
    printf '  %-4s %s -> HTTP %s (expected %s)\n' "$mark" "$label" "$code" "$want"
    [ "$mark" = ok ]
}

status() {
    connected || return 1
    set -- $(ts_entry "$DNS" "$TS_STORE_PORT"); echo "Tailnet :$TS_STORE_PORT -> $1 ($2)"
    set -- $(ts_entry "$DNS" "$TS_WEBHOOK_PORT"); echo "Funnel  :$TS_WEBHOOK_PORT -> $1 ($2)"
    ok=0
    check "GET store on tailnet" 200 "https://$DNS:$TS_STORE_PORT/shop" || ok=1
    # Odoo acknowledges an empty notification with 200; the relay must refuse anything else.
    check "POST webhook via Funnel" 200 -X POST -H 'Content-Type: application/json' --data '{}' \
        "$(public_origin)$WEBHOOK_PATH" || ok=1
    check "GET /web/login via Funnel" 404 "$(public_origin)/web/login" || ok=1
    return $ok
}

down() {
    connected || return 0
    set -- $(ts_entry "$DNS" "$TS_STORE_PORT")
    [ "$1" = "http://127.0.0.1:$PORT" ] && "$TS" serve --https="$TS_STORE_PORT" off >/dev/null && echo "Tailnet :$TS_STORE_PORT off"
    set -- $(ts_entry "$DNS" "$TS_WEBHOOK_PORT")
    [ "$1" = "http://127.0.0.1:$RELAY" ] && "$TS" funnel --https="$TS_WEBHOOK_PORT" off >/dev/null && echo "Funnel :$TS_WEBHOOK_PORT off"
    return 0
}

case "${1:-}" in
up) up ;;
status) status ;;
down) down ;;
*) echo "usage: sh scripts/tailscale.sh up|status|down" >&2; exit 2 ;;
esac
