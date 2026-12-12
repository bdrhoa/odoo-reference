import json
import logging
import time
from datetime import timedelta

import psycopg2

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import UserError

from ..services import client as kclient
from ..services import mapping
from ..services.config import KountConfigError, get_config

_logger = logging.getLogger(__name__)

UNRESOLVED_STATES = ('pending', 'sending', 'unknown')
# A claim found for the same transaction reference and order content is only reused when it is
# this recent (Odoo re-runs a request after a serialization failure; that must not re-send).
REUSE_WINDOW = timedelta(minutes=30)
STALE_AFTER = timedelta(minutes=5)

CUSTOMER_MESSAGES = {
    'decline': "We could not accept this payment. Please use a different payment method or "
               "contact us.",
    'held': "We could not confirm your payment right now. No payment was taken. Your order "
            "is on hold and our team will contact you.",
    'unavailable': "Payment is temporarily unavailable. No payment was taken. Please try again "
                   "in a few minutes.",
}


def commit(cr):
    """Commit between provider side effects in jobs; tests run inside one rolled-back cursor."""
    import odoo.modules.module
    if not odoo.modules.module.current_test:
        cr.commit()


def rollback(cr):
    import odoo.modules.module
    if not odoo.modules.module.current_test:
        cr.rollback()


class ScreeningResult(dict):
    """action: allow | decline | held | unavailable; attempt_id; decision; source; message."""

    @property
    def action(self):
        return self['action']


class KountEvaluation(models.Model):
    _name = 'kount.evaluation'
    _description = 'Kount Order Evaluation'
    _order = 'id desc'
    _rec_name = 'name'

    name = fields.Char('Attempt ID', required=True, readonly=True, index=True, copy=False)
    sale_order_id = fields.Many2one('sale.order', required=True, readonly=True, index=True,
                                    ondelete='restrict')
    tx_reference = fields.Char('Payment Reference', required=True, readonly=True, index=True)
    website_id = fields.Many2one('website', readonly=True, index=True, ondelete='restrict',
                                 help='Website whose Kount configuration and channel were used.')
    transaction_id = fields.Many2one('payment.transaction', compute='_compute_transaction_id')
    fingerprint = fields.Char(readonly=True, required=True)
    environment = fields.Char(readonly=True)
    state = fields.Selection([
        ('pending', 'Intent saved'),
        ('sending', 'Sent, awaiting response'),
        ('decided', 'Decided'),
        ('unknown', 'Outcome unknown'),
        ('failed', 'Not sent'),
        ('abandoned', 'Closed by operator'),
    ], required=True, default='pending', readonly=True, index=True)
    decision = fields.Selection([('APPROVE', 'Approve'), ('DECLINE', 'Decline'),
                                 ('REVIEW', 'Review')], readonly=True)
    decision_source = fields.Selection([
        ('kount', 'Kount'), ('reconciliation', 'Kount (reconciled)'),
        ('fallback', 'Local fallback (not a Kount decision)')], readonly=True)
    fallback_reason = fields.Char(readonly=True)
    failure_reason = fields.Char(readonly=True)
    kount_order_id = fields.Char('Kount Order ID', readonly=True, index=True)
    kount_transaction_id = fields.Char('Kount Transaction ID', readonly=True)
    merchant_order_id = fields.Char(readonly=True)
    correlation_id = fields.Char(readonly=True)
    device_session_id = fields.Char(readonly=True)
    ddc_status = fields.Selection([('collected', 'Collected'), ('not_collected', 'Not collected'),
                                   ('no_session', 'No browser session')], readonly=True)
    kount_device_id = fields.Char('Kount Device ID', readonly=True)
    attempt_count = fields.Integer(readonly=True)
    token_requests = fields.Integer(readonly=True)
    api_requests = fields.Integer(readonly=True)
    attempt_log = fields.Text(readonly=True)
    payload_sha256 = fields.Char(readonly=True)
    sent_at = fields.Datetime(readonly=True)
    decided_at = fields.Datetime(readonly=True)
    escalated = fields.Boolean(readonly=True, index=True)
    escalation_reason = fields.Char(readonly=True)
    bypass_detected = fields.Boolean(readonly=True, help="The provider reported payment progress "
                                     "for a transaction that screening did not allow.")
    # REVIEW lifecycle
    review_state = fields.Selection([
        ('none', 'Not under review'), ('open', 'Open'), ('approved', 'Approved by reviewer'),
        ('declined', 'Declined by reviewer'), ('conflict', 'Conflicting decisions')],
        default='none', required=True, readonly=True)
    reviewer_decision = fields.Selection([('APPROVE', 'Approve'), ('DECLINE', 'Decline')],
                                         readonly=True)
    reviewer_event_id = fields.Many2one('kount.webhook.event', readonly=True)
    reviewer_decided_at = fields.Datetime(readonly=True)
    conflict_event_ids = fields.Many2many('kount.webhook.event', readonly=True,
                                          string='Conflicting events')
    capture_state = fields.Selection([
        ('none', 'Not required'), ('requested', 'Requested'), ('sending', 'Sent to provider'),
        ('pending', 'Provider pending'), ('captured', 'Captured'), ('failed', 'Failed'),
        ('unknown', 'Unknown')], default='none', required=True, readonly=True)
    capture_reference = fields.Char(readonly=True)
    refund_state = fields.Selection([
        ('none', 'Not required'), ('requested', 'Requested'), ('sending', 'Sent to provider'),
        ('pending', 'Provider pending'), ('refunded', 'Refunded'), ('voided', 'Authorization voided'),
        ('not_needed', 'No payment taken'), ('failed', 'Failed'), ('unknown', 'Unknown')],
        default='none', required=True, readonly=True)
    refund_reference = fields.Char(readonly=True)
    report_ids = fields.One2many('kount.report', 'evaluation_id', readonly=True)
    operator_kount_order_id = fields.Char(
        'Kount order ID found by operator',
        help='For an unknown outcome without an order ID: the Kount order ID found in the portal.')

    _attempt_unique = models.Constraint('UNIQUE(name)', 'The attempt ID must be unique.')
    _claim_unique = models.Constraint('UNIQUE(tx_reference, fingerprint)',
                                      'One evaluation per payment attempt and order content.')

    def _compute_transaction_id(self):
        txs = self.env['payment.transaction'].sudo().search(
            [('kount_attempt_id', 'in', self.mapped('name'))])
        by_attempt = {tx.kount_attempt_id: tx for tx in txs}
        for ev in self:
            ev.transaction_id = by_attempt.get(ev.name, False)

    # ------------------------------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------------------------------

    def _log(self, entry):
        self.ensure_one()
        log = json.loads(self.attempt_log or '[]')
        log.append({'at': fields.Datetime.now().isoformat(), **entry})
        return json.dumps(log[-50:])

    def _escalate(self, reason):
        """Assign a recovery owner on the sales order. Idempotent per reason."""
        for ev in self:
            ev.sudo().write({'escalated': True, 'escalation_reason': reason})
            ev.sale_order_id._kount_schedule_activity(reason)
            _logger.warning('Kount escalation for %s (attempt %s): %s',
                            ev.sale_order_id.name, ev.name, reason)

    def _payment_tx(self):
        self.ensure_one()
        return self.env['payment.transaction'].sudo().search(
            [('kount_attempt_id', '=', self.name)], limit=1)

    def _config(self):
        self.ensure_one()
        return get_config(self.env, self.website_id or None)

    @api.model
    def kount_ddc_enabled(self, website=None):
        """Used by the frontend layout to decide whether to load device collection."""
        try:
            cfg = get_config(self.env, website or None)
        except KountConfigError:
            return False
        return cfg.screening_ready

    # ------------------------------------------------------------------------------------------
    # Pre-authorization screening (durable, separate committed cursors)
    # ------------------------------------------------------------------------------------------

    @api.model
    def _screen_transaction(self, tx, order, website, *, device_session_id=None,
                            ddc_collected=False, user_ip=None):
        """Evaluate ``tx`` with Kount before the provider is asked to authorize it.

        Every durable step runs in its own committed cursor so that intent is saved before the
        request is sent and the outcome survives a crash or a rollback of the calling request.
        """
        try:
            cfg = get_config(self.env, website)
        except KountConfigError as exc:
            _logger.error('Kount configuration invalid for %s; refusing payment %s: %s',
                          website.name, tx.reference, exc)
            return ScreeningResult(action='unavailable', attempt_id=False,
                                   message=CUSTOMER_MESSAGES['unavailable'])

        attempt_id = kclient.new_attempt_id()
        sid = device_session_id if (device_session_id and ddc_collected) else None
        payload = mapping.build_evaluation_payload(
            order, tx, attempt_id, channel=cfg.channel, device_session_id=sid, user_ip=user_ip)
        fingerprint = mapping.payload_fingerprint(payload)
        claim_vals = {
            'name': attempt_id, 'sale_order_id': order.id, 'tx_reference': tx.reference,
            'fingerprint': fingerprint, 'environment': cfg.environment, 'website_id': website.id,
            'merchant_order_id': order.name, 'device_session_id': sid,
            'ddc_status': 'collected' if sid else ('not_collected' if device_session_id
                                                   else 'no_session'),
            'payload_sha256': fingerprint, 'state': 'pending',
        }
        claimed = self._claim(order.id, tx.reference, fingerprint, claim_vals)
        if claimed['kind'] == 'blocked':
            return ScreeningResult(action='held', attempt_id=False,
                                   message=CUSTOMER_MESSAGES['held'])
        if claimed['kind'] == 'existing':
            return self._resume_existing(claimed['name'], cfg)
        return self._send_claimed(attempt_id, payload, cfg)

    def _new_env(self, cr):
        cr.execute("SET LOCAL lock_timeout = '5s'")
        return api.Environment(cr, SUPERUSER_ID, {})

    def _claim(self, order_id, tx_reference, fingerprint, vals):
        """Atomically claim the evaluation for (transaction reference, order content)."""
        with self.env.registry.cursor() as cr:
            env = self._new_env(cr)
            Eval = env['kount.evaluation']
            blocking = Eval.search([('sale_order_id', '=', order_id),
                                    ('state', 'in', UNRESOLVED_STATES),
                                    ('tx_reference', '!=', tx_reference)], limit=1)
            if blocking:
                return {'kind': 'blocked', 'name': blocking.name}
            try:
                with cr.savepoint():
                    Eval.create(vals)
                return {'kind': 'claimed', 'name': vals['name']}
            except psycopg2.IntegrityError:
                pass
        # Lost the race (or this request is being re-run): use the winner's saved state.
        with self.env.registry.cursor() as cr:
            existing = self._new_env(cr)['kount.evaluation'].search(
                [('tx_reference', '=', tx_reference), ('fingerprint', '=', fingerprint)], limit=1)
            return {'kind': 'existing', 'name': existing.name}

    def _resume_existing(self, name, cfg):
        """Return the saved outcome of an attempt owned by another handler; never re-send."""
        give_up = time.monotonic() + min(cfg.deadline + 2, 20)
        while True:
            with self.env.registry.cursor() as cr:
                ev = self._new_env(cr)['kount.evaluation'].search([('name', '=', name)], limit=1)
                state, created = ev.state, ev.create_date
                result = ev._result_for_payment() if state == 'decided' else None
            if result:
                if created and fields.Datetime.now() - created > REUSE_WINDOW:
                    _logger.warning('Kount attempt %s is too old to reuse for a new payment', name)
                    return ScreeningResult(action='unavailable', attempt_id=False,
                                           message=CUSTOMER_MESSAGES['unavailable'])
                return result
            if state in ('unknown', 'abandoned'):
                return ScreeningResult(action='held', attempt_id=name,
                                       message=CUSTOMER_MESSAGES['held'])
            if state == 'failed':
                return ScreeningResult(action='unavailable', attempt_id=name,
                                       message=CUSTOMER_MESSAGES['unavailable'])
            if time.monotonic() > give_up:
                return ScreeningResult(action='held', attempt_id=name,
                                       message=CUSTOMER_MESSAGES['held'])
            time.sleep(0.25)

    def _result_for_payment(self):
        self.ensure_one()
        if self.state != 'decided':
            return None
        action = 'decline' if self.decision == 'DECLINE' else 'allow'
        return ScreeningResult(action=action, attempt_id=self.name, decision=self.decision,
                               source=self.decision_source,
                               message=CUSTOMER_MESSAGES['decline'] if action == 'decline' else '')

    def _write_in_new_cursor(self, name, vals_fn):
        with self.env.registry.cursor() as cr:
            ev = self._new_env(cr)['kount.evaluation'].search([('name', '=', name)], limit=1)
            vals = vals_fn(ev)
            ev.write(vals)
            return ev._result_for_payment()

    def _send_claimed(self, name, payload, cfg):
        api_client = kclient.KountClient(cfg)
        budget = kclient.Budget(cfg.deadline)
        # 1. Authenticate before marking the write as in flight: a token failure sends nothing.
        try:
            api_client.token(budget)
        except kclient.TokenError as exc:
            self._write_in_new_cursor(name, lambda ev: {
                'state': 'failed', 'failure_reason': f'token {exc.kind}',
                'token_requests': budget.token_requests,
                'attempt_log': ev._log({'step': 'token', 'outcome': exc.kind})})
            _logger.error('Kount token request failed (%s); payment refused without fallback',
                          exc.kind)
            return ScreeningResult(action='unavailable', attempt_id=name,
                                   message=CUSTOMER_MESSAGES['unavailable'])
        # 2. Persist that the write may be in flight before sending it.
        self._write_in_new_cursor(name, lambda ev: {'state': 'sending',
                                                    'sent_at': fields.Datetime.now()})
        outcome = api_client.evaluate_order(payload, budget, risk_inquiry=True)
        # 3. Persist the outcome.
        return self._apply_outcome(name, outcome, budget, cfg)

    def _apply_outcome(self, name, outcome, budget, cfg):
        kind = outcome['outcome']
        entry = {'step': 'evaluate', 'outcome': kind, 'reason': outcome.get('reason'),
                 'status': outcome.get('status'), 'correlation_id': outcome.get('correlation_id'),
                 'token_requests': budget.token_requests, 'api_requests': budget.api_requests}
        common = {'token_requests': budget.token_requests, 'api_requests': budget.api_requests,
                  'attempt_count': budget.api_requests,
                  'correlation_id': outcome.get('correlation_id'),
                  'kount_order_id': outcome.get('kount_order_id'),
                  'kount_transaction_id': outcome.get('kount_transaction_id'),
                  'kount_device_id': outcome.get('device_id')}
        if kind == 'decided':
            decision = outcome['decision']

            def vals(ev):
                return {**common, 'state': 'decided', 'decision': decision,
                        'decision_source': 'kount', 'decided_at': fields.Datetime.now(),
                        'review_state': 'open' if decision == 'REVIEW' else 'none',
                        'attempt_log': ev._log(entry)}
            return self._write_in_new_cursor(name, vals)
        if kind in ('unsent', 'rejected'):
            # Definitive Evaluate Order failure with no unresolved write: configured fallback.
            reason = ('request not sent: ' if kind == 'unsent' else 'rejected: ') + \
                (outcome.get('reason') or '')

            def vals(ev):
                return {**common, 'state': 'decided', 'decision': cfg.fallback_decision,
                        'decision_source': 'fallback', 'fallback_reason': reason[:200],
                        'decided_at': fields.Datetime.now(), 'review_state': 'none',
                        'attempt_log': ev._log({**entry, 'fallback': cfg.fallback_decision})}
            _logger.error('Kount evaluation failed definitively (%s); applying fallback %s',
                          reason, cfg.fallback_decision)
            return self._write_in_new_cursor(name, vals)
        if kind == 'token_failed':
            self._write_in_new_cursor(name, lambda ev: {
                **common, 'state': 'failed', 'failure_reason': outcome.get('reason', '')[:200],
                'attempt_log': ev._log(entry)})
            return ScreeningResult(action='unavailable', attempt_id=name,
                                   message=CUSTOMER_MESSAGES['unavailable'])
        # unknown: the provider may have accepted the order. Hold; never replay or fall back.
        self._write_in_new_cursor(name, lambda ev: {
            **common, 'state': 'unknown', 'failure_reason': (outcome.get('reason') or '')[:200],
            'attempt_log': ev._log(entry)})
        _logger.error('Kount evaluation outcome unknown for attempt %s: %s', name,
                      outcome.get('reason'))
        return ScreeningResult(action='held', attempt_id=name, message=CUSTOMER_MESSAGES['held'])

    # ------------------------------------------------------------------------------------------
    # Fulfillment gate
    # ------------------------------------------------------------------------------------------

    def _block_reason(self):
        """Why this attempt blocks delivery of its order, or False."""
        self.ensure_one()
        if self.state in UNRESOLVED_STATES:
            return _("Kount screening outcome is unresolved (attempt %s).", self.name)
        if self.bypass_detected:
            return _("A payment progressed although Kount screening did not allow it.")
        if self.review_state == 'conflict':
            return _("Conflicting Kount reviewer decisions require investigation.")
        tx = self._payment_tx()
        if self.state != 'decided' or not tx or tx.state not in ('authorized', 'done'):
            return False
        if self.decision == 'DECLINE' or self.reviewer_decision == 'DECLINE':
            return _("Kount declined this order.")
        if self.decision == 'REVIEW':
            if self.reviewer_decision != 'APPROVE':
                return _("Kount review is open.")
            if tx.state != 'done' or self.capture_state != 'captured':
                return _("Waiting for confirmed capture of the reviewed payment.")
        return False

    # ------------------------------------------------------------------------------------------
    # REVIEW capture and reviewer decisions
    # ------------------------------------------------------------------------------------------

    def _request_review_capture(self):
        for ev in self.filtered(lambda e: e.decision == 'REVIEW' and e.capture_state == 'none'):
            ev.capture_state = 'requested'
        self.env.ref('sale_kount.cron_kount_recovery')._trigger()

    def _apply_reviewer_decision(self, event, decision):
        """Apply a verified reviewer decision. The caller holds a row lock on this evaluation."""
        self.ensure_one()
        if self.reviewer_decision:
            if self.reviewer_decision == decision:
                return 'duplicate'
            # Opposing verified final decisions: keep the first, record both, escalate, block.
            self.write({'review_state': 'conflict',
                        'conflict_event_ids': [(4, event.id)]})
            self._escalate(_("Conflicting Kount reviewer decisions (%(first)s then %(second)s).",
                             first=self.reviewer_decision, second=decision))
            self.sale_order_id._kount_check_completed_deliveries()
            return 'conflict'
        vals = {'reviewer_decision': decision, 'reviewer_event_id': event.id,
                'reviewer_decided_at': fields.Datetime.now()}
        if decision == 'APPROVE':
            vals['review_state'] = 'approved' if self.review_state != 'conflict' else 'conflict'
            self.write(vals)
            self.sale_order_id.message_post(body=_(
                "Kount reviewer approved the order. Delivery is released once the payment "
                "capture is confirmed."))
        else:
            vals['review_state'] = 'declined'
            vals['refund_state'] = 'requested'
            self.write(vals)
            self.sale_order_id.message_post(body=_(
                "Kount reviewer declined the order. The payment will be refunded (or the "
                "authorization voided) through the payment provider; delivery stays blocked."))
            self.sale_order_id._kount_check_completed_deliveries()
            self.env.ref('sale_kount.cron_kount_recovery')._trigger()
        return 'applied'

    def _run_capture(self):
        """Capture a REVIEW payment once. Claim and outcome are committed around the provider call."""
        self.ensure_one()
        tx = self._payment_tx()
        if not tx:
            return
        if self.reviewer_decision == 'DECLINE' and tx.state == 'authorized':
            self.write({'capture_state': 'none'})  # declined first: void instead of capturing
            return
        existing = tx.child_transaction_ids.filtered(
            lambda c: c.operation == tx.operation and c.state in ('draft', 'pending', 'done'))
        if tx.state == 'done':
            self.write({'capture_state': 'captured', 'capture_reference': tx.reference})
            return
        if tx.state != 'authorized':
            self.write({'capture_state': 'failed'})
            self._escalate(_("REVIEW payment %s is not authorized; capture impossible.",
                             tx.reference))
            return
        if existing:
            self.write({'capture_state': 'pending', 'capture_reference': existing[:1].reference})
            return
        self.write({'capture_state': 'sending'})
        commit(self.env.cr)
        child = tx.sudo().with_context(payment_backend_action=True)._capture()
        state = child.state if child else tx.state
        if tx.state == 'done' or state == 'done':
            self.write({'capture_state': 'captured', 'capture_reference': child.reference or tx.reference})
            self.sale_order_id.message_post(body=_("REVIEW payment captured; delivery stays blocked "
                                                   "until a Kount reviewer approves."))
        elif state == 'error':
            self.write({'capture_state': 'failed', 'capture_reference': child.reference})
            self._escalate(_("Capture of REVIEW payment %s failed.", tx.reference))
        else:
            self.write({'capture_state': 'pending', 'capture_reference': child.reference})
        commit(self.env.cr)

    def _run_refund(self):
        """Refund (or void) a reviewer-declined payment exactly once."""
        self.ensure_one()
        tx = self._payment_tx()
        if not tx:
            self.write({'refund_state': 'failed'})
            self._escalate(_("No payment found to refund for attempt %s.", self.name))
            return
        refunds = tx.child_transaction_ids.filtered(
            lambda c: c.operation == 'refund' and c.state != 'error')
        if refunds:
            self.write({'refund_state': 'pending', 'refund_reference': refunds[:1].reference})
            self._sync_refund()
            return
        if tx.state == 'authorized':
            self.write({'refund_state': 'sending'})
            commit(self.env.cr)
            tx.sudo().with_context(payment_backend_action=True)._void()
            if tx.state == 'cancel':
                self.write({'refund_state': 'voided', 'refund_reference': tx.reference})
            else:
                self.write({'refund_state': 'pending', 'refund_reference': tx.reference})
            commit(self.env.cr)
            return
        if tx.state in ('draft', 'pending'):
            return  # payment not settled yet: keep the request and retry on the next run
        if tx.state in ('error', 'cancel'):
            self.write({'refund_state': 'not_needed', 'refund_reference': tx.reference})
            return
        if tx.state != 'done':
            self.write({'refund_state': 'failed'})
            self._escalate(_("Reviewer-declined payment %s is neither authorized nor captured.",
                             tx.reference))
            return
        self.write({'refund_state': 'sending'})
        commit(self.env.cr)
        refund = tx.sudo().with_context(payment_backend_action=True)._refund()
        self.write({'refund_state': 'pending', 'refund_reference': refund.reference})
        self._sync_refund()
        commit(self.env.cr)

    def _sync_refund(self):
        """Derive refund progress from the provider-confirmed state of the correlated refund."""
        for ev in self.filtered(lambda e: e.refund_state in ('pending', 'sending')
                                and e.refund_reference):
            tx = ev._payment_tx()
            if ev.refund_reference == tx.reference:  # void of an authorization
                if tx.state == 'cancel':
                    ev.refund_state = 'voided'
                continue
            refund = self.env['payment.transaction'].sudo().search(
                [('reference', '=', ev.refund_reference), ('source_transaction_id', '=', tx.id),
                 ('operation', '=', 'refund')], limit=1)
            if refund.state == 'done':
                ev.refund_state = 'refunded'
                ev.sale_order_id.message_post(body=_("Refund %s confirmed by the payment provider.",
                                                     refund.reference))
            elif refund.state in ('error', 'cancel'):
                ev.refund_state = 'failed'
                ev._escalate(_("Refund %s failed; the reviewer decline is unresolved.",
                               refund.reference))

    # ------------------------------------------------------------------------------------------
    # Recovery job
    # ------------------------------------------------------------------------------------------

    @api.model
    def _cron_recover(self):
        now = fields.Datetime.now()
        Eval = self.sudo()
        # 1. Crash recovery: intent saved but never sent -> not sent; sent without saved outcome
        #    -> unknown (the provider may have accepted it).
        for ev in Eval.search([('state', '=', 'pending'), ('create_date', '<', now - STALE_AFTER)]):
            ev.write({'state': 'failed', 'failure_reason': 'interrupted before sending',
                      'attempt_log': ev._log({'step': 'recovery', 'outcome': 'not_sent'})})
        for ev in Eval.search([('state', '=', 'sending'), ('sent_at', '<', now - STALE_AFTER)]):
            ev.write({'state': 'unknown', 'failure_reason': 'interrupted after sending',
                      'attempt_log': ev._log({'step': 'recovery', 'outcome': 'unknown'})})
        commit(self.env.cr)
        # 2. Reconcile unknown outcomes.
        for ev in Eval.search([('state', '=', 'unknown')]):
            try:
                ev._reconcile()
                commit(self.env.cr)
            except Exception:
                rollback(self.env.cr)
                _logger.exception('Kount reconciliation failed for %s', ev.name)
        # 3. REVIEW captures, reviewer-decline refunds, refund confirmation.
        for ev in Eval.search([('capture_state', '=', 'requested')]):
            try:
                ev._run_capture()
            except Exception:
                rollback(self.env.cr)
                _logger.exception('Kount REVIEW capture failed for %s', ev.name)
        for ev in Eval.search([('capture_state', '=', 'pending')]):
            tx = ev._payment_tx()
            if tx.state == 'done':
                ev.capture_state = 'captured'
        for ev in Eval.search([('capture_state', '=', 'sending'), ('write_date', '<', now - STALE_AFTER)]):
            ev._settle_interrupted_capture()
        for ev in Eval.search([('refund_state', '=', 'requested')]):
            try:
                ev._run_refund()
            except Exception:
                rollback(self.env.cr)
                _logger.exception('Kount reviewer refund failed for %s', ev.name)
        Eval.search([('refund_state', '=', 'pending')])._sync_refund()
        for ev in Eval.search([('refund_state', '=', 'sending'), ('write_date', '<', now - STALE_AFTER)]):
            ev._settle_interrupted_refund()
        commit(self.env.cr)
        # 4. Deferred webhook events (early callbacks) and failed processing.
        self.env['kount.webhook.event'].sudo()._cron_process_deferred()

    def _settle_interrupted_capture(self):
        tx = self._payment_tx()
        child = tx.child_transaction_ids.filtered(lambda c: c.operation == tx.operation)[:1]
        if tx.state == 'done':
            self.capture_state = 'captured'
        elif child:
            self.write({'capture_state': 'pending', 'capture_reference': child.reference})
        else:
            self.capture_state = 'unknown'
            self._escalate(_("REVIEW capture for %s was interrupted; verify with the provider.",
                             tx.reference))

    def _settle_interrupted_refund(self):
        tx = self._payment_tx()
        refund = tx.child_transaction_ids.filtered(lambda c: c.operation == 'refund')[:1]
        if refund:
            self.write({'refund_state': 'pending', 'refund_reference': refund.reference})
            self._sync_refund()
        elif tx.state == 'cancel':
            self.write({'refund_state': 'voided', 'refund_reference': tx.reference})
        else:
            self.refund_state = 'unknown'
            self._escalate(_("Refund for %s was interrupted; verify with the provider before "
                             "acting.", tx.reference))

    def _reconcile(self):
        """Resolve an unknown outcome by a correlated read of a known Kount order ID."""
        self.ensure_one()
        if not self.kount_order_id:
            if not self.escalated:
                self._escalate(_("Kount evaluation outcome unknown and no Kount order ID was "
                                 "returned. Check the Kount portal for merchant order %s, then "
                                 "reconcile or close the attempt.", self.merchant_order_id))
            return
        try:
            cfg = self._config()
        except KountConfigError:
            return
        budget = kclient.Budget(cfg.deadline)
        result = kclient.KountClient(cfg).get_order(self.kount_order_id, budget)
        entry = {'step': 'reconcile', 'outcome': result['outcome'], 'reason': result.get('reason')}
        if result['outcome'] != 'ok':
            self.write({'attempt_log': self._log(entry)})
            if result['outcome'] == 'not_found':
                self._escalate(_("Kount order %s was not found during reconciliation.",
                                 self.kount_order_id))
            return
        order = (result['body'] or {}).get('order') or {}
        transactions = order.get('transactions') if isinstance(order.get('transactions'), list) else []
        same_attempt = (order.get('orderId') == self.kount_order_id
                        and order.get('merchantOrderId') == self.merchant_order_id
                        and any(isinstance(t, dict) and t.get('merchantTransactionId') == self.name
                                for t in transactions))
        decision, problem = kclient.extract_decision(order)
        if not same_attempt or problem:
            self.write({'attempt_log': self._log({**entry, 'outcome': 'mismatch_or_no_decision',
                                                  'reason': problem or 'attempt mismatch'})})
            self._escalate(_("Kount order %s could not be matched to attempt %s with a usable "
                             "decision; the order stays on hold.", self.kount_order_id, self.name))
            return
        kount_tx = next((t.get('transactionId') for t in transactions
                         if isinstance(t, dict) and t.get('merchantTransactionId') == self.name), None)
        self.write({
            'state': 'decided', 'decision': decision, 'decision_source': 'reconciliation',
            'decided_at': fields.Datetime.now(), 'kount_transaction_id': kount_tx or self.kount_transaction_id,
            'review_state': 'none', 'kount_device_id': kclient.extract_device_id(order),
            'attempt_log': self._log({**entry, 'outcome': 'reconciled', 'decision': decision}),
        })
        self.sale_order_id.message_post(body=_(
            "Kount outcome reconciled for attempt %(attempt)s: %(decision)s. No payment was taken "
            "for that attempt; the customer may pay again.", attempt=self.name, decision=decision))

    # ------------------------------------------------------------------------------------------
    # Operator actions
    # ------------------------------------------------------------------------------------------

    def action_reconcile_now(self):
        self.ensure_one()
        if self.state != 'unknown':
            raise UserError(_("Only attempts with an unknown outcome can be reconciled."))
        self._reconcile()

    def action_reconcile_operator_order_id(self):
        """Record a Kount order ID found by an operator, then reconcile with a correlated read.

        The read must match this attempt (merchantOrderId and merchantTransactionId) before the
        decision is accepted."""
        self.ensure_one()
        order_id = (self.operator_kount_order_id or '').strip()
        if self.state != 'unknown' or self.kount_order_id or not order_id:
            raise UserError(_("Enter a Kount order ID for an unknown attempt that has none."))
        self.kount_order_id = order_id
        self._reconcile()

    def action_close_attempt(self):
        """Operator confirms the attempt left no Kount order requiring action; releases the hold."""
        for ev in self:
            if ev.state not in UNRESOLVED_STATES:
                raise UserError(_("Only unresolved attempts can be closed."))
            ev.write({'state': 'abandoned',
                      'attempt_log': ev._log({'step': 'operator', 'outcome': 'closed',
                                              'user': self.env.user.login})})
            ev.sale_order_id.message_post(body=_("Unresolved Kount attempt %s closed by %s.",
                                                 ev.name, self.env.user.name))
