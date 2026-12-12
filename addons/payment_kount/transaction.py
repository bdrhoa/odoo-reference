import re
from odoo import fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.http import request

from .client import Client, Failure, parse
from .journal import screen
from .settings import settings

TRACE = dict(copy=False, readonly=True)


class Transaction(models.Model):
    _inherit = "payment.transaction"

    kount_merchant = fields.Char(index=True, **TRACE)
    kount_order = fields.Char(index=True, **TRACE)
    kount_transaction = fields.Char(**TRACE)
    kount_environment = fields.Char(**TRACE)
    kount_client = fields.Char(**TRACE)
    kount_source = fields.Char(**TRACE)
    kount_decision = fields.Char(**TRACE)
    kount_reason = fields.Char(**TRACE)
    kount_attempts = fields.Integer(**TRACE)
    kount_duplicate_risk = fields.Boolean(**TRACE)
    kount_collection = fields.Char(**TRACE)
    kount_device_attached = fields.Boolean(**TRACE)
    kount_reviewer = fields.Char(**TRACE)
    kount_event = fields.Char(**TRACE)
    kount_conflict = fields.Char(**TRACE)
    kount_hold = fields.Boolean(index=True, **TRACE)
    kount_recovery = fields.Char(**TRACE)
    kount_reports = fields.One2many("kount.report", "root_id", groups="base.group_system")
    _merchant_unique = models.Constraint("unique(kount_merchant)", "Duplicate screening attempt.")

    def _kount_lock(self):
        self.ensure_one()
        self.flush_recordset()
        self.env.cr.execute("SELECT id FROM payment_transaction WHERE id=%s FOR UPDATE", [self.id])
        self.invalidate_recordset()

    def _kount_screen(self, cfg):
        session, ip, status = "", "", "missing"
        if request and self.operation != "offline":
            ip = request.httprequest.remote_addr
            cookie = request.httprequest.cookies.get("kount_ddc", "")
            prefix = cfg.ddc + "." + cfg.client_id + "."
            if cookie.startswith(prefix):
                value = cookie[len(prefix) :]
                if re.fullmatch("[a-f0-9]{32}", value):
                    session, status = value, "callback"
                elif value in ("timeout", "failed"):
                    status = value
        self.write(screen(self, cfg, session, ip, status))

    def _apply_updates(self, payment_data):
        # Demo's _apply_updates is its first authorization boundary, also used by
        # token payments and the back-office pending -> authorized transition.
        if (
            self.provider_code != "demo"
            or self.source_transaction_id
            or self.operation == "validation"
            or self.amount <= 0
        ):
            return super()._apply_updates(payment_data)
        self._kount_lock()
        if self.kount_decision and self.state not in ("draft", "pending"):
            return
        if not self.kount_decision and self.state == "draft":
            cfg = settings(self.env)
            if cfg.enabled:
                for order in self.sudo().sale_order_ids.sorted("id"):
                    # Serialize distinct transaction references for one cart. A
                    # concurrent update forces Odoo's normal serialization retry.
                    order.kount_attempt_id = self.id
                    order.flush_recordset(["kount_attempt_id"])
                    others = order.transaction_ids - self
                    if (
                        any(t.state == "pending" for t in others)
                        or order.currency_id.compare_amounts(
                            order.amount_paid + self.amount, order.amount_total
                        )
                        > 0
                    ):
                        raise ValidationError("Check the existing payment before paying again.")
                self.sudo()._kount_screen(cfg)
        if not self.kount_decision:
            return super()._apply_updates(payment_data)
        if self.kount_decision == "DECLINE":
            self.kount_hold = True
            self._set_error("This payment could not be accepted.")
            return
        if self.kount_decision == "REVIEW":
            self.kount_hold = True
        super()._apply_updates(payment_data)
        if self.kount_decision == "REVIEW":
            self.sudo()._kount_resolve()

    def _update_state(self, allowed_states, target_state, state_message):
        changed = super()._update_state(allowed_states, target_state, state_message)
        for tx in changed.sudo():
            root = tx._kount_root()
            if not root.kount_merchant or root.kount_decision == "DECLINE":
                continue
            # Odoo also changes the parent to done/cancel when its children
            # exhaust an authorization. Only report the real child effect.
            if tx == root and tx.child_transaction_ids and target_state in ("done", "cancel"):
                continue
            self.env["kount.report"].sudo()._enqueue(root, tx)
        return changed

    def _kount_root(self):
        root = self
        while root.source_transaction_id:
            root = root.source_transaction_id
        return root

    def _kount_balances(self):
        children = self.child_transaction_ids
        captures = children.filtered(lambda t: t.operation != "refund")
        refunded = (children | captures.child_transaction_ids).filtered(
            lambda t: t.operation == "refund"
        )
        paid = sum(captures.filtered(lambda t: t.state == "done").mapped("amount"))
        if not captures and self.state == "done":
            paid = self.amount
        returned = -sum(refunded.filtered(lambda t: t.state == "done").mapped("amount"))
        waiting = (captures | refunded).filtered(
            lambda t: t.state in ("draft", "pending", "authorized")
        )
        return self.currency_id.round(paid), self.currency_id.round(returned), bool(waiting)

    def _kount_resolve(self, retry=False):
        """Called with the parent locked. Only Demo has atomic local effects."""
        self.ensure_one()
        if self.kount_decision != "REVIEW" or not self.kount_hold:
            return
        if (
            self.kount_recovery
            and not retry
            and self.kount_recovery in ("capture_failed", "refund_failed")
        ):
            return
        self.kount_recovery = False
        paid, returned, waiting = self._kount_balances()
        if waiting or self.state == "pending":
            self.kount_recovery = "provider_pending"
            return
        if self.state == "authorized" and self.kount_reviewer != "DECLINE":
            try:
                with self.env.cr.savepoint():
                    capture = self._capture(self.currency_id.round(self.amount - paid))
                if capture.state != "done":
                    self.kount_recovery = (
                        "capture_failed" if capture.state == "error" else "provider_pending"
                    )
                    return
            except UserError:
                self.kount_recovery = "capture_failed"
                return
            paid, returned, waiting = self._kount_balances()
        if self.kount_reviewer == "DECLINE":
            if self.state == "authorized":
                self._void(self.currency_id.round(self.amount - paid))
                if self.state == "authorized":
                    self.kount_recovery = "void_failed"
                    return
            if self.currency_id.compare_amounts(paid, returned) > 0:
                try:
                    with self.env.cr.savepoint():
                        refund = self._refund(self.currency_id.round(paid - returned))
                    if refund.state != "done":
                        self.kount_recovery = (
                            "refund_failed" if refund.state == "error" else "provider_pending"
                        )
                except UserError:
                    self.kount_recovery = "refund_failed"
            return
        if (
            self.state != "done"
            or self.currency_id.compare_amounts(paid, self.amount)
            or returned
            or waiting
        ):
            self.kount_recovery = "payment_unresolved"
            return
        if self.kount_reviewer == "APPROVE":
            self.write({"kount_hold": False, "is_post_processed": False})
            self._post_process()

    def _kount_reconcile(self, order_id):
        """Operator-supplied candidate after an uncertain POST. Never re-evaluate."""
        self.ensure_one()
        self._kount_lock()
        cfg = settings(self.env)
        if (
            not cfg.enabled
            or not self.kount_merchant
            or self.kount_order not in (False, order_id)
            or (self.kount_environment, self.kount_client) != (cfg.environment, cfg.client_id)
        ):
            raise UserError("Check Kount configuration and existing order link.")
        try:
            body = Client(cfg).get(order_id)
        except Failure as exc:
            raise UserError("Kount lookup failed (%s)." % exc.reason) from None
        if body["order"].get("merchantOrderId") != self.kount_merchant:
            raise UserError("Merchant order does not match.")
        result = parse(body, self.kount_merchant)
        if not result.transaction_id or self.kount_transaction not in (
            False,
            result.transaction_id,
        ):
            raise UserError("Kount must confirm a single matching transaction identifier.")
        self.write(dict(kount_order=order_id, kount_transaction=result.transaction_id))
        if result.decision and self.kount_decision != result.decision:
            self.write(dict(kount_hold=True, kount_recovery="decision_discrepancy"))
        self.kount_reports.action_retry()

    def action_kount_recover(self):
        self.ensure_one()
        if not self.env.user.has_group("base.group_system"):
            raise UserError("Administrator access required.")
        self._kount_lock()
        if self.kount_recovery == "decision_discrepancy":
            raise UserError("Escalate the discrepancy to the fraud team.")
        self._kount_resolve(retry=True)

    def _post_process(self):
        # Do not run Sales confirmation, invoicing or success mail on a held
        # parent. Child captures/refunds still follow normal accounting.
        held = self.filtered(lambda t: t.kount_hold and t.state in ("authorized", "done"))
        if held:
            held.is_post_processed = True
        return super(Transaction, self - held)._post_process()

    def _capture(self, amount_to_capture=None):
        if self.kount_merchant:
            self._kount_lock()
            paid, _, waiting = self._kount_balances()
            if (
                self.state != "authorized"
                or waiting
                or (amount_to_capture is not None and amount_to_capture <= 0)
                or self.kount_reviewer == "DECLINE"
                or self.currency_id.compare_amounts(
                    paid + (amount_to_capture or self.amount), self.amount
                )
                > 0
            ):
                raise ValidationError("This authorization cannot be captured.")
        return super()._capture(amount_to_capture)

    def _void(self, amount_to_void=None):
        if self.kount_merchant:
            self._kount_lock()
            paid, _, waiting = self._kount_balances()
            amount = amount_to_void or self.amount
            if (
                self.state != "authorized"
                or waiting
                or amount <= 0
                or self.currency_id.compare_amounts(paid + amount, self.amount) > 0
            ):
                raise ValidationError("This authorization cannot be voided.")
        return super()._void(amount_to_void)

    def _refund(self, amount_to_refund=None):
        root = self._kount_root()
        if root.kount_merchant:
            root._kount_lock()
            paid, returned, waiting = root._kount_balances()
            amount = amount_to_refund or self.amount
            if (
                waiting
                or amount <= 0
                or self.currency_id.compare_amounts(returned + amount, paid) > 0
            ):
                raise ValidationError("Refund exceeds the available captured balance.")
        return super()._refund(amount_to_refund)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    kount_attempt_id = fields.Integer(copy=False, readonly=True)

    def _kount_check_release(self, delivery=False):
        for order in self.sudo():
            txs = (order.transaction_ids | order.invoice_ids.transaction_ids).filtered(
                "kount_merchant"
            )
            approved = txs.filtered(
                lambda t: t.state in ("authorized", "done") and not t.kount_hold
            )
            if any(
                t.kount_hold and (t.state not in ("cancel", "error") or not approved) for t in txs
            ):
                raise UserError("Payment is on fraud hold. Fulfillment is blocked.")
            if delivery and txs:
                if not approved:
                    raise UserError("No successful screened payment is available.")
                for tx in approved:
                    paid, returned, waiting = tx._kount_balances()
                    if (
                        tx.state != "done"
                        or waiting
                        or returned >= paid
                        or tx.currency_id.compare_amounts(paid, tx.amount) < 0
                    ):
                        raise UserError("Confirm capture before delivering this order.")

    def action_confirm(self):
        self._kount_check_release()
        return super().action_confirm()


class StockMove(models.Model):
    _inherit = "stock.move"

    def _action_done(self, cancel_backorder=False):
        outgoing = self.filtered(lambda m: m.location_dest_id.usage == "customer")
        orders = outgoing.sudo().sale_line_id.order_id | outgoing.sudo().picking_id.sale_id
        orders._kount_check_release(delivery=True)
        return super()._action_done(cancel_backorder=cancel_backorder)
