# Alder Office Supply

A local US retail store built with Odoo 19 Community. Odoo serves the catalog, checkout, customer portal and Sales application. PostgreSQL 16 stores business records. Two project volumes retain the database and Odoo data, including attachments. Only Odoo publishes a host port, on IPv4 loopback. The default Compose project is `odoo19-reference`.

## Start here

On the Mac, install Docker Desktop with Compose, Git, Make, OpenSSL and Node with npm (tested versions in [HANDOFF.md](HANDOFF.md)). Start Docker Desktop. Allow several GB for images, the source copy and browser. The first installation needs internet access. Run from this directory with port 8069 free.

```sh
make setup
make start
make test
```

Setup creates a private local `.env` if absent, extracts the pinned runtime source, installs locked Playwright dependencies and Chromium, initializes database `reference` without general demo data, installs modules and runs a transactional ORM seed. It stops the web server before setup writes. Run `make start` afterward. Repeating setup preserves orders and existing inventory, reapplies seed settings and restores seeded passwords from the file. Use a dedicated checkout and project per independent store.

Open [the shop](http://localhost:8069/shop), [customer orders](http://localhost:8069/my/orders), [sign-in](http://localhost:8069/web/login) or [Sales](http://localhost:8069/odoo/sales). Use separate browser profiles for admin and shoppers.

| Login | Password key in local .env | Access |
| --- | --- | --- |
| admin@example.test | ADMIN_PASSWORD | Administrator |
| alex@example.test | SHOPPER_PASSWORD | Customer used by tests |
| sam@example.test | SHOPPER_PASSWORD | Customer for manual shopping |

Open `.env` privately in an editor. These credentials are for local development only. Keep the file with the volumes. The example lists variables, and automatic generation requires that the file be absent. To use another port, add `PORT=18069` before setup. Avoid conflicting exported variables. Database credentials are applied when PostgreSQL first initializes. Editing DB_PASSWORD alone will break access to existing data.

## Shopping and payments

The homepage opens the catalog. Try the $8 Storage Box, $10 Desk Pad, $24 Desk Organizer (Compact or Wide) or $1,450 Executive Desk. Ten products span Accessories, Furniture and Storage, with 500 units per variant initially. Product photography comes from the installed Odoo product module.

1. Add a product and open the cart. Check out signed out for a guest purchase, sign in, or use [Sign up](http://localhost:8069/web/signup).
2. Use a fictional US address such as 11 Sample Rd, Boise, ID 83702, with 208-555-0143 and a mailbox under example.test. Clear **Same as delivery address** to add a separate billing address.
3. Choose standard free delivery, Ground ($5) or Priority ($15). The test tax is a flat 6% on merchandise. Ground and Priority are untaxed. Two Desk Pads plus Priority total $36.20. This simplified rule does not calculate jurisdiction-specific tax.
4. Choose Demo, type fictitious details such as Sample123, select a status and click **Pay now**. No bank account or external payment credentials are needed.

| Demo choice | Observed result |
| --- | --- |
| Successful | Payment authorized, sales order confirmed and outgoing delivery created. Capture is manual. |
| Pending | Payment waits for approval. Quotation stays unconfirmed. |
| Cancelled | Transaction cancelled, quotation stays unconfirmed. |
| Error | Processing error, quotation stays unconfirmed. |

Demo has no separate decline choice. Use Error for the unsuccessful processing path. A cancelled checkout and a void after authorization are different operations.

As administrator open [developer mode](http://localhost:8069/odoo?debug=1), then Website → Configuration → Payment Transactions. Match the reference to the sales order. On an authorized transaction use Capture or Void. Enter the capture amount in the wizard. For a captured payment use Refund and specify the amount. Pending Demo transactions expose Authorize, Cancel and Set to Error. Inspect related transactions for partial amounts. A void or refund does not by itself undo the confirmed order or its warehouse work. Manage the order in Sales and deliveries in Inventory. Demo is in Test Mode with express checkout and saved methods off. Standard payment provider settings remain available.

## Operations

| Command | Effect |
| --- | --- |
| `make start`, `make stop`, `make restart` | Manage services and preserve data |
| `make health`, `make logs` | Inspect services, database and catalog or follow logs |
| `make init` or `make install` | Stop web, initialize the database and install required modules |
| `make seed` | Stop web and refresh seeded records. Follow with start |
| `make source`, `make tools` | Extract code or reinstall browser tooling |
| `make test` | Run serial browser and Odoo ORM checks against the running store |
| `make reset CONFIRM=DELETE` | Remove this Compose project's containers, network and both data volumes |
| `make rebuild CONFIRM=DELETE` | Reset, set up and start again |

Check the active Compose project before destructive commands. Reset keeps local credentials, dependencies and the source copy. After reset alone, run setup and start.

The tests create real local orders, reservations, portal accounts and payment records. Each case uses a new browser context. Guest emails are unique and the browser cart line identifies the exact order checked by the ORM. Leave Alex's cart empty. Avoid concurrent use of the same test account. Test failures write screenshots, page text and recent logs under ignored `test-results/`. Treat them as private. The browser exercises checkout, then the server-side checks invoke Odoo's own capture wizard and payment actions.

## Source and extensions

[Compose](docker-compose.yml) pins both official images by digest. [The extraction script](scripts/source.sh) copies the entire installed Python package from the identical Odoo image into `upstream/odoo/` and records its image in `upstream/image`. This provides the exact shipped Community code, without Git history or repository-only build files. The ignored copy is for inspection and is never mounted into the running application.

Under `upstream/odoo/addons/` see `website_sale/controllers/`, `website_sale/views/`, `website_sale/static/src/`, bundle declarations in module manifests, `payment/models/payment_transaction.py`, `payment_demo/`, `sale/models/`, `sale_stock/` and `stock/`. Keep upstream untouched. Put new standard modules with `__manifest__.py` and `__init__.py` under `addons/<module>/`. Restart, update the Apps list in developer mode and install the module. The empty directory warning disappears once it contains a valid add-on.

## Troubleshooting and scope

- If Docker is unavailable, start Docker Desktop and check `docker info`. Check port conflicts with `lsof -nP -iTCP:8069`.
- For incomplete initialization inspect `make logs`, rerun setup and start. For stale or incomplete source move the ignored upstream directory aside and rerun `make source`.
- First visits compile assets. If Chromium is missing run `make tools`. If repeat purchases run out of available stock replenish it in Inventory.
- SMTP points to closed loopback port 1 in the web container. Mail delivery errors are expected. Use the portal and Sales for confirmation. Keep the mail queue isolated because it can contain messages from earlier tests. No production mail, real payment processing or live shipping rates are configured. This local development stack uses a privileged database role and is unsuitable for public exposure.

References include [Odoo 19 requirements](https://www.odoo.com/documentation/19.0/administration/on_premise/source.html), [official container configuration](https://github.com/docker-library/docs/blob/master/odoo/README.md) and [Demo payments](https://www.odoo.com/documentation/19.0/applications/finance/payment_providers/demo.html).
