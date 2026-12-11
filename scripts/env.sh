#!/bin/sh
set -eu
umask 077
if [ ! -e .env ]; then
  for key in DB_PASSWORD ADMIN_PASSWORD SHOPPER_PASSWORD; do
    echo "$key=$(openssl rand -hex 16)"
  done > .env
fi
