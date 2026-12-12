"""Small independent journal for the non-transactional evaluation boundary."""
import logging
import uuid
from odoo import api, fields, models, SUPERUSER_ID
from odoo.exceptions import ValidationError

from .client import Client, Failure, Result
from .mapping import order_body

_logger = logging.getLogger(__name__)


class Attempt(models.Model):
    _name = "kount.attempt"
    _description = "Kount evaluation intent"
    _rec_name = "merchant"

    # Deliberately no FK: the caller already owns the transaction row lock,
    # and token flows can evaluate a just-created row before it is visible.
    payment = fields.Integer(required=True, index=True)
    merchant = fields.Char(required=True, index=True)
    environment = fields.Char(required=True)
    client = fields.Char(required=True)
    fallback = fields.Char(required=True)
    outcome = fields.Json()
    _payment_unique = models.Constraint("unique(payment)", "Screening already claimed.")


def screen(tx, cfg, session, ip, collection):
    # Called only while holding FOR UPDATE on tx. Never commit the caller's
    # cursor. A SQL retry after a serialization failure must reuse this result.
    with tx.env.registry.cursor() as cr:
        attempts = api.Environment(cr, SUPERUSER_ID, {})["kount.attempt"]
        row = attempts.search([("payment", "=", tx.id)], limit=1)
        resumed = bool(row)
        if row:
            if (row.environment, row.client) != (cfg.environment, cfg.client_id):
                raise ValidationError(
                    "Screening belongs to a different Kount environment or client."
                )
            if row.outcome:
                return row.outcome
        else:
            row = attempts.create(
                dict(
                    payment=tx.id,
                    merchant=uuid.uuid4().hex,
                    environment=cfg.environment,
                    client=cfg.client_id,
                    fallback=cfg.fallback_decision,
                )
            )
        merchant, fallback, record_id = row.merchant, row.fallback, row.id
        body = order_body(tx, merchant, cfg, session, ip)
    client = Client(cfg)
    if resumed:
        result = Result(reason="interrupted_evaluation")
    else:
        try:
            result = client.evaluate(body)
        except Failure as exc:
            result = Result(reason=exc.reason, order_id=client.known_order)
    values = dict(
        kount_merchant=merchant,
        kount_order=result.order_id or False,
        kount_transaction=result.transaction_id or False,
        kount_environment=cfg.environment,
        kount_client=cfg.client_id,
        kount_source="kount" if result.decision else "fallback",
        kount_decision=result.decision or fallback,
        kount_reason=result.reason or False,
        kount_attempts=client.attempts,
        kount_collection=collection,
        kount_device_attached=result.device,
        kount_duplicate_risk=resumed
        or client.duplicate_risk
        or (client.uncertain and not result.order_id),
    )
    with tx.env.registry.cursor() as cr:
        api.Environment(cr, SUPERUSER_ID, {})["kount.attempt"].browse(record_id).outcome = values
    if not result.decision or not result.order_id or not result.transaction_id:
        _logger.warning(
            "Kount tx=%s source=%s reason=%s missing_ids=%s",
            tx.id,
            values["kount_source"],
            result.reason,
            not (result.order_id and result.transaction_id),
        )
    return values
