"""Kount 360 webhook processor: POST /kount/webhook.

Provider-specific verification and handling live here. Responses:
  200  verified event stored (applied, duplicate, deferred, ignored) or exact test ping
  401  missing/invalid signature or timestamp outside the freshness window
  400  malformed signature/timestamp encoding
  503  business event received while the webhook public key is not configured
Diagnostics are summary-only: reason, body length and SHA-256, key fingerprint.
"""
import hashlib
import logging

from odoo import http
from odoo.http import request

from ...services.config import KountConfigError, get_config
from ...services.webhook_crypto import (PING_EVENT_TYPE, WebhookRejected, check_freshness,
                                        verify_signature)

_logger = logging.getLogger(__name__)

WEBHOOK_ROUTE = '/kount/webhook'


def _reply(status, outcome, **extra):
    return request.make_json_response({'outcome': outcome, **extra}, status=status)


class KountWebhookController(http.Controller):

    @http.route(WEBHOOK_ROUTE, type='http', auth='public', methods=['POST'], csrf=False,
                save_session=False)
    def kount_webhook(self, **_kwargs):
        body = request.httprequest.get_data(cache=True)
        body_hash = hashlib.sha256(body).hexdigest()
        headers = request.httprequest.headers
        timestamp = headers.get('X-Event-Timestamp')
        signature = headers.get('X-Event-Signature')
        Event = request.env['kount.webhook.event'].sudo()
        payload = Event._payload_json(body)
        event_type = payload.get('eventType') if isinstance(payload, dict) else None

        # Exact, allowlisted ping: no state change, proves reachability only.
        if event_type == PING_EVENT_TYPE and isinstance(payload, dict):
            _logger.info('Kount webhook test ping (%d bytes)', len(body))
            return _reply(200, 'test_ping')

        # The receiving website supplies the exact key: matched by its public webhook origin
        # (e.g. a tunnel hostname), else the website serving the request's domain.
        website = request.env['website'].sudo()._kount_website_for_host(request.httprequest.host)
        try:
            cfg = get_config(request.env, website)
        except KountConfigError:
            cfg = None
        if not cfg or not cfg.webhook_public_key_der:
            _logger.warning('Kount webhook rejected: public key not configured (body sha256 %s)',
                            body_hash[:16])
            return _reply(503, 'not_configured')

        fingerprint = cfg.webhook_key_fingerprint
        try:
            if not timestamp:
                raise WebhookRejected('missing_timestamp')
            if not signature:
                raise WebhookRejected('missing_signature')
            check_freshness(timestamp, cfg.webhook_max_age, cfg.webhook_future_skew)
            verify_signature(cfg.webhook_public_key_der, timestamp, body, signature)
        except WebhookRejected as exc:
            _logger.warning('Kount webhook rejected: %s (len %d, sha256 %s, key %s)', exc.reason,
                            len(body), body_hash[:16], fingerprint[:16])
            return _reply(exc.http_status, exc.reason)

        if not isinstance(payload, dict):
            _logger.warning('Kount webhook: signed body is not a JSON object (sha256 %s)', body_hash[:16])
            return _reply(400, 'malformed_body')

        event_id = payload.get('id') or payload.get('eventId')
        key = str(event_id) if event_id else hashlib.sha256(timestamp.encode() + body).hexdigest()
        vals = {
            'event_key': key[:200], 'event_timestamp': timestamp[:64], 'body_sha256': body_hash,
            'key_fingerprint': fingerprint, 'signature_verified': True, 'website_id': website.id,
            **Event._summary_from_payload(payload),
        }
        event, is_new = Event._record(vals)
        if not is_new and event.state not in ('deferred', 'failed', 'received'):
            return _reply(200, 'duplicate', state=event.state)
        try:
            with request.env.cr.savepoint():
                state = event._process()
        except Exception as exc:  # durable failure: stored for the recovery job
            if exc.__class__.__name__ in ('SerializationFailure', 'LockNotAvailable',
                                          'DeadlockDetected'):
                raise  # let Odoo retry the whole request against the newer state
            _logger.exception('Kount webhook processing failed for event %s', key)
            event.write({'state': 'failed', 'detail': type(exc).__name__})
            state = 'failed'
        return _reply(200, state)


