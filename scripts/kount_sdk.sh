#!/bin/sh
# Copies the pinned Kount Web Client SDK from node_modules into the Kount add-on's static folder.
# The SDK licence does not permit redistribution, so the copy is gitignored and made at setup time.
# npm verifies the package against package-lock.json integrity; this checks the file itself too.
set -eu
SRC=node_modules/@kount/kount-web-client-sdk/kount-web-client-sdk.js
DEST_DIR=addons/sale_kount/static/lib
EXPECTED=9f1d7845c0f9a9783140d29a76402a7dc8890497678ccc33b281abd2c7d72bff
test -f "$SRC" || { echo "Kount SDK missing: run npm ci first" >&2; exit 1; }
ACTUAL=$( (command -v sha256sum >/dev/null && sha256sum "$SRC" || shasum -a 256 "$SRC") | cut -d' ' -f1)
if [ "$ACTUAL" != "$EXPECTED" ]; then
    echo "Kount SDK checksum mismatch ($ACTUAL); refusing to copy" >&2
    exit 1
fi
mkdir -p "$DEST_DIR"
cp "$SRC" "$DEST_DIR/kount-web-client-sdk.js.tmp"
mv "$DEST_DIR/kount-web-client-sdk.js.tmp" "$DEST_DIR/kount-web-client-sdk.js"
echo "Kount SDK 2.2.4 copied to $DEST_DIR"
