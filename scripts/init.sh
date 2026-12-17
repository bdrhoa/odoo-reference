#!/bin/sh
set -eu
docker compose stop web
docker compose up -d --wait db
docker compose run --rm -T web odoo -d reference --stop-after-init --without-demo -i website_sale_stock,sale_management,payment_demo,payment_authorize,delivery,auth_signup,l10n_us --log-level=warn
