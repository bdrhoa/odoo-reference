#!/bin/sh
set -eu
image=$(docker compose config --images | grep '^odoo:')
mkdir -p upstream
if [ -d upstream/odoo ]; then
  test "$(cat upstream/image)" = "$image" || { echo 'Move existing upstream aside first'; exit 1; }
  exit 0
fi
docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
id=$(docker create "$image")
trap 'docker rm -v "$id" >/dev/null' EXIT
docker cp "$id:/usr/lib/python3/dist-packages/odoo" "upstream/tmp-$id"
mv "upstream/tmp-$id" upstream/odoo
echo "$image" > upstream/image
