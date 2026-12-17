# Alder Office Supply

A local US retail store built with Odoo 20 Community. Odoo serves the catalog, checkout, customer portal and Sales application. PostgreSQL 16 stores business records. Two project volumes retain the database and Odoo data, including attachments. Only Odoo publishes a host port, on IPv4 loopback. The default Compose project is `odoo20-reference`.

## Start here

On the Mac, install Docker Desktop with Compose, Git, Make, Python 3.9+ and Node with npm (tested versions in [HANDOFF.md](HANDOFF.md)). Start Docker Desktop. Allow several GB for images, the source copy and browser. The first installation needs internet access. Run from this directory with port 8069 free.

```sh
make setup
make start
make test
```

Setup creates a private local `.env` if absent, extracts the pinned runtime source, installs locked Playwright dependencies and Chromium, initializes database `reference` without general demo data, installs modules and runs a transactional ORM seed. It stops the web server before setup writes. Run `make start` afterward. Repeating setup preserves orders and existing inventory, reapplies seed settings and restores seeded passwords from the file. Use the POC commands below for independent stores in this checkout.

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
| Cancelled | Transaction cancelled, quotation stays unconfirmed. Returns to the payment step with "Payment was not successful". |
| Error | Processing error, quotation stays unconfirmed. Returns to the payment step with the error message. |

Demo has no separate decline choice. Use Error for the unsuccessful processing path. A cancelled checkout and a void after authorization are different operations.

As administrator open [developer mode](http://localhost:8069/odoo?debug=1), then Website → Configuration → Payment Transactions. Match the reference to the sales order. On an authorized transaction use Capture or Void. Enter the capture amount in the wizard. For a captured payment use Refund and specify the amount. Pending Demo transactions expose Authorize, Cancel and Set to Error. Inspect related transactions for partial amounts. A void or refund does not by itself undo the confirmed order or its warehouse work. Manage the order in Sales and deliveries in Inventory. In Odoo 20 capture, void and refund queue the provider response and a processing cron applies it, so states change a moment after the button. Demo is in test mode (Live off) with express checkout and saved methods off. Standard payment provider settings remain available.

## Authorize.Net (branch poc/kount-run-authorize-net)

This branch also installs Odoo's `payment_authorize` module. The seed configures Authorize.Net in test mode (Live off, requests go to `apitest.authorize.net` and Accept.js loads from `jstest.authorize.net`). It uses USD only, manual capture, sequence 1 so it is listed before Demo, and card payments only. ACH Direct Debit is disabled because it cannot be captured manually, and Authorize.Net captures only full amounts. Demo stays published for the regression suite.

The provider stays unpublished until you add an Authorize.Net **sandbox** account to this branch's private environment file (`.git/odoo-runs/run-authorize-net.env`, the target of `.env`):

```sh
AUTHORIZE_LOGIN_ID=...
AUTHORIZE_TRANSACTION_KEY=...
AUTHORIZE_SIGNATURE_KEY=...
```

Then run `make seed && make start`. The seed fetches the public client key from the sandbox and publishes the provider. `make test` then also pays with the sandbox test card 4111 1111 1111 1111 and captures or voids the authorization through Odoo. Without the keys those two browser cases are skipped and only the configuration check runs. Webhooks need a public URL, so they are not set up for this loopback store.

Accept.js refuses card data on any page that is not served over https (`E_WC_02: A HTTPS connection is required`), including localhost. Never pay on the plain `http://localhost:<PORT>` address. This branch serves the store two ways:

- **Tailnet (preferred):** when Tailscale is connected, `make start` (and so `./poc new` and `./poc switch`) runs `scripts/tailscale.sh up`. Tailscale Serve publishes the store at `https://<machine>.<tailnet>.ts.net:8443/shop` with a trusted certificate, reachable only from your own tailnet devices. It prints the address.
- **Local:** a Caddy service serves [https://localhost:8443/shop](https://localhost:8443/shop) (`HTTPS_PORT` changes the port) with a certificate from Caddy's own local CA. Browsers warn; accept it for this local store only. Odoo runs with `proxy_mode` so both proxies get https links.

Webhooks: the same `up` step opens Tailscale Funnel on public port 443 to the Caddy relay (`WEBHOOK_RELAY_PORT`, default 9443), which forwards only `POST /payment/authorize/webhook` and answers 404 for everything else. It then registers that URL as an Authorize.Net webhook for the six payment events (or reuses an existing one with the same URL) and saves the webhook ID in Odoo, which Odoo requires along with the HMAC signature. `make tunnel` reruns the setup, `make tunnel-status` checks each address, and `make stop` removes this store's Serve and Funnel entries. One store runs at a time, so `up` repoints both entries at the current checkout.

The webhook URL is `https://<machine>.<tailnet>.ts.net/payment/authorize/webhook`. Authorize.Net only delivers to port 443: a test on 17 December 2026 left notifications for port 10000 `RetryPending`, while the same events on 443 were delivered and processed. The Kount branches' `make kount-funnel` also uses public port 443. Before starting it, run `make stop` on an Authorize.Net run, or `tailscale funnel --https=443 off`, because switching with `./poc switch` or `git switch` stops containers without releasing the Funnel entry. Payments do not depend on webhooks: Odoo reads the result from the API response, and webhooks keep it in sync with later changes made in Authorize.Net.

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

References include [Odoo 20 requirements](https://www.odoo.com/documentation/20.0/administration/on_premise/source.html), [official container configuration](https://github.com/docker-library/docs/blob/master/odoo/README.md) and [Demo payments](https://www.odoo.com/documentation/20.0/applications/finance/payment_providers/demo.html).

## POC branches in one checkout

Stay in the original Odoo directory. Run one store at a time because Docker bind-mounts the current checkout's configuration, scripts and add-ons.

```sh
./poc new                # Switch to a fresh run from main and start it
./poc new --from authorize  # Same, starting from poc/kount-run-authorize-net
./poc list               # Show IDs, ports and Docker status
./poc main               # Stop the run and start the baseline
./poc switch 121101      # Resume this example run with its original volumes
./poc stop 121101        # Stop without changing branches or deleting data
./poc start 121101       # Alias for switch
```

Each new branch starts at the current local main commit, or with `--from authorize` at the local tip of `poc/kount-run-authorize-net`. `--from base` is the default. The run's JSON record notes which base it used. Non-empty `AUTHORIZE_*` settings in the base branch's private env file are copied into the new run's env file, so a run from `--from authorize` keeps the sandbox account. The script creates a private environment, a Compose project and freshly seeded database and filestore volumes. It picks the next MMDD sequence and an available port starting at 8070. For explicit settings use `./poc new trial-2 --port 8171`. The branch is then `poc/kount-run-trial-2`. Nothing is fetched or pushed. Commit or stash changes before using the script to change branches.

### Environment selection

`make env` (also run by setup) installs a local Git post-checkout hook and stores the baseline environment in `.git/odoo-runs/main.env`. Each POC has `run-<ID>.env` and `<ID>.json` in that directory. The ignored `.env` symlink points at the current branch's credentials. Keep these files private and back them up with their volumes. Avoid exporting Compose, port or credential overrides in the shell.

Ordinary Git commands work too. The hook stops the previous project **after** Git changes files and selects the matching environment. Start the selected store yourself with `make start`. Use the POC commands above to stop the previous store before switching and automatically start the new one.

```sh
git switch poc/kount-run-121101
make start
git checkout main
make start
```

Unregistered or detached branches have no selected environment. Git hooks and private files are local to this clone. Fetching a remote branch alone does not restore its environment or Docker data. If Git reports a hook failure, check `git branch --show-current`, restore Docker access and run `make env` before starting. If an existing hook or custom hooks path prevents installation, preserve it and reconcile the local hook configuration before retrying. The installer never replaces unrelated hooks.

All branches share the ignored source copy, host dependencies and test artifacts. Run `make tools` after switching if dependencies changed. To finish interrupted initialization on the new branch, use `make tools && make init && make seed && make start`.

### Remove old Docker data

```sh
./poc clean 121101                # Preview a stopped run
./poc clean 121101 --confirm      # Remove its Docker resources
./poc prune --days 14             # Preview stopped runs at least 14 days old
./poc prune --days 14 --confirm   # Remove those runs' Docker resources
```

Age is measured in full days since creation. Zero includes every stopped run. Both commands skip active runs. Confirmed removal permanently deletes the listed stopped containers, network and both volumes, including orders and attachments. Branches, environment files, test artifacts and shared images remain. Cleaned runs show as `no Docker data`. Use a new ID for another fresh run.

Cleanup only manages registered POCs from this clone and checks Docker labels and resource names. It never runs Docker-wide prune.
