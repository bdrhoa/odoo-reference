# Kount 360 fraud prevention

The `sale_kount` add-on ([addons/sale_kount](addons/sale_kount)) screens online payments for sales orders with Kount 360 Payments Fraud (Commerce API v2) before the payment provider is asked to authorize them. It collects device data in the browser, reports later payment events to Kount, handles Kount reviewer decisions by signed webhook, and blocks deliveries until a fraud outcome allows them. It defaults to the Kount **Sandbox** and is **off** until enabled.

Status: implemented and tested against a local Kount test double only. No call has been made to Kount Sandbox or Production. See [What is verified](#what-is-verified) before relying on any behaviour.

## How it works

**Workflow: pre-authorization screening.** Every online payment in Odoo creates a `payment.transaction` and then asks for its processing values before contacting the provider. The add-on hooks that step (`_get_processing_values`) and saved-token charges (`_charge_with_token`). This covers:

- website checkout, guest and signed in (`/shop/payment/transaction/<order>`)
- portal payment of a quotation or order (`/my/orders/<id>/transaction`)
- payment links for a sales order (`/payment/pay`)
- saved-token and express checkout (disabled in the seed, covered by the same hooks)

Screened transactions are top-level online payments for exactly one sales order with a positive amount. Refund, capture and void child transactions, validation (zero amount) and invoice-only payments are not screened.

| Kount result | Customer | Payment | Order and delivery |
| --- | --- | --- | --- |
| APPROVE | Pays normally | Sent to the provider | Normal Odoo flow |
| DECLINE | "We could not accept this payment…" | Never sent to the provider; transaction set to error | Quotation stays unconfirmed |
| REVIEW | Pays normally | Authorized, then **always captured** by the recovery job | Delivery blocked until a reviewer approves **and** capture is confirmed |
| Outcome unknown (timeout, lost response, 429/5xx, unusable success) | "We could not confirm your payment… on hold" | Not sent; no automatic replay; no fallback | Order held, to-do activity for the salesperson; later attempts for the order stay held until resolved |
| Definitive failure (request not sent, permanent 4xx) | As the fallback decides | `KOUNT_FALLBACK_DECISION` (default APPROVE), recorded as *Local fallback (not a Kount decision)* | As APPROVE or DECLINE |
| Token failure or invalid configuration | "Payment is temporarily unavailable…" | Not sent; never falls back | Nothing created |

**Durability.** Each evaluation (`kount.evaluation`) is written in its own committed database cursor: intent before sending (`pending`), `sending` just before the POST, and the outcome after it. A crash or a rolled-back request therefore never loses the fact that Kount may have received the order. A unique claim on (transaction reference, order content) means that when Odoo re-runs a request after a serialization failure, the saved outcome is reused, never re-sent. The Kount `merchantTransactionId` is the attempt ID.

**Reviewer decisions.** `POST /kount/webhook` ([controllers/webhooks/kount.py](addons/sale_kount/controllers/webhooks/kount.py)) verifies RSA-PSS SHA-256 (MGF1 SHA-256, 32-byte salt) over the `X-Event-Timestamp` text plus the raw body, with the portal public key. It also enforces a freshness window (45 minutes back, 5 minutes ahead), stores every event once (deduplicated by event ID) and processes it under a row lock.
- APPROVE releases delivery once capture is confirmed.
- DECLINE voids an authorization or refunds a captured payment exactly once, through the provider, and keeps delivery blocked. A decline that arrives before the payment settles waits for it.
- Opposing decisions: the first is kept, both are recorded, the order is escalated and delivery stays blocked.
- Events that arrive before Kount's response was saved are deferred and retried by the recovery job.
- An unsigned `Webhook.TestPing` returns 200 and changes nothing.
- Business events are refused with 503 until a public key is configured.

**Fulfillment gate.** Validating an outgoing delivery for a sales order (`button_validate` and `_action_done`) raises an error while any evaluation for that order is unresolved, declined, under open review, waiting for capture, in reviewer conflict, or flagged because a payment progressed although screening refused it. If a hold appears after a delivery was already completed, the order gets an escalation activity.

**Lifecycle reporting.** Payment state changes queue `kount.report` rows: PENDING, AUTHORIZED, CAPTURED, ERROR, CANCELED (void), SENT_FOR_REFUND, REFUNDED and REFUND_FAILED. A cron sends them as `PATCH /commerce/v2/orders/{orderId}`, in order per attempt.
- An update that was definitely not sent is retried with backoff, up to 8 tries.
- An update whose outcome is unknown, or that was rejected, is escalated and is never resent automatically. An operator uses **Requeue** after checking the Kount portal.
- Fallback attempts have no Kount order and are skipped.

**Device data collection.** On every storefront and portal page, when screening is enabled, [static/src/ddc/loader.js](addons/sale_kount/static/src/ddc/loader.js) fetches a per-browser-session ID from `/kount/ddc/config`, loads the Kount Web Client SDK from the store itself and reports completion to `/kount/ddc/collected`. The payment form waits for collection for at most `KOUNT_DDC_WAIT_MS` before creating the transaction. The session ID is sent as `deviceSessionId` only when that browser session reported a completed collection. Otherwise it is omitted and the evaluation records `not_collected`, never a substitute ID.

**Payment data.** Odoo providers tokenize cards in the browser, so no PAN, BIN or last4 reaches Odoo: `payment.type` is `NONE` and no `paymentToken` is sent. Timestamps are omitted because the published schema's date-time pattern rejects its own examples. Private, loopback and documentation IP addresses are not sent as `userIp`.

**HTTP client.** [services/client.py](addons/sale_kount/services/client.py) uses `urllib3.util.Retry` through a `requests` adapter. Both ship in the pinned Odoo image, so nothing new is installed in the container. It applies exponential backoff with jitter, honours Retry-After, uses a per-attempt timeout and one shared deadline for the whole operation, counts token requests separately from API requests, and refreshes the token once on 401.
- Token requests and reads retry on 408, 429 and 5xx.
- Writes (evaluate, update) retry only when the connection was never established.
- Bearer tokens are cached per process, keyed by environment, token URL, client ID and an API key digest, until 60 s before expiry.

## Configuration

Kount is configured **per website**: **Website → Configuration → Settings**, choose the website in the selector at the top, then the **Kount 360 Fraud Prevention** block (administrators only). Each website has its own on/off switch, credentials, webhook public key and limits, stored on the `website` record. The website **name** is sent as the Kount `channel`. Orders are screened with their own website's settings. The webhook and device data collection use the website that matches the request's domain, and events verified with one website's key are never applied to another website's order.

Precedence: a non-empty environment variable, which applies to **every** website, then the website's saved value, then the default. Environment values are shown read-only on every website. All of a website's values are validated together when you click Save. An invalid combination is refused with a message naming each problem (for example "Screening is enabled but the Kount API key is missing"), and nothing is saved. A configuration that becomes invalid through environment variables refuses payments with "temporarily unavailable" rather than silently changing policy.

| Variable | Default | Meaning |
| --- | --- | --- |
| `KOUNT_ENABLED` | `false` | Screen payments. Requires client ID and API key |
| `KOUNT_ENVIRONMENT` | `SANDBOX` | `SANDBOX`: `login-uat.equifax.com`, `api-sandbox.kount.com`, DDC `TEST`. `PRODUCTION`: `login.equifax.com`, `api.kount.com`, DDC `PROD` |
| `KOUNT_CLIENT_ID` | — | Kount 360 client ID (authentication and device collection) |
| `KOUNT_API_KEY` | — | Portal API key, without a `Basic ` prefix. Write-only in Settings |
| `KOUNT_MAX_RETRIES` | `2` | Additional attempts, 0–3 |
| `KOUNT_FALLBACK_DECISION` | `APPROVE` | `APPROVE` or `DECLINE`, used only after a definitive Evaluate Order failure |
| `KOUNT_WEBHOOK_PUBLIC_KEY` | — | Portal RSA public key, pasted exactly as the portal shows it: one base64 line starting `MII…` (PEM also accepted). Settings shows its SHA-256 fingerprint |
| `KOUNT_TIMEOUT_SECONDS` | `5` | Per-attempt timeout (1–30) |
| `KOUNT_DEADLINE_SECONDS` | `15` | Whole-operation budget (2–60) |
| `KOUNT_WEBHOOK_MAX_AGE_SECONDS` | `2700` | Oldest accepted webhook timestamp |
| `KOUNT_WEBHOOK_MAX_FUTURE_SKEW_SECONDS` | `300` | Newest accepted webhook timestamp |
| `KOUNT_DDC_WAIT_MS` | `3000` | Longest checkout wait for device collection |
| `KOUNT_WEBHOOK_BASE_URL` | website URL | Public HTTPS origin (scheme and host only) that reaches this store's webhook, such as a tunnel. Set automatically by `make kount-tunnel` |
| `KOUNT_TEST_DOUBLE_URL` | — | Development only, Settings only, SANDBOX only: send token and order requests to a loopback, `.localhost` or `.test` host |

Environment values reach the Odoo container only from an optional, gitignored `kount.env` file next to `docker-compose.yml`. Copy [kount.env.example](kount.env.example). Compose deliberately does **not** read `KOUNT_*` variables from your shell: credentials exported for other tools, such as the Kount Developer MCP, are therefore never inherited by the store. After editing `kount.env`, run `docker compose up -d` to recreate the web container. Settings changes apply to the next payment, and saving them clears cached tokens.

An API key saved in Settings is stored on the website record (readable only by administrators), like other Odoo provider keys, and is never displayed again: leave the field empty to keep it. Prefer `kount.env` for real credentials when every website uses the same Kount account.

Upgrading from module version 1.0 copies the old global settings (`sale_kount.*` system parameters) to every website and deletes the parameters.

### Setup and deployment

```sh
make tools        # npm ci, Playwright, and copies the pinned Kount Web Client SDK into the add-on
make init         # installs sale_kount with the other modules (stops web first)
make start
```

- **SDK pinning.** `@kount/kount-web-client-sdk` is pinned to exactly 2.2.4 in `package.json`, with integrity in `package-lock.json` and no install scripts. [scripts/kount_sdk.sh](scripts/kount_sdk.sh) checks the file's SHA-256 and copies it to `addons/sale_kount/static/lib/`. That folder is gitignored because the SDK licence does not permit redistribution. Run `make tools`, or `sh scripts/kount_sdk.sh` after `npm ci`, on every machine and in every deployment build.
- **Existing store.** Install the module with `make init`, or from Apps in developer mode, then `make start`.
- **Crons.** Two scheduled actions are created by module data and need no setup:
  - **Kount: recover screening, REVIEW capture, refunds and deferred webhooks** (every 5 minutes) handles stale attempts, reconciliation, REVIEW capture, reviewer refunds and deferred webhooks.
  - **Kount: send payment lifecycle updates** (every 2 minutes) sends payment updates.
  Odoo also triggers both immediately when there is work. They need Odoo's cron runner, which is enabled in this image.

### Exposing the webhook with a tunnel

Kount must reach `/kount/webhook` over public HTTPS. On a developer machine:

```bash
make kount-tunnel          # Cloudflare quick tunnel; prints the webhook URL to register in the Kount portal
make kount-funnel          # or Tailscale Funnel: a fixed URL that works on networks allowing only port 443
make kount-tunnel-status   # public URL, connection state, and a check that only the webhook path answers
make kount-tunnel-stop     # stop whichever is running; Odoo's webhook URL goes back to the website URL
```

Both kinds put the same `kount-webhook-gate` in front of Odoo, so only `POST /kount/webhook` is reachable. Run one at a time.

**Tailscale Funnel** publishes the gate at `https://<machine>.<tailnet>.ts.net/kount/webhook`. The URL stays the same across restarts and network changes, so it is registered in the Kount portal once. Tailscale connects over port 443, so it works where Cloudflare's port 7844 is blocked. One-time setup by the tailnet admin: enable MagicDNS and HTTPS certificates, and allow Funnel for this machine (the `funnel` node attribute in Access controls; `tailscale funnel` prints the exact link if it is missing). The Tailscale app must be connected while webhooks are expected. `KOUNT_FUNNEL_PORT` picks the public port (443 by default; Funnel also allows 8443 and 10000); the script refuses a port that already serves something else. `make kount-tunnel-status` checks from this machine, which reaches its own Funnel over the tailnet, so it confirms the route but not reachability from the internet.

**Cloudflare quick tunnel:**

`make kount-tunnel` starts the `kount-webhook-gate` Compose service (profile `kount-tunnel`, loopback port `PORT + 1000`). The gate forwards exactly `POST /kount/webhook`, with bodies up to 1 MiB, to Odoo and answers 404 to everything else. The storefront, login, admin and database manager are therefore never exposed. The script then runs a Cloudflare quick tunnel from the locally installed `cloudflared` (`brew install cloudflared`; no Cloudflare account needed) to the gate. It saves the tunnel's `https://….trycloudflare.com` origin as the first website's **Public webhook base URL**, and the webhook URL in Settings follows it. Tunnel state and logs are kept in the gitignored `.kount-tunnel/`.

A quick tunnel's hostname changes on every start, so you have to update the webhook URL in the Kount portal each time, and quick tunnels come with no uptime guarantee.

The tunnel uses HTTP/2 over TCP 443 (`KOUNT_TUNNEL_PROTOCOL`, default `http2`) because some networks block cloudflared's default QUIC (UDP 7844). Either way cloudflared must reach Cloudflare on port 7844; on a network that allows only ports 80 and 443 (common on guest and hotel Wi-Fi) no Cloudflare tunnel can connect, and `make kount-tunnel` stops with that message. Use another network or a VPN. When the machine changes networks or sleeps, cloudflared may lose its connection to Cloudflare while still running; webhooks then fail at Cloudflare and never reach the store. `make kount-tunnel-status` shows the number of connections to Cloudflare and fails when it is 0; restart with `make kount-tunnel-stop kount-tunnel` and register the new URL. For a fixed URL, use a named tunnel on a domain you control in Cloudflare:

```bash
cloudflared tunnel login
cloudflared tunnel create kount-odoo
cloudflared tunnel route dns kount-odoo kount-webhook.example.com
cloudflared tunnel run --url http://127.0.0.1:9071 kount-odoo   # gate port = PORT + 1000
```

Start the gate with `docker compose --profile kount-tunnel up -d kount-webhook-gate`, then set **Public webhook base URL** to `https://kount-webhook.example.com` (or `KOUNT_WEBHOOK_BASE_URL` in `kount.env`) and register the URL once. Incoming webhooks are matched to the website whose public webhook base URL has the request's hostname, and that website's public key verifies them.

### Operating it

- **Sales → Reporting → Kount → Evaluations.**
  - Filter *Needs attention*.
  - For an unknown outcome with a Kount order ID, use **Reconcile now**.
  - When the Kount order ID is missing, find the order in the portal by its merchant order ID (the sales order name), enter it and reconcile. The read must match this attempt's `merchantTransactionId` before the decision is accepted.
  - **Close attempt** releases a hold only after the portal confirms that nothing needs action.
- **Lifecycle Updates.** Requeue unknown or rejected updates after checking the portal.
- **Webhook Events** (administrators). Shows each delivery, its signature verification, processing state and key fingerprint.
- **Sales order.** A **Kount** smart button and a hold banner show the current status.
- Logs never contain request bodies, signatures, tokens or keys: only reasons, sizes, hashes and fingerprints.

## Required external setup

| Item | Who | Status |
| --- | --- | --- |
| Kount 360 Sandbox client ID and API key in `kount.env` (or Settings) on the store host | Merchant/Kount account owner | Pending |
| A public HTTPS URL that reaches `/kount/webhook`; Kount cannot reach `localhost`. For development, `make kount-tunnel` (Cloudflare quick tunnel, webhook path only) | Store operator / hosting | Tooling ready; not started. Settings warns while the URL is not HTTPS |
| Register the webhook URL shown read-only in Settings (`<base>/kount/webhook`) in the Kount portal for order status / reviewer decision events | Kount portal administrator | Pending |
| Copy the portal's webhook public key into `KOUNT_WEBHOOK_PUBLIC_KEY`, then compare the fingerprint in Settings | Kount portal administrator + store operator | Pending |
| Allow outbound HTTPS from Odoo to `login-uat.equifax.com` and `api-sandbox.kount.com` (Production: `login.equifax.com`, `api.kount.com`). Allow the browser to load `tst.kaptcha.com` (Production `ssl.kaptcha.com`), including in any Content-Security-Policy | Hosting / network | Pending |
| Real payment provider: Odoo's own provider webhook registration (per provider docs) must be working so authorizations, captures and refunds reach Odoo. The Demo provider needs none | Store operator | Not applicable to Demo |
| Set `KOUNT_ENABLED=true`, then run the Sandbox verification below | Store operator, with approval | Pending |

### Sandbox verification still to do (needs approval and the items above)

1. With Sandbox credentials and a public HTTPS URL, check out with synthetic data and confirm that a Kount order appears in the portal. Confirm its `merchantOrderId` (the sales order name) and `merchantTransactionId` (the attempt ID shown in Evaluations).
2. Confirm that device data is attached to that order: Evaluations should show *Collected* and a Kount device ID.
3. Force REVIEW with a Sandbox rule, then approve and decline in the portal. Confirm that the signed webhook is applied, capture and refund happen, and delivery is released or blocked.
4. Confirm that PATCH updates are accepted, and record the real response shape.
5. Use the portal's webhook test button to check the ping response.

## What is verified

All verification so far is local, with synthetic customers and the Demo provider. The only observed provider is a local Kount test double. These are **mock-tested**, not Sandbox-observed.

| Check | How | Result |
| --- | --- | --- |
| 78 Odoo tests (`/sale_kount`) | `--test-enable --test-tags /sale_kount` on a disposable database; HTTP stub on 127.0.0.1 | 78 passed |
| 3 browser tests ([tests/e2e/kount.spec.js](tests/e2e/kount.spec.js)) | Real website checkout on the running store. Stub on the container loopback. Every non-local browser request aborted | approve, decline, review passed |
| Existing store suite ([tests/e2e/store.spec.js](tests/e2e/store.spec.js)) | With the module installed and Kount disabled | 8 passed (no regression) |
| Kount Developer MCP `validate_order_payload` | Mapped evaluation payload from a real checkout, and authorization, refund and void PATCH bodies | all `valid` |
| Kount Developer MCP `check_integration_readiness` | Caller-reported evidence (`mock_tested`) | see below |

Run them:

```sh
docker compose run --rm -T web odoo -d kount_test --db-filter='^kount_test$' --stop-after-init \
  -i website_sale_stock,sale_management,payment_demo,delivery,auth_signup,l10n_us,sale_kount \
  --test-enable --test-tags /sale_kount --http-port=8169
make test         # includes tests/e2e/kount.spec.js; it enables Kount against a stub and disables it afterwards
```

The browser test needs no Kount credentials. It writes synthetic Kount settings into the store, runs a stub inside the web container and resets the settings when it finishes.

Unit and integration coverage includes:
- configuration precedence, validation and key formats
- token request shape, caching, retries at 0, 2 and 3, Retry-After, deadline and 401 refresh
- classification of 503, 429, 400, lost responses, timeouts and malformed success responses
- payload mapping
- APPROVE, DECLINE and REVIEW, fallback in both directions, token failure and invalid configuration
- a lost response surviving restart and redelivery without replay, a re-run request reusing a decision, an in-flight attempt blocking another, and crash recovery
- reconciliation (match, mismatch, operator-entered ID) and closing an attempt
- bypass detection
- REVIEW capture and release at the delivery boundary
- reviewer decline refund, void, and decline before settlement, with no repeated refund on stale callbacks
- conflicting, duplicate, early and mismatched webhooks
- lifecycle reporting (order, unknown, unsent, requeue, skipped)
- webhook signature, freshness, ping, unconfigured key and malformed input
- the portal payment route with device-session wiring
- the storefront loader and the settings view

**Readiness (MCP).** 12/12 capability checks pass on self-reported evidence. That is not certification: `ready` is `null` because all evidence is caller-reported. All six reliability scenarios are reported as `mock_tested` and remain "unverified" until Sandbox. The device collection gate and the independent implementation-security gate are unverified. Deployment prerequisites are open: Kount portal registration and verification key pending; payment provider registration unresolved (none needed for Demo). The reporting trigger is verified as registered.

## Limitations and unverified behaviour

- **Nothing has been observed against Kount.** Real token issuance, Evaluate Order acceptance of the mapped payload, the decision response shape, PATCH acceptance and its response, and Get Order for reconciliation are all unverified. Payloads pass the MCP's schema validation, which is not acceptance.
- **Device collection end to end is unverified.** The SDK loads and attempted `tst.kaptcha.com` in the browser test, but that request was blocked, so collection never completed (`not_collected`). Whether Kount attaches the device to the order is unknown.
- **Webhook event shape is assumed.** Reviewer decisions are recognised as `Order.StatusChange` or `Order.Update` events with `fieldName` `status` or `decision` and `newValue` APPROVE or DECLINE, keyed by `kountOrderId` and deduplicated by `id`. This follows a published reference sample, not an observed Sandbox delivery. Kount's delivery retry schedule is unknown. Events with a stale timestamp are rejected and need reconciliation.
- **Unknown outcomes without a Kount order ID need a person.** The Commerce API has no lookup by merchant order ID, so the order stays on hold and is escalated.
- **Only the Demo provider was exercised.** Capture, void and refund semantics of real providers, and their asynchronous notifications, are untested. Odoo's own provider webhooks remain the source of payment outcomes.
- **Out of scope:** invoice-only portal payments, transactions spanning several orders, and chargebacks (Odoo has no chargeback record). POS and back-office manual payments are not screened.
- **Fallback APPROVE** (the default) lets orders through while Kount rejects requests, for example on a configuration fault. It is visible as *(fallback)* and in error logs, but there is no external alerting.
- The shipping method is inferred from the carrier name (for example Priority → EXPRESS).
- Held and declined customers see a generic message. A held order cannot be paid again until an operator resolves it.
- An independent review of the diff and the pinned external acceptance suite (Odoo-Kount-evaluator-v3) have not been run on this change.
