import base64
import json
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from odoo.tests import tagged

from odoo.addons.sale_kount.services.webhook_crypto import (WebhookRejected, check_freshness,
                                                            verify_signature)

from .common import KountHttpCase

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.public_key().public_bytes(serialization.Encoding.PEM,
                                    serialization.PublicFormat.SubjectPublicKeyInfo).decode()
DER = KEY.public_key().public_bytes(serialization.Encoding.DER,
                                    serialization.PublicFormat.SubjectPublicKeyInfo)


def now_iso(delta=timedelta()):
    return (datetime.now(timezone.utc) + delta).strftime('%Y-%m-%dT%H:%M:%SZ')


def sign(timestamp, body, key=KEY):
    signature = key.sign(timestamp.encode() + body,
                         padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
                         hashes.SHA256())
    return base64.b64encode(signature).decode()


@tagged('post_install', '-at_install', 'sale_kount')
class TestWebhook(KountHttpCase):

    def post(self, payload, timestamp=None, signature=None, raw=None, sign_it=True, key=KEY,
             host=None):
        body = raw if raw is not None else json.dumps(payload).encode()
        timestamp = timestamp or now_iso()
        headers = {'Content-Type': 'application/json'}
        if host:
            headers['Host'] = host
        if timestamp:
            headers['X-Event-Timestamp'] = timestamp
        if sign_it:
            headers['X-Event-Signature'] = signature or sign(timestamp, body, key)
        return self.url_open('/kount/webhook', data=body, headers=headers)

    def decision_payload(self, event_id='evt-1', decision='APPROVE', order_id='KORD777'):
        return {'id': event_id, 'eventType': 'Order.StatusChange', 'kountOrderId': order_id,
                'merchantOrderId': 'S00001', 'fieldName': 'status', 'oldValue': 'REVIEW',
                'newValue': decision}

    def test_crypto_helpers(self):
        ts = now_iso()
        body = b'{"a":1}'
        verify_signature(DER, ts, body, sign(ts, body))
        with self.assertRaises(WebhookRejected):
            verify_signature(DER, ts, body + b' ', sign(ts, body))
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with self.assertRaises(WebhookRejected):
            verify_signature(DER, ts, body, sign(ts, body, other))
        with self.assertRaises(WebhookRejected):
            check_freshness(now_iso(-timedelta(minutes=46)), 2700, 300)
        with self.assertRaises(WebhookRejected):
            check_freshness(now_iso(timedelta(minutes=10)), 2700, 300)
        check_freshness(now_iso(-timedelta(minutes=44)), 2700, 300)

    def test_test_ping_is_a_no_op(self):
        response = self.post({'eventType': 'Webhook.TestPing'}, sign_it=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['outcome'], 'test_ping')
        self.assertFalse(self.env['kount.webhook.event'].search([]))

    def test_tunnel_hostname_selects_the_website_and_its_key(self):
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        other_pem = other_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        self.set_kount(KOUNT_WEBHOOK_PUBLIC_KEY=PEM)
        second = self.env['website'].create({'name': 'Tunnel Shop'})
        self.set_kount(website=second, KOUNT_WEBHOOK_PUBLIC_KEY=other_pem,
                       KOUNT_WEBHOOK_BASE_URL='https://hook-b.trycloudflare.com/')
        self.assertEqual(second.kount_webhook_base_url, 'https://hook-b.trycloudflare.com/')
        self.assertEqual(second.kount_webhook_url(), 'https://hook-b.trycloudflare.com/kount/webhook')
        payload = self.decision_payload(event_id='evt-tunnel', order_id='KORD-T')
        # Signed with the second website's key but sent to the default host: refused.
        self.assertEqual(self.post(payload, key=other_key).status_code, 401)
        # Same event through the tunnel hostname: verified with the second website's key.
        response = self.post(payload, key=other_key, host='hook-b.trycloudflare.com')
        self.assertEqual(response.status_code, 200, response.text)
        event = self.env['kount.webhook.event'].search([('event_key', '=', 'evt-tunnel')])
        self.assertEqual(event.website_id, second)

    def test_unconfigured_key_rejects_events(self):
        response = self.post(self.decision_payload())
        self.assertEqual(response.status_code, 503)

    def test_signed_event_is_recorded_once(self):
        self.set_kount(KOUNT_WEBHOOK_PUBLIC_KEY=PEM)
        payload = self.decision_payload()
        response = self.post(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['outcome'], 'deferred', 'no matching order yet')
        again = self.post(payload)
        self.assertEqual(again.status_code, 200)
        events = self.env['kount.webhook.event'].search([('event_key', '=', 'evt-1')])
        self.assertEqual(len(events), 1)
        self.assertEqual(events.deliveries, 2)
        self.assertTrue(events.signature_verified)
        self.assertEqual(len(events.key_fingerprint), 64)

    def test_rejections(self):
        self.set_kount(KOUNT_WEBHOOK_PUBLIC_KEY=PEM)
        payload = self.decision_payload('evt-rej')
        body = json.dumps(payload).encode()
        ts = now_iso()
        cases = [
            (dict(signature=sign(ts, body + b'x'), timestamp=ts), 401),
            (dict(timestamp=now_iso(-timedelta(hours=1))), 401),
            (dict(timestamp=now_iso(timedelta(hours=1))), 401),
            (dict(signature='%%%not-base64%%%', timestamp=ts), 400),
            (dict(sign_it=False), 401),
            (dict(timestamp='yesterday'), 400),
        ]
        for kwargs, status in cases:
            response = self.post(payload, **kwargs)
            self.assertEqual(response.status_code, status, kwargs)
        # A ping with extra content still never changes state; a signed non-JSON body is refused.
        response = self.post(None, raw=b'not json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.env['kount.webhook.event'].search([('event_key', '=', 'evt-rej')]))

    def test_signed_decision_applies_to_review_order(self):
        self.set_kount(KOUNT_WEBHOOK_PUBLIC_KEY=PEM)
        order = self.make_order()
        ev = self.env['kount.evaluation'].create({
            'name': 'att-webhook', 'sale_order_id': order.id, 'tx_reference': 'WH-1',
            'fingerprint': 'w', 'state': 'decided', 'decision': 'REVIEW',
            'decision_source': 'kount', 'review_state': 'open', 'kount_order_id': 'KORD777',
            'merchant_order_id': order.name})
        payload = dict(self.decision_payload('evt-apply'), merchantOrderId=order.name)
        response = self.post(payload)
        self.assertEqual(response.json()['outcome'], 'applied')
        self.env.invalidate_all()
        self.assertEqual(ev.reviewer_decision, 'APPROVE')
        event = self.env['kount.webhook.event'].search([('event_key', '=', 'evt-apply')])
        self.assertEqual(event.website_id, self.website)
