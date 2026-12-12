"""Kount ingress. Authenticate exact bytes before handling any business event."""
import base64
import hashlib
import json
import logging
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from odoo import http
from odoo.http import request
from odoo.addons.payment.controllers.post_processing import PaymentPostProcessing
from odoo.addons.payment_demo.controllers.main import PaymentDemoController
from werkzeug.exceptions import Forbidden

from .config import ROUTE, public_key
from .settings import settings

_logger = logging.getLogger(__name__)
MAX_BODY = 65536


def verify(key, timestamp, signature, raw, now):
    if not timestamp or not signature:
        return "missing_headers"
    try:
        sent = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        age = (now - sent).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return "invalid_time"
    if age > 2700:
        return "expired"
    if age < -60:
        return "future"
    try:
        public_key(key).verify(
            base64.b64decode(signature, validate=True),
            timestamp.encode() + raw,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
            hashes.SHA256(),
        )
    except (ValueError, InvalidSignature):
        return "invalid_signature"
    return ""


def decision(event):
    kind = event.get("eventType")
    if kind == "Order.StatusChange" and event.get("fieldName") == "status":
        changes = [event]
    elif kind in ("OrderUpdate", "Order.Update") and isinstance(event.get("fields"), list):
        changes = [
            f
            for f in event["fields"]
            if isinstance(f, dict) and f.get("name") in ("order.decision", "status")
        ]
        if not changes:
            return "ignore"
    else:
        return None
    if len(changes) != 1 or changes[0].get("oldValue", "REVIEW") != "REVIEW":
        return None
    value = changes[0].get("newValue")
    if value in ("APPROVE", "APPROVED"):
        return "APPROVE"
    if value in ("DECLINE", "DECLINED"):
        return "DECLINE"
    return None


def process(env, cfg, event, digest):
    outcome = decision(event)
    if outcome == "ignore":
        return 200
    oid = event.get("orderId") or event.get("kountOrderId")
    merchant = event.get("merchantOrderId")
    if not outcome or not all(isinstance(k, str) and k for k in (oid, merchant)):
        return 400
    if (
        event.get("clientId", cfg.client_id) != cfg.client_id
        or event.get("channel", cfg.channel) != cfg.channel
        or event.get("kountOrderId", oid) != oid
    ):
        return 403
    tx = (
        env["payment.transaction"]
        .sudo()
        .search(
            [
                ("kount_merchant", "=", merchant),
                ("kount_order", "=", oid),
                ("kount_client", "=", cfg.client_id),
                ("kount_environment", "=", cfg.environment),
            ],
            limit=1,
        )
    )
    if not tx:
        return 503  # may race the evaluation commit, request a fresh delivery
    tx._kount_lock()
    if tx.kount_decision != "REVIEW":
        return 409
    if tx.kount_reviewer:
        if tx.kount_reviewer != outcome:
            tx.kount_conflict = digest
            _logger.error("Kount conflicting reviewer outcome tx=%s", tx.id)
            return 409
        return 200
    tx.write({"kount_reviewer": outcome, "kount_event": digest})
    tx._kount_resolve()
    return 200


class Kount(http.Controller):
    @http.route("/payment/kount/device", type="jsonrpc", auth="public", methods=["POST"])
    def device(self):
        cfg = settings(request.env)
        return {"clientID": cfg.client_id, "environment": cfg.ddc} if cfg.enabled else None

    @http.route(
        ROUTE,
        type="http",
        auth="public",
        csrf=False,
        methods=["POST"],
        save_session=False,
        max_content_length=MAX_BODY,
    )
    def webhook(self, **kwargs):
        req = request.httprequest
        if not req.is_secure:
            return request.make_response("", status=403)
        if req.mimetype != "application/json":
            return request.make_response("", status=415)
        raw = req.get_data()
        if len(raw) > MAX_BODY:
            return request.make_response("", status=413)
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict):
            return request.make_response("", status=400)
        if event == {"eventType": "Webhook.TestPing"}:
            return request.make_response("", status=200)
        cfg = settings(request.env)
        if not cfg.webhook_public_key or not cfg.enabled:
            return request.make_response("", status=503)
        error = verify(
            cfg.webhook_public_key,
            req.headers.get("X-Event-Timestamp"),
            req.headers.get("X-Event-Signature"),
            raw,
            datetime.now(timezone.utc),
        )
        if error:
            _logger.warning("Kount webhook rejected reason=%s bytes=%s", error, len(raw))
            return request.make_response("", status=401)
        status = process(request.env, cfg, event, hashlib.sha256(raw).hexdigest())
        if status != 200:
            _logger.warning("Kount webhook unprocessed status=%s", status)
        return request.make_response("", status=status)


class DemoCheckout(PaymentDemoController):
    @http.route()
    def demo_simulate_payment(self, **data):
        if settings(request.env).enabled:
            tx = PaymentPostProcessing()._get_monitored_transaction()
            if (
                not tx
                or tx.reference != data.get("reference")
                or tx.provider_code != "demo"
                or tx.source_transaction_id
                or data.get("manual_capture")
                or data.get("simulated_state") not in ("pending", "done", "cancel", "error")
            ):
                raise Forbidden()
            if tx.state != "draft":
                return
        return super().demo_simulate_payment(**data)
