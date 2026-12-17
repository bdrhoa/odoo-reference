# Store handoff · 11 December 2026

The default project `odoo19-reference` serves [Alder Office Supply](http://localhost:8069/) on this Mac. Use [README.md](README.md) for credentials, commands and checkout instructions. No Git remote is configured.

## Odoo 20 upgrade · 17 December 2026

The store now runs `odoo:20.0` (Server 20.0-20261215) in Compose project `odoo20-reference` on port 8069. Odoo Community has no 19→20 database migration, so the store was rebuilt from the seed in new volumes. The Odoo 19 volumes `odoo19-reference_database` and `odoo19-reference_filestore` are untouched, and the Odoo 19 source copy moved to `../odoo19-upstream-archive/upstream`. Existing POC branches keep their Odoo 19 images and `odoo19-poc-` projects; new runs get `odoo20-poc-` projects.

Script changes for Odoo 20: `ir.config_parameter` uses typed `set_str`/`set_bool`; `payment.provider.state` became `is_live` (plus `active`); binary fields take `BinaryBytes` instead of base64. Test changes: the product button is `button[name=add_to_cart]`; the status page calls `/payment/process` and listens on the bus instead of polling; cancelled and errored payments return to `/shop/payment` with a `payment_msg` toast; country changes re-render address fields; capture, void and refund queue `payment.data` that `tests/check.py` now drains before asserting. `make test` passed 8/8 twice, including after a repeat seed.

The version table below records the original Odoo 19 build.

## Version record

| Component | Observed version |
| --- | --- |
| Odoo Community | Server 19.0-20261203, Debian package 19.0.20261203, Python 3.12.3 |
| PostgreSQL | 16.15 (Debian 16.15-1.pgdg13+2) |
| Docker Desktop / Engine / Compose | 4.93.0 (240920) / 29.8.1 / 5.5.1, Linux arm64 |
| Host | Apple Silicon, Darwin 27.2.0, Git 2.54.0, GNU Make 3.81 |
| Node / npm | 26.3.0 / 12.2.2 |
| Playwright / Chromium headless shell | 1.66.0 / 160.0.8195.19 (build 1259) |

[Compose](docker-compose.yml) is authoritative for the full image digests. [The npm lock](package-lock.json) pins browser tooling. The [Odoo 19 source installation guide](https://www.odoo.com/documentation/19.0/administration/on_premise/source.html) specifies PostgreSQL 13 or later. The [official image documentation](https://github.com/docker-library/docs/blob/master/odoo/README.md) describes the volume and database environment conventions. The [Demo guide](https://www.odoo.com/documentation/19.0/applications/finance/payment_providers/demo.html) documents Test Mode and simulated outcomes.

## Implementation decisions

- Standard Community modules implement all storefront behavior. Verified installed modules include website, website_sale, website_sale_stock, sale_management, sale_stock, stock, payment, payment_demo, portal, auth_signup, delivery and l10n_us.
- One local database, a PostgreSQL volume and a separate Odoo data volume. PostgreSQL has no host port. The official entrypoint uses PORT for the database, so the storefront port is passed into the application as STORE_PORT.
- [Seed script](scripts/seed.py) runs in Odoo shell, uses external IDs for stable record identity and creates initial stock through inventory adjustments. It preserves quantities on repeat setup. It sets optional accounts, US/USD, retail tax, shipping, Demo manual capture and the shop homepage. No custom runtime module was needed.
- The inspection tree is copied directly out of the pinned image. See `upstream/image`. Keep it read-only in practice. The image is the source of truth for the running application. SHA-256 comparison against the running container matched all 52,250 package files checked (compiled .pyc caches excluded).
- [Browser tests](tests/e2e/store.spec.js) use actual user sessions for cart, addresses, shipping, payment, signup, portal and admin. [Backend assertions](tests/check.py) use the exact cart line and verify recipient, amount, tax, carrier, transaction, quotation, delivery creation and child transactions. The capture wizard, refund and void actions run through native ORM methods. Their admin buttons were not automated.

## Commands and verification

Initial inspection used Git status/config, Docker version, Compose version, container/image/volume listings and lsof. The empty directory was initialized with `git init -b main`. Pulled `odoo:19.0`, inspected PostgreSQL 16 and recorded both digests. Ran the source extraction, npm installation, Chromium installation, module initialization and seed helpers, then `make start`, `make health` and `make test`. Checked records with `docker compose exec -T db psql -U odoo reference`. Repeated initialization and seeding retained ten published products, eleven stocked variants, 27 seed IDs and previous orders. An unconfirmed `make reset` exited before Compose ran.

The disposable verification used the following commands in a subshell with a separate project and port. Only use this project name if available for disposal.

```sh
(
  export COMPOSE_PROJECT_NAME=odoo19-clean0974 PORT=18069
  make init && make seed && make start && make test
  make setup && make start
  make rebuild CONFIRM=DELETE && make test
  make reset CONFIRM=DELETE
)
```

The rebuild removed and recreated both disposable volumes. It reused the image cache, the already extracted source and local environment file.

### Final results

Both final Chromium runs passed all eight tests with zero failures and zero skips. The default store took 1.0 minute (S00032 through S00037). The rebuilt store took 1.2 minutes (S00001 through S00006). A separate PostgreSQL query confirmed six orders and twelve transactions in the rebuilt store, including the capture, refund and cancellation children. The disposable project and its volumes were removed. Both default services remained healthy and the localhost catalog responded with HTTP 200.

### Observed behavior

| Case | Evidence |
| --- | --- |
| Guest capture | Two $10 pads plus $1.20 tax and $15 Priority. Authorized order created a picking. Capture $36.20, refund $5 and $31.20 as separate negative transactions. |
| Registered checkout | Alex signed in, chose $5 Ground, authorized $26.20 and saw the order in history. Full void produced a cancelled payment. |
| Error / Cancelled | Payment error or cancellation, no confirmed sale or picking. |
| Pending | Waiting for approval. Quotation may start as draft and become sent during post-processing. |
| Partial capture | $10 captured, $26.20 voided. Parent finishes done with both amounts recorded separately. |
| Signup / administration | A new customer reached the portal and administrator login opened Sales quotations. |

The Demo implementation in `payment_demo/models/payment_provider.py` declares partial capture and refund support. Its transaction model authorizes Successful payments when manual capture is enabled. The payment status selector has no distinct issuer decline. A confirmed order remained in Sales after void or refund, with an assigned delivery. No physical delivery or external settlement was attempted.

During development the billing selector matched Add and Edit, an early status read preceded order confirmation, and a pending assertion expected different wording. The error status screen and final order page also use different error messages. The final tests recognize both messages, select Add explicitly, wait for the native status poll and confirmation as applicable, and check the displayed outcome. An experimental forced post-processing run conflicted with Odoo's own refund job. That invocation was removed. Tests reread committed records without forcing the scheduler.

## Next session

Run `make health`, or `make start` if stopped. Run setup first on another checkout. Inspect the seeded catalog and use Sam for manual work. Test orders and accounts remain in the default database, including records from debugging. Use a separate project and port for a pristine run. Do not assume consecutive order numbers. Inspect failed test artifacts locally, and review scheduled processing separately if investigating accounting or mail. No manual setup is pending. The local tax model, disabled outbound mail and test-only payment scope are deliberate limitations.
