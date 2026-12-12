import json
import logging
from datetime import timedelta

import psycopg2

from odoo import api, fields, models

from .kount_evaluation import commit, rollback

_logger = logging.getLogger(__name__)

DECISION_EVENT_TYPES = ('Order.StatusChange', 'Order.Update')
DECISION_FIELDS = ('status', 'decision', 'riskInquiry.decision')
DEFER_LIMIT = timedelta(days=3)


class KountWebhookEvent(models.Model):
    """Verified Kount webhook deliveries, stored before processing (summary only, no raw body)."""
    _name = 'kount.webhook.event'
    _description = 'Kount Webhook Event'
    _order = 'id desc'
    _rec_name = 'event_key'

    event_key = fields.Char(required=True, readonly=True, index=True,
                            help='Event id from the payload, or a hash of timestamp and body.')
    event_type = fields.Char(readonly=True)
    kount_order_id = fields.Char(readonly=True, index=True)
    merchant_order_id = fields.Char(readonly=True)
    field_name = fields.Char(readonly=True)
    old_value = fields.Char(readonly=True)
    new_value = fields.Char(readonly=True)
    event_timestamp = fields.Char(readonly=True)
    body_sha256 = fields.Char(readonly=True)
    key_fingerprint = fields.Char(readonly=True)
    signature_verified = fields.Boolean(readonly=True)
    deliveries = fields.Integer(default=1, readonly=True)
    state = fields.Selection([
        ('received', 'Received'), ('applied', 'Applied'), ('duplicate', 'Duplicate'),
        ('conflict', 'Conflict recorded'), ('deferred', 'Deferred (order not ready)'),
        ('ignored', 'Ignored'), ('unknown_order', 'Unknown order'), ('failed', 'Processing failed'),
        ('test_ping', 'Test ping')], default='received', required=True, readonly=True, index=True)
    detail = fields.Char(readonly=True)
    evaluation_id = fields.Many2one('kount.evaluation', readonly=True, index=True)
    website_id = fields.Many2one('website', readonly=True, index=True,
                                 help='Website whose webhook public key verified this event.')

    _event_unique = models.Constraint('UNIQUE(event_key)', 'Duplicate webhook event.')

    @api.model
    def _record(self, vals):
        """Insert the event or count a redelivery. Returns (event, is_new)."""
        existing = self.sudo().search([('event_key', '=', vals['event_key'])], limit=1)
        if existing:
            existing.deliveries += 1
            return existing, False
        try:
            with self.env.cr.savepoint():
                return self.sudo().create(vals), True
        except psycopg2.IntegrityError:
            existing = self.sudo().search([('event_key', '=', vals['event_key'])], limit=1)
            existing.deliveries += 1
            return existing, False

    def _decision(self):
        self.ensure_one()
        if self.event_type not in DECISION_EVENT_TYPES or self.field_name not in DECISION_FIELDS:
            return None
        value = (self.new_value or '').upper()
        return value if value in ('APPROVE', 'DECLINE') else None

    def _process(self):
        """Apply a verified event. Serialized per evaluation with a row lock."""
        self.ensure_one()
        decision = self._decision()
        if not decision:
            self.write({'state': 'ignored', 'detail': 'not a reviewer approve/decline event'})
            return self.state
        if not self.kount_order_id:
            self.write({'state': 'ignored', 'detail': 'missing kountOrderId'})
            return self.state
        Eval = self.env['kount.evaluation'].sudo()
        evaluation = Eval.search([('kount_order_id', '=', self.kount_order_id)], limit=1)
        if not evaluation:
            # Early callback: our response may not be saved yet. Keep it for the recovery job.
            self.write({'state': 'deferred', 'detail': 'no evaluation with this Kount order ID yet'})
            return self.state
        self.env.cr.execute('SELECT id FROM kount_evaluation WHERE id = %s FOR UPDATE',
                            [evaluation.id])
        evaluation.invalidate_recordset()
        if evaluation.state != 'decided':
            self.write({'state': 'deferred', 'evaluation_id': evaluation.id,
                        'detail': 'evaluation outcome not resolved yet'})
            return self.state
        if self.website_id and evaluation.website_id and evaluation.website_id != self.website_id:
            self.write({'state': 'ignored', 'evaluation_id': evaluation.id,
                        'detail': 'signed with another website key than the evaluated order'})
            evaluation._escalate('Kount event %s was verified for website %s but the order was '
                                 'screened for %s.' % (self.event_key, self.website_id.name,
                                                       evaluation.website_id.name))
            return self.state
        if evaluation.merchant_order_id and self.merchant_order_id and \
                evaluation.merchant_order_id != self.merchant_order_id:
            self.write({'state': 'ignored', 'evaluation_id': evaluation.id,
                        'detail': 'merchantOrderId does not match the evaluation'})
            evaluation._escalate('Kount event %s has a mismatched merchantOrderId.' % self.event_key)
            return self.state
        outcome = evaluation._apply_reviewer_decision(self, decision)
        self.write({'state': {'applied': 'applied', 'duplicate': 'duplicate',
                              'conflict': 'conflict'}[outcome],
                    'evaluation_id': evaluation.id, 'detail': f'reviewer {decision}'})
        return self.state

    @api.model
    def _cron_process_deferred(self):
        now = fields.Datetime.now()
        for event in self.sudo().search([('state', 'in', ('deferred', 'failed'))], order='id'):
            try:
                if now - event.create_date > DEFER_LIMIT:
                    event.write({'state': 'unknown_order', 'detail': 'no matching order after retries'})
                    _logger.warning('Kount webhook event %s matched no order', event.event_key)
                else:
                    event._process()
                commit(self.env.cr)
            except Exception:
                rollback(self.env.cr)
                _logger.exception('Kount deferred event %s failed', event.event_key)

    @staticmethod
    def _summary_from_payload(payload):
        payload = payload if isinstance(payload, dict) else {}

        def text(key):
            value = payload.get(key)
            return str(value)[:200] if value is not None else False
        return {
            'event_type': text('eventType'), 'kount_order_id': text('kountOrderId') or text('orderId'),
            'merchant_order_id': text('merchantOrderId'), 'field_name': text('fieldName'),
            'old_value': text('oldValue'), 'new_value': text('newValue'),
        }

    @staticmethod
    def _payload_json(body):
        try:
            return json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            return None
