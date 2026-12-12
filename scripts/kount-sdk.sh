#!/bin/sh
set -eu
dest=addons/payment_kount/static/sdk
mkdir -p "$dest"
cp node_modules/@kount/kount-web-client-sdk/kount-web-client-sdk.js "$dest/"
cp node_modules/@kount/kount-web-client-sdk/LICENSE "$dest/"
