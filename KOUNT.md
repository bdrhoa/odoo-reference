# Kount 360 for Alder Office Supply

This Odoo 19 Community store processes simulated payments through Demo. The module uses Commerce v2. All settings are database-wide for one merchant. Keep screening off until the organization, channel, public HTTPS endpoint, public key and operational owners are in place. Demo is a simulator even when the Kount environment is set to Production. The reference stack is loopback-only and unsuitable for public exposure.

## Install and update

From the **Odoo repository root on the Mac**, use the existing branch-specific Compose environment. For a new local store use the normal `make setup` and `make start` workflow. For an existing store, back up its database, filestore and private environment first. Schedule downtime. These installation commands do not reseed the store.

```sh
make env
make tools
docker compose stop web
docker compose up -d --wait db
docker compose run --rm -T web odoo -d reference --stop-after-init --without-demo -i payment_kount
make start
```

Use `-u payment_kount` in place of `-i payment_kount` for subsequent migrations. The pinned image includes the Python dependencies. The lockfile pins the browser SDK. The tools step copies its ES module and license into the ignored static/sdk folder under the add-on. Include these files in every release artifact by running `npm ci && sh scripts/kount-sdk.sh` in the build. Rebuild frontend assets on upgrade and check that the SDK path returns JavaScript. Leave the extracted upstream source untouched.

**Rollback** — pause new checkouts, inventory outstanding reviews, refunds and reports, and reconcile them before reverting. Disabling screening also stops the worker and business webhook processing. It does not release existing holds. For a code rollback restore a compatible add-on, configuration and database/filestore together in a maintenance window. Reconcile external activity since the backup before reopening. Never remove the module files from a database with the module installed.

## Configure

Use **Website → Configuration → Payment Providers → Demo → Kount 360** as a system administrator. Nonempty process variables override corresponding UI values. An attempted edit of an overridden value fails. Changes made through the UI affect the next operation. Recreate the web service after environment changes with `docker compose up -d --force-recreate --wait web`. Keep the private .env symlink selected by the branch workflow. Never paste keys into chat, logs, images, tracked files or command arguments.

| Variable | Default | Purpose |
| --- | --- | --- |
| KOUNT_ENABLED | false | Explicit opt-in. Requires the client ID and bare API key. |
| KOUNT_ENVIRONMENT | SANDBOX | SANDBOX selects login-uat.equifax.com, api-sandbox.kount.com and TEST. PRODUCTION selects login.equifax.com, api.kount.com and PROD. |
| KOUNT_CLIENT_ID | empty | Portal organization identifier, also used by the web SDK. |
| KOUNT_API_KEY | empty | Server only. Use the bare portal value without Basic, whitespace or quotes. |
| KOUNT_WEBHOOK_PUBLIC_KEY | empty | RSA public key, at least 2048 bits, PEM with real or escaped newlines or Base64 DER. Business requests fail closed without it. |
| KOUNT_CHANNEL | empty | Optional merchant channel. Match the portal subscription exactly. |
| KOUNT_MAX_RETRIES | 2 | Zero through three additional attempts, shared across token acquisition, refresh and Commerce. |
| KOUNT_FALLBACK_DECISION | APPROVE | APPROVE or DECLINE when evaluation ends without a usable decision. **APPROVE can let payments proceed during an outage or credential error.** |

Prefer injecting the API key from a server secret manager. The UI replacement field is write-only and blank preserves the key. UI overrides use Odoo system parameters, including the key in plaintext accessible to privileged administrators and backups. Protect those backups and restrict database, Docker, shell and system-parameter access. To remove a stored key after disabling screening, delete only the matching `payment_kount.api_key` parameter in developer mode. Avoid debug request logging. Drain old work before changing client, environment or channel. Separate databases and credentials are recommended for Sandbox and Production.

## External prerequisites

| Owner | Required action before activation |
| --- | --- |
| Organization Owner | Provision Sandbox Payments Fraud access and API credentials. Confirm channel, REVIEW policy and shipping mapping. Review the fallback choice with risk operations. |
| Platform operator | Provide a hardened deployment, public DNS and TLS. Route POST `https://<public-store-host>/payment/kount/webhook` to Odoo without rewriting the body. Trust forwarding headers only from a reverse proxy that strips incoming copies. Enable Odoo proxy mode only behind that proxy. Set and freeze `web.base.url` to the canonical HTTPS origin after seeding. This store's seed resets it to localhost. Verify the read-only URL in the Demo form. Keep clocks synchronized. |
| Kount administrator | In the matching organization and environment register **Order Update** for the exact displayed URL and channel. Enable decision changes. Install the corresponding verification public key in Odoo. Test a signed business delivery for a known review. A reachability ping is insufficient. |
| Storefront and privacy owners | Review collection and consent requirements. Permit the self-hosted SDK and required HTTPS connections and frames to tst.kaptcha.com in Sandbox or ssl.kaptcha.com in Production. Verify the effective CSP and blocked-script behavior in a browser. |
| Odoo operator | Keep cron workers enabled. Check **Settings → Technical → Scheduled Actions** for Kount 360 payment reporting and Payment post-processing. Monitor failed jobs, holds and fallback use. |
| Payments engineering | Before processing real money, integrate the actual processor's authoritative authorization, capture, refund, reversal and callback semantics. Demo has no external payment-provider webhook or registration. Reassess timing and test every new provider before enabling it. |

No public hostname is configured by the repository. Do not register the placeholder, loopback host or test server. Obtain explicit authorization before credentialed calls or deployment.

## Payment behavior

- **Entry points** — the website sale controller creates transactions for guest and account checkout. Sales portal quotations, invoices and direct payment links use the shared payment portal. The payment form and optional Demo express interaction wait up to 3.5 seconds for collection. The pinned SDK starts on frontend entry. A random sessionStorage ID survives page navigation in the tab. Only a matching callback supplies a device ID via a scoped session cookie. Missing, failed and timed-out collection continue without an ID. Browser data is untrusted. Verify actual device attachment in Kount.
- **Authorization** — `payment_demo/models/payment_transaction.py` simulates authorization in `_apply_updates`. The add-on screens the positive root before calling it, including token flows when enabled. It uses the Odoo transaction, buyer, addresses, available order lines, tax, delivery and currency. It sends minor-unit strings and integer quantities. Ground maps to STANDARD and Priority to EXPRESS. A partial invoice payment omits totals it cannot allocate. The simulated free text and fake token are unsuitable card identifiers. Payment type is NONE. Demo exposes no PAN, stable card token, BIN, last four, AVS or CVV. Validation-only records, zero-value carts and child operations do not start inquiries.
- **Decision** — one evaluation POST with riskInquiry=true per payment attempt, subject to bounded transport retries. DECLINE stops before authorization. APPROVE preserves manual capture and normal quotation confirmation and reservation. Customer delivery requires confirmed capture. A partial capture followed by void of the balance stays blocked. A full refund blocks future delivery. Reconcile partially refunded orders in Sales before dispatch.
- **REVIEW** — capture once through Odoo after authorization. Hold Sales post-processing and block confirmation and outbound stock completion. Verified approval releases only after confirmed capture. Verified decline voids any outstanding authorization and refunds the remaining captured balance. A failed or pending refund stays unresolved. Manual capture, void, refund and pending actions use Odoo's own child records. A void or refund does not reverse an already completed shipment.
- **Reporting** — root authorization, pending, error and cancellation, child captures, voids, refund outcomes and cumulative reversals use ordered PATCH jobs. Odoo's aggregate parent transition does not generate a duplicate report. Cancellation before authorization differs from void after authorization. Demo has no issuer-decline indication or post-authorization-only entry requiring a separate data-only POST. The PATCH contract lacks a partial capture amount field. Verify status and cumulative reversal interpretation with Kount.
- **Reliability** — row locks serialize updates. A separate minimal database journal persists an evaluation intent and outcome before local Demo effects. An interrupted intent resumes with an explicitly attributed fallback and duplicate-risk flag. This does not establish exactly-once remote delivery. OAuth tokens are cached and refreshed early per worker and credential identity. Requests use urllib3 retry accounting, exponential backoff and jitter, Retry-After handling, bounded socket timeouts and a 12-second operation budget. DNS and operating system scheduling can exceed socket deadlines. A Commerce 401 invalidates the cached token. A malformed result or permanent error ends the evaluation. Only evaluation can use fallback.

## Operate and recover

**Risk operations** should use Website → Configuration → Kount screening. Filter by hold, reviewer, fallback, missing identifiers or recovery reason. Check Sales and Inventory before changing any held order. Monitor sustained fallback and missing-device rates in application monitoring. Route credential errors and repeated fallback warnings to the integration owner immediately.

**Payments operations** should match the original transaction and children in Odoo. Pending Demo payments still require an administrator to authorize, cancel or set an error. For capture or refund failure, verify the actual processor balance and any in-flight children first. Use **Retry review settlement** on the parent after correcting the cause. The action checks outstanding amounts and refuses to repeat an in-flight effect. Approval does not recapture a successful payment. An approved but previously refunded payment requires investigation. A conflicting reviewer outcome preserves the first result and records the conflict. Escalate to the fraud team and reconcile the portal state before taking further action.

**Webhook operations** should inspect sanitized reason codes. The route requires HTTPS and JSON, limits bodies to 64 KiB and verifies RSA-PSS/SHA-256 with 32-byte salt over the original timestamp and raw body. The acceptance window is 45 minutes past and 60 seconds future. A bare Webhook.TestPing object is a no-op. OrderUpdate fields for order.decision or status and the legacy Order.StatusChange status shape are recognized. Use the current Order Update subscription. Missing key or uncommitted order returns 503, invalid signature or timestamp returns 401, conflicting final decisions return 409. Duplicate identical decisions are acknowledged without new payment effects. A 200 alone cannot establish settlement. For expired or exhausted deliveries, check clock, environment, channel, order IDs and current portal state. Obtain a supported fresh signed delivery from Kount. Never bypass freshness checks, replay captured bytes or release from an unsigned message.

**Reporting operations** should check Website → Configuration → Kount outstanding reports. The minute cron selects the oldest outstanding transition per payment, up to 20 payments per pass. It commits an uncertain state before sending. A restart after that point reconciles via GET when possible. A matched PATCH acknowledgment confirms delivery. Correct rejected requests before using **Requeue**. Unknown writes may have succeeded. Check Kount before rescheduling. The worker delays retryable failures, observes Retry-After, and stops scheduling after five delivery attempts, a permanent error or an excessive delay. Later transitions wait behind earlier ones. Configure external monitoring for a last cron run older than five minutes, an oldest pending age over fifteen minutes or any unscheduled outstanding job. These are suggested operating thresholds. No external alerting service is provisioned here.

When no Kount order ID was returned, do not guess an ID or automatically recreate the order. If support supplies an authoritative candidate, an authorized operator can use the Odoo shell below **only after permission for a provider GET**. It checks the organization configuration, merchant order and single returned transaction. If GET cannot supply a matching transaction ID, stop and escalate to Kount. No merchant-ID lookup or exactly-once behavior is assumed.

```sh
docker compose exec web /entrypoint.sh odoo shell -d reference --no-http
```

```python
tx = env['payment.transaction'].browse(int(input('Odoo payment record ID '))).exists()
tx.ensure_one()
tx._kount_reconcile(input('Kount order ID '))
env.cr.commit()
```

This preserves the original decision provenance. Conflicting remote decisions place the payment on hold for investigation. Keep the audit journal with the payment records. Apply the merchant's retention policy to backups and restricted diagnostics.

## Evidence and remaining checks

Run `make tools`, then `make test-kount` from the checkout. The latter uses an isolated, randomly named local Compose project, temporary credentials and a new port. It removes only its own disposable volumes on exit. The suite uses the production add-on, Demo actions, an intercepted SDK backend and a separate synthetic transport. The test-only Compose override and Python launcher must never be included in a deployment. The launcher saves synthetic requests only in the disposable container. Expected fault tests can emit conflict, serialization and rejection logs. Check the test result and final recovery assertions.

The Kount Developer MCP supplied all seven integration topics, Commerce v2 request and response contracts, examples and diagnostics. Its locally verified OpenAPI snapshot dates to 2026-11-03. The client follows the MCP's Equifax token hosts, omits preauthorization authResult, uses integer quantities and accepts an inquiry object or singleton array. An evaluation decision of DECLINED is unrecognized. Reviewer status aliases are parsed separately. The [web SDK instructions](https://developer.kount.com/hc/en-us/articles/6731598562836-Integrating-the-Web-Client-SDK-for-Device-Data-Collection-into-Your-Website) and [webhook format](https://developer.kount.com/hc/en-us/articles/27950150117524-Implement-a-Webhook-Notification) supplement the MCP guidance.

| Local evidence | Result |
| --- | --- |
| Existing storefront suite with screening disabled | All 8 cases passed in the isolated store |
| Odoo module and HTTP tests | 28 passed, including the quotation and invoice routes, decline, captured review, approval, refund, signed HTTP replay, retries, settings and fulfillment gates |
| Browser suite with synthetic transport | 10 passed, including guest, registered, direct payment link, blocked SDK, partial capture, void, refunds and admin configuration |
| Commerce payload validation | MCP returned valid for 7 generated evaluation requests and 13 generated status and reversal PATCH bodies |
| Database concurrency and interruption | Two checkout handlers yielded one evaluation. An interrupted intent resumed without reposting. A callback before commit succeeded on retry. Concurrent opposing decisions produced one terminal result and a conflict marker. |
| Worker restart | 11 confirmed reports and 1 pending became 12 confirmed in the local simulation |
| Readiness | 12 declared capabilities passed, 0 failed and all 12 require manual verification. The MCP returns ready=null. |

The MCP recorded the four exercised reliability scenarios as mock-tested. The interruption test injects an exception across real database cursor boundaries. The two refund callback race scenarios remain unverified because Demo processes refunds synchronously. The readiness check for a captured approval reported successful payment and fulfillment correlation. The simulated response contained no attached device, so the device check failed. There is no deployed HTTPS URL, portal registration, configured verification key or provider delivery evidence. The trigger is present locally. The MCP did not inspect Odoo or authenticate.

Before release, verify genuine Sandbox authentication, token renewal, two fresh customer sessions including direct entry, CSP, callbacks, cross-tab and browser restoration behavior, returned device attachment and the corresponding order, transaction and merchant identifiers. Test approval, decline and review, signed delivery and re-delivery, partial reversals, expiration recovery, remote reporting acknowledgments and deployed worker health. Confirm the channel, shipping assumptions, missing-device policy and fallback choice with the merchant. The local quote and invoice tests cover their HTTP payment routes. Exercise their complete browser journeys and grouped overdue invoices before enabling those paths. Express and saved methods are disabled in the seed. Production behavior, public routing, live acceptance, concurrent multi-worker load and a real payment provider remain unverified.
