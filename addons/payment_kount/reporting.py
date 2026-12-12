"""Transactional outbox. Delivery never invokes payment actions."""
import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import UserError
from .client import Client, Failure, parse
from .mapping import minor
from .settings import settings

_logger = logging.getLogger(__name__)


def snapshot(root, tx):
    paid, _, _ = root._kount_balances()
    state = tx.state
    if tx.operation == "refund":
        status = {"done": "REFUNDED", "pending": "SENT_FOR_REFUND"}.get(state, "REFUND_FAILED")
    elif tx != root and state == "cancel" and paid:
        status = "CAPTURED"
    else:
        status = {
            "pending": "PENDING",
            "authorized": "AUTHORIZED",
            "done": "CAPTURED",
            "cancel": "CANCELED",
            "error": "ERROR",
        }[state]
    data = {"transactionStatus": status}
    if tx == root:
        auth = {
            "authorized": "APPROVED",
            "done": "APPROVED",
            "error": "ERROR",
            "cancel": "UNKNOWN",
        }.get(state)
        if auth:
            data["authorizationStatus"] = {"authResult": auth}
    children = root.child_transaction_ids.sorted("id")
    reversals = []
    for child in (children | children.child_transaction_ids).sorted("id"):
        if child.state == "cancel" and child.operation != "refund":
            reversals.append({"voidedAmount": minor(root.currency_id, child.amount)})
        elif child.state == "done" and child.operation == "refund":
            reversals.append({"refundAmount": minor(root.currency_id, -child.amount)})
    if reversals:
        data["reversals"] = reversals
    return data


class Report(models.Model):
    _name = "kount.report"
    _description = "Kount payment report"
    _order = "id"

    root_id = fields.Many2one("payment.transaction", required=True, index=True, ondelete="restrict")
    effect_id = fields.Many2one("payment.transaction", required=True, ondelete="restrict")
    effect_state = fields.Char(required=True)
    status = fields.Char(required=True)
    snapshot = fields.Json(required=True)
    state = fields.Selection(
        [(x, x.title()) for x in ("pending", "confirmed", "unknown", "rejected")],
        required=True,
        default="pending",
        index=True,
    )
    attempts = fields.Integer()
    reason = fields.Char()
    due = fields.Datetime(default=fields.Datetime.now, index=True)
    duplicate_risk = fields.Boolean()
    _unique = models.Constraint("unique(effect_id,effect_state)", "Duplicate payment report.")

    @api.model
    def _enqueue(self, root, effect):
        data = snapshot(root, effect)
        self.create(
            dict(
                root_id=root.id,
                effect_id=effect.id,
                effect_state=effect.state,
                status=data["transactionStatus"],
                snapshot=data,
            )
        )

    def _payload(self):
        root = self.root_id
        return {
            "merchantOrderId": root.kount_merchant,
            "transactions": [dict(self.snapshot, transactionId=root.kount_transaction)],
        }

    def _lookup(self, client):
        root = self.root_id
        body = client.get(root.kount_order)
        order = body["order"]
        if order.get("merchantOrderId") != root.kount_merchant:
            raise Failure("order_mismatch", permanent=True)
        result = parse(body, root.kount_merchant)
        if not root.kount_transaction and result.transaction_id:
            root.kount_transaction = result.transaction_id
        transactions = order.get("transactions")
        if not isinstance(transactions, list):
            raise Failure("invalid_lookup")
        for remote in transactions:
            if (
                not isinstance(remote, dict)
                or remote.get("transactionId") != root.kount_transaction
            ):
                continue
            if all(remote.get(k) == v for k, v in self.snapshot.items()):
                return True
        return False

    def _deliver(self, cfg, *, reconcile=None):
        self.ensure_one()
        root = self.root_id
        client = Client(cfg)
        if reconcile is None:
            reconcile = self.state == "unknown"
        self.attempts += 1
        try:
            if (root.kount_environment, root.kount_client) != (cfg.environment, cfg.client_id):
                raise Failure("environment_mismatch", permanent=True)
            if not root.kount_order:
                raise Failure("reconcile_missing_order", permanent=True)
            matched = False
            if reconcile or not root.kount_transaction:
                matched = self._lookup(client)
            if not matched:
                if not root.kount_transaction:
                    raise Failure("reconcile_missing_transaction", permanent=True)
                if reconcile:
                    self.duplicate_risk = True
                client.update(root.kount_order, self._payload())
            self.write(dict(state="confirmed", due=False, reason=False))
        except Failure as exc:
            unknown = client.uncertain or reconcile
            state = "unknown" if unknown else "rejected" if exc.permanent else "pending"
            delay = max(60 * 2 ** min(self.attempts, 8), exc.retry_after)
            stop = exc.permanent or self.attempts >= 5 or delay > 86400
            due = False if stop else fields.Datetime.now() + timedelta(seconds=delay)
            self.write(dict(state=state, due=due, reason=exc.reason))
            _logger.warning(
                "Kount report=%s state=%s reason=%s escalated=%s", self.id, state, exc.reason, stop
            )
        self.duplicate_risk = self.duplicate_risk or client.duplicate_risk

    def action_retry(self):
        if not self.env.user.has_group("base.group_system"):
            raise UserError("Administrator access required.")
        for job in self.sudo():
            if job.state != "confirmed" and not job.due:
                job.write(
                    dict(
                        state="unknown" if job.state == "unknown" else "pending",
                        due=fields.Datetime.now(),
                        attempts=0,
                    )
                )

    @api.model
    def _cron_deliver(self):
        cfg = settings(self.env)
        if not cfg.enabled:
            return
        # Oldest outstanding event per transaction only. A blocked order must
        # neither lose an earlier transition nor starve unrelated orders.
        self.env.cr.execute(
            """
            SELECT j.id FROM kount_report j WHERE j.state != 'confirmed' AND j.due <= %s
            AND NOT EXISTS (SELECT 1 FROM kount_report p WHERE p.root_id=j.root_id
                            AND p.id<j.id AND p.state != 'confirmed')
            ORDER BY j.due, j.id LIMIT 20
        """,
            [fields.Datetime.now()],
        )
        for (job_id,) in self.env.cr.fetchall():
            job = self.browse(job_id).try_lock_for_update()
            if not job or not job.due or job.due > fields.Datetime.now():
                continue
            # If the worker exits after sending, the next run must GET first.
            reconcile = job.state == "unknown"
            job.write(
                dict(
                    state="unknown",
                    reason="delivery_in_progress",
                    due=fields.Datetime.now() + timedelta(minutes=2),
                )
            )
            self.env["ir.cron"]._commit_progress(0)
            try:
                with self.env.cr.savepoint():
                    job._deliver(cfg, reconcile=reconcile)
            except Exception:
                # Isolate an unexpected job failure, keeping its ambiguous
                # outcome visible without logging exception payloads.
                job.write(dict(reason="worker_error", due=False, state="unknown"))
                _logger.error("Kount worker failure report=%s", job.id)
            if not self.env["ir.cron"]._commit_progress(1):
                break
