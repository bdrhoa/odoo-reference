import logging

from odoo import _, fields, models
from odoo.http import request

from ..services.config import raw_values, stored_values, parse_value

_logger = logging.getLogger(__name__)

SCREENED_OPERATIONS = ('online_redirect', 'online_direct', 'online_token')


def _kount_enabled(website):
    """Whether screening is switched on, even when the rest of the configuration is invalid."""
    value, _source = raw_values(stored_values(website))['KOUNT_ENABLED']
    try:
        return parse_value('KOUNT_ENABLED', value)
    except ValueError:
        return True  # an unparseable switch fails closed


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    kount_attempt_id = fields.Char('Kount Attempt', readonly=True, copy=False, index=True)
    kount_screen_action = fields.Selection([
        ('allow', 'Allowed'), ('decline', 'Declined'), ('held', 'Held'),
        ('unavailable', 'Screening unavailable')], readonly=True, copy=False)

    # --- eligibility ---------------------------------------------------------------------------

    def _kount_screenable(self):
        self.ensure_one()
        return (
            self.operation in SCREENED_OPERATIONS
            and not self.source_transaction_id
            and self.amount > 0
            and len(self.sale_order_ids) == 1
            and _kount_enabled(self._kount_website())
        )

    def _kount_website(self):
        """The website whose Kount configuration screens this payment."""
        self.ensure_one()
        order = self.sale_order_ids[:1]
        return order.website_id or self.env['website'].get_current_website()

    def _kount_request_context(self):
        if not request:
            return {}
        session = request.session
        return {
            'device_session_id': session.get('kount_ddc_session_id'),
            'ddc_collected': session.get('kount_ddc_collected_sid') == session.get('kount_ddc_session_id')
            and bool(session.get('kount_ddc_session_id')),
            'user_ip': request.httprequest.remote_addr,
        }

    # --- screening before authorization --------------------------------------------------------

    def _kount_screen_before_authorization(self):
        """Screen once. Returns True when the provider may be asked to authorize this payment."""
        self.ensure_one()
        if self.kount_screen_action:
            return self.kount_screen_action == 'allow'
        if self.state != 'draft' or not self._kount_screenable():
            return True
        result = self.env['kount.evaluation'].sudo()._screen_transaction(
            self, self.sale_order_ids, self._kount_website(), **self._kount_request_context())
        self.sudo().write({'kount_attempt_id': result.get('attempt_id') or False,
                           'kount_screen_action': result.action})
        if result.action == 'allow':
            return True
        self.sudo().with_context(kount_screening_refusal=True)._set_error(result['message'])
        self.sale_order_ids.sudo().message_post(body=_(
            "Payment %(ref)s was not sent to the payment provider: Kount screening result "
            "%(action)s.", ref=self.reference, action=result.action))
        return False

    def _get_processing_values(self):
        if not self._kount_screen_before_authorization():
            # Do not call the provider (no redirect form, no provider-side intent creation).
            return {
                'provider_id': self.provider_id.id,
                'provider_code': self.provider_code,
                'reference': self.reference,
                'amount': self.amount,
                'currency_id': self.currency_id.id,
                'partner_id': self.partner_id.id,
                'should_tokenize': False,
                'state': self.state,
                'state_message': self.state_message,
            }
        return super()._get_processing_values()

    def _charge_with_token(self):
        if not self._kount_screen_before_authorization():
            return None
        return super()._charge_with_token()

    # --- state changes: lifecycle reporting and bypass detection -------------------------------

    def _update_state(self, allowed_states, target_state, state_message):
        previous = {tx.id: tx.state for tx in self}
        processed = super()._update_state(allowed_states, target_state, state_message)
        if not self.env.context.get('kount_screening_refusal'):
            for tx in processed:
                tx._kount_after_state_change(previous.get(tx.id), target_state)
        return processed

    def _kount_after_state_change(self, before, after):
        self.ensure_one()
        Report = self.env['kount.report'].sudo()
        parent = self.source_transaction_id
        if parent:
            attempt = parent.kount_attempt_id
            if not attempt:
                return
            if self.operation == 'refund':
                status = {'pending': 'SENT_FOR_REFUND', 'done': 'REFUNDED',
                          'error': 'REFUND_FAILED', 'cancel': 'REFUND_FAILED'}.get(after)
                if status:
                    Report._enqueue(attempt, status, self.reference, tx_state=after,
                                    amount=self.amount, currency=self.currency_id)
            elif after == 'done':
                Report._enqueue(attempt, 'CAPTURED', self.reference, tx_state=after,
                                amount=self.amount, currency=self.currency_id,
                                dedupe_suffix='capture')
            elif after == 'cancel':
                Report._enqueue(attempt, 'CANCELED', self.reference, tx_state=after,
                                amount=self.amount, currency=self.currency_id,
                                dedupe_suffix='void')
            return
        if not self.kount_attempt_id:
            return
        if self.kount_screen_action != 'allow' and after in ('pending', 'authorized', 'done'):
            self._kount_flag_bypass()
            return
        if after == 'pending':
            Report._enqueue(self.kount_attempt_id, 'PENDING', self.reference, tx_state=after)
        elif after == 'authorized':
            Report._enqueue(self.kount_attempt_id, 'AUTHORIZED', self.reference, tx_state=after)
        elif after == 'done':
            if before == 'authorized':
                Report._enqueue(self.kount_attempt_id, 'CAPTURED', self.reference, tx_state='done',
                                amount=self.amount, currency=self.currency_id,
                                dedupe_suffix='capture')
            else:
                Report._enqueue(self.kount_attempt_id, 'CAPTURED', self.reference,
                                tx_state='done_direct', amount=self.amount,
                                currency=self.currency_id, dedupe_suffix='capture')
        elif after == 'error':
            Report._enqueue(self.kount_attempt_id, 'ERROR', self.reference, tx_state=after)
        elif after == 'cancel':
            voided = self.amount if before == 'authorized' else None
            Report._enqueue(self.kount_attempt_id, 'CANCELED', self.reference, tx_state=after,
                            amount=voided, currency=self.currency_id, dedupe_suffix='void')

    def _kount_flag_bypass(self):
        evaluation = self.env['kount.evaluation'].sudo().search(
            [('name', '=', self.kount_attempt_id)], limit=1)
        _logger.error('Payment %s progressed although Kount screening returned %s',
                      self.reference, self.kount_screen_action)
        if evaluation:
            evaluation.bypass_detected = True
            evaluation._escalate(_("Payment %s progressed although Kount screening did not "
                                   "allow it.", self.reference))
        else:
            for order in self.sale_order_ids:
                order._kount_schedule_activity(_("Payment %s progressed although Kount screening "
                                                 "did not allow it.", self.reference))

    # --- post-processing: REVIEW payments are always captured ----------------------------------

    def _post_process(self):
        super()._post_process()
        review = self.filtered(lambda tx: tx.kount_attempt_id and not tx.source_transaction_id
                               and tx.state in ('authorized', 'done')
                               and tx.kount_screen_action == 'allow')
        if review:
            evaluations = self.env['kount.evaluation'].sudo().search(
                [('name', 'in', review.mapped('kount_attempt_id')), ('decision', '=', 'REVIEW'),
                 ('decision_source', '!=', 'fallback')])
            if evaluations:
                evaluations._request_review_capture()


