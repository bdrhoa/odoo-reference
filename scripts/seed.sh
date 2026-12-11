#!/bin/sh
set -eu
docker compose run --rm -T web odoo shell -d reference --no-http --log-level=error < scripts/seed.py
