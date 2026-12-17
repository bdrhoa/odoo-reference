.DEFAULT_GOAL := setup
.PHONY: env setup init install seed start stop restart logs health reset rebuild test source tools tunnel tunnel-status
env:
	python3 scripts/branch_env.py
source: env
	sh scripts/source.sh
tools:
	npm ci
	npx playwright install chromium --only-shell
setup: source tools
	$(MAKE) init
	$(MAKE) seed
init install: env
	sh scripts/init.sh
seed: env
	docker compose stop web
	sh scripts/seed.sh
start: env
	docker compose up -d --wait
	$(MAKE) health
	@sh scripts/tailscale.sh up || echo "Tailscale setup incomplete (see above). Retry with make tunnel."
stop: env
	@sh scripts/tailscale.sh down
	docker compose stop
tunnel: env
	sh scripts/tailscale.sh up
tunnel-status: env
	sh scripts/tailscale.sh status
restart: stop
	$(MAKE) start
logs: env
	docker compose logs --tail 100 -f
health: env
	docker compose ps
	docker compose exec -T db pg_isready -U odoo -d reference
	docker compose exec -T web curl -fsS http://127.0.0.1:8069/shop | grep 'Desk Pad' >/dev/null
test: health
	node --env-file=.env node_modules/@playwright/test/cli.js test
reset: env
	@test "$(CONFIRM)" = DELETE || (echo "Requires CONFIRM=DELETE (erases store volumes)"; exit 1)
	docker compose down -v
rebuild: reset
	$(MAKE) setup
	$(MAKE) start
