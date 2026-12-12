import logging
from datetime import timedelta

import psycopg2

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services import client as kclient
from ..services import mapping
from ..services.config import KountConfigError
from .kount_evaluation import commit, rollback

_logger = logging.getLogger(__name__)

MAX_UNSENT_ATTEMPTS = 8
OPEN_STATES = ('pending', 'sending', 'unknown', 'rejected', 'escalated')


class KountReport(models.Model):
    """Durable queue of payment lifecycle updates reported to Kount (Update Order PATCH).

    Rows are written in the same database transaction as the payment state change that causes
    them, so an update is never lost when the provider callback is acknowledged. Payment effects
    are never repeated while reporting is recovered.
    """
    _name = 'kount.report'
    _description = 'Kount Lifecycle Report'
    _order = 'id'

    attempt_id = fields.Char(required=True, index=True, readonly=True)
    evaluation_id = fields.Many2one('kount.evaluation', readonly=True, index=True, ondelete='set null')
    sale_order_id = fields.Many2one(related='evaluation_id.sale_order_id')
    transaction_reference = fields.Char(readonly=True)
    status = fields.Selection([
        ('PENDING', 'Pending'), ('AUTHORIZED', 'Authorized'), ('CAPTURED', 'Captured'),
        ('ERROR', 'Error'), ('CANCELED', 'Canceled'), ('SENT_FOR_REFUND', 'Sent for refund'),
        ('REFUNDED', 'Refunded'), ('REFUND_FAILED', 'Refund failed')], required=True, readonly=True)
    tx_state = fields.Char(readonly=True, help='Odoo transaction state that triggered the report.')
    amount = fields.Float(readonly=True)
    currency_id = fields.Many2one('res.currency', readonly=True)
    dedupe_key = fields.Char(required=True, readonly=True)
    state = fields.Selection([
        ('pending', 'Pending'), ('sending', 'Sending'), ('confirmed', 'Confirmed'),
        ('rejected', 'Rejected'), ('unknown', 'Unknown'), ('escalated', 'Escalated'),
        ('skipped', 'Not applicable')], default='pending', required=True, index=True, readonly=True)
    attempts = fields.Integer(readonly=True)
    next_attempt_at = fields.Datetime(default=fields.Datetime.now, readonly=True, index=True)
    last_error = fields.Char(readonly=True)
    confirmed_at = fields.Datetime(readonly=True)

    _dedupe_unique = models.Constraint('UNIQUE(dedupe_key)', 'Duplicate Kount report.')

    @api.model
    def _enqueue(self, attempt_id, status, reference, *, tx_state=None, amount=None, currency=None,
                 dedupe_suffix=''):
        key = f'{attempt_id}:{status}:{dedupe_suffix or reference}'
        if self.sudo().search_count([('dedupe_key', '=', key)]):
            return self.browse()
        try:
            with self.env.cr.savepoint():
                report = self.sudo().create({
                    'attempt_id': attempt_id, 'status': status, 'transaction_reference': reference,
                    'tx_state': tx_state, 'amount': amount, 'currency_id': currency.id if currency else False,
                    'dedupe_key': key,
                })
        except psycopg2.IntegrityError:
            return self.browse()
        cron = self.env.ref('sale_kount.cron_kount_reporting', raise_if_not_found=False)
        if cron:
            cron._trigger()
        return report

    def _payload(self, evaluation):
        self.ensure_one()
        if self.status in ('AUTHORIZED', 'ERROR', 'PENDING') or (
                self.status == 'CAPTURED' and self.tx_state == 'done_direct'):
            state = {'AUTHORIZED': 'authorized', 'ERROR': 'error', 'PENDING': 'pending',
                     'CAPTURED': 'done'}[self.status]
            return mapping.authorization_update(evaluation.kount_transaction_id, state,
                                                evaluation.merchant_order_id)
        kwargs = {'currency': self.currency_id}
        if self.status == 'CANCELED' and self.amount:
            kwargs['voided'] = self.amount
        if self.status == 'REFUNDED':
            kwargs['refunded'] = self.amount
        return mapping.status_update(evaluation.kount_transaction_id, self.status,
                                     evaluation.merchant_order_id, **kwargs)

    @api.model
    def _cron_send(self, limit=200):
        now = fields.Datetime.now()
        Report = self.sudo()
        for stale in Report.search([('state', '=', 'sending'),
                                    ('write_date', '<', now - timedelta(minutes=5))]):
            stale.write({'state': 'unknown', 'last_error': 'interrupted while sending'})
            stale._escalate_report()
        commit(self.env.cr)
        configs = {}
        blocked_attempts = set()
        for report in Report.search([('state', 'in', OPEN_STATES)], order='id', limit=limit):
            if report.state != 'pending' or (report.next_attempt_at or now) > now:
                blocked_attempts.add(report.attempt_id)  # keep per-order ordering
                continue
            if report.attempt_id in blocked_attempts:
                continue
            try:
                outcome = report._send_one(configs)
            except Exception:
                rollback(self.env.cr)
                _logger.exception('Kount report %s failed unexpectedly', report.id)
                outcome = 'error'
            if outcome != 'confirmed' and outcome != 'skipped':
                blocked_attempts.add(report.attempt_id)
            commit(self.env.cr)

    def _send_one(self, configs):
        self.ensure_one()
        evaluation = self.evaluation_id or self.env['kount.evaluation'].sudo().search(
            [('name', '=', self.attempt_id)], limit=1)
        if not evaluation:
            if fields.Datetime.now() - self.create_date > timedelta(hours=1):
                self.write({'state': 'escalated', 'last_error': 'evaluation not found'})
            return 'waiting'
        self.evaluation_id = evaluation
        if evaluation.decision_source == 'fallback' or not evaluation.kount_order_id:
            self.write({'state': 'skipped', 'last_error': 'no Kount order for this attempt'})
            return 'skipped'
        if not evaluation.kount_transaction_id:
            self.write({'state': 'rejected',
                        'last_error': 'Kount transactionId missing from the evaluation response'})
            self._escalate_report()
            return 'rejected'
        key = evaluation.website_id.id
        if key not in configs:
            try:
                configs[key] = evaluation._config()
            except KountConfigError as exc:
                _logger.error('Kount reporting paused for %s: invalid configuration (%s)',
                              evaluation.website_id.name, exc)
                configs[key] = None
        cfg = configs[key]
        if cfg is None:
            return 'waiting'
        payload = self._payload(evaluation)
        self.write({'state': 'sending', 'attempts': self.attempts + 1})
        commit(self.env.cr)
        result = kclient.KountClient(cfg).update_order(
            evaluation.kount_order_id, payload, kclient.Budget(cfg.deadline))
        outcome = result['outcome']
        if outcome == 'confirmed':
            self.write({'state': 'confirmed', 'confirmed_at': fields.Datetime.now(),
                        'last_error': False})
        elif outcome == 'unsent':
            if self.attempts >= MAX_UNSENT_ATTEMPTS:
                self.write({'state': 'escalated', 'last_error': result.get('reason')})
                self._escalate_report()
            else:
                delay = min(2 ** self.attempts, 240)
                self.write({'state': 'pending', 'last_error': result.get('reason'),
                            'next_attempt_at': fields.Datetime.now() + timedelta(minutes=delay)})
        elif outcome == 'rejected':
            self.write({'state': 'rejected', 'last_error': result.get('reason')})
            self._escalate_report()
        else:  # unknown: may have been applied; do not replay automatically
            self.write({'state': 'unknown', 'last_error': result.get('reason')})
            self._escalate_report()
        return outcome

    def _escalate_report(self):
        for report in self.filtered('evaluation_id'):
            report.evaluation_id.sale_order_id._kount_schedule_activity(_(
                "Kount lifecycle update %(status)s for %(ref)s needs attention (%(state)s).",
                status=report.status, ref=report.transaction_reference, state=report.state))

    def action_requeue(self):
        """Operator confirmed (e.g. in the Kount portal) that resending is correct."""
        for report in self:
            if report.state not in ('unknown', 'rejected', 'escalated'):
                raise UserError(_("Only unknown, rejected or escalated reports can be requeued."))
            report.write({'state': 'pending', 'next_attempt_at': fields.Datetime.now(),
                          'last_error': _('requeued by %s', self.env.user.login)})
        self.env.ref('sale_kount.cron_kount_reporting')._trigger()
