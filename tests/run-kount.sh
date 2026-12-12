#!/bin/sh
# Isolated synthetic suite. Do not inherit .env or reuse the selected store.
set -eu
cd "$(dirname "$0")/.."
export COMPOSE_PROJECT_NAME="odoo-kount-test-$(openssl rand -hex 8)"
export COMPOSE_FILE=docker-compose.yml
export COMPOSE_ENV_FILES=/dev/null COMPOSE_DISABLE_ENV_FILE=1
export DB_PASSWORD="$(openssl rand -hex 24)" SHOPPER_PASSWORD="$(openssl rand -hex 24)" ADMIN_PASSWORD="$(openssl rand -hex 24)"
export PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')"
export KOUNT_ENABLED=false KOUNT_CLIENT_ID='' KOUNT_API_KEY='' KOUNT_CHANNEL='' KOUNT_ENVIRONMENT=''
export KOUNT_MAX_RETRIES='' KOUNT_FALLBACK_DECISION='' KOUNT_WEBHOOK_PUBLIC_KEY=''
export KOUNT_TEST_RUN=isolated
sh scripts/kount-sdk.sh
trap 'docker compose down --volumes' EXIT
sh scripts/init.sh
sh scripts/seed.sh
docker compose run --rm -T web odoo -d reference --stop-after-init --without-demo -u payment_kount --test-tags /payment_kount
export COMPOSE_FILE=docker-compose.yml:tests/kount-compose.yml
docker compose up -d --wait
node node_modules/@playwright/test/cli.js test -c tests/kount.config.js
docker compose exec -T web /entrypoint.sh odoo shell -d reference --no-http --log-level=warn < tests/kount_recovery.py
