"""Kount webhook signature and freshness verification.

Signature: RSA-PSS with SHA-256 (MGF1-SHA256, 32-byte salt) over the exact X-Event-Timestamp text
followed by the original request body bytes, base64-encoded in X-Event-Signature. No alternate
algorithm is ever tried.
"""
import base64
import binascii
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

PING_EVENT_TYPE = 'Webhook.TestPing'


class WebhookRejected(Exception):
    def __init__(self, reason, http_status=401):
        self.reason = reason
        self.http_status = http_status
        super().__init__(reason)


def parse_timestamp(text):
    """Parse an RFC 3339 / ISO 8601 timestamp (or epoch seconds/milliseconds) to aware UTC."""
    value = (text or '').strip()
    if not value:
        raise WebhookRejected('missing_timestamp')
    if value.isdigit():
        number = int(value)
        seconds = number / 1000 if number > 10 ** 11 else number
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise WebhookRejected('malformed_timestamp', 400) from None
    if parsed.tzinfo is None:
        raise WebhookRejected('timestamp_without_timezone', 400)
    return parsed.astimezone(timezone.utc)


def check_freshness(timestamp_text, max_age_seconds, max_future_seconds, now=None):
    """Raise WebhookRejected('expired'|'future_timestamp') outside the window. Returns age (ms)."""
    sent = parse_timestamp(timestamp_text)
    now = now or datetime.now(timezone.utc)
    age_ms = int((now - sent).total_seconds() * 1000)
    if age_ms > max_age_seconds * 1000:
        raise WebhookRejected('expired')
    if -age_ms > max_future_seconds * 1000:
        raise WebhookRejected('future_timestamp')
    return age_ms


def verify_signature(public_key_der, timestamp_text, body_bytes, signature_b64):
    if not signature_b64:
        raise WebhookRejected('missing_signature')
    try:
        signature = base64.b64decode(signature_b64.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise WebhookRejected('signature_decode_failure', 400) from None
    key = serialization.load_der_public_key(public_key_der)
    try:
        key.verify(
            signature,
            timestamp_text.encode('utf-8') + body_bytes,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
            hashes.SHA256(),
        )
    except InvalidSignature:
        raise WebhookRejected('signature_rejected') from None
