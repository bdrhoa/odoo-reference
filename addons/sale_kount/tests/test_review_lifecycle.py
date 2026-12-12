from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import KountCase
from .kount_stub import Response, order_body


@tagged('post_install', '-at_install', 'sale_kount')
class TestReviewLifecycle(KountCase):

    def review_order(self, capture_manually=True, kount_order_id='KORD000100'):
        self.provider.capture_manually = capture_manually
        self.stub.script('evaluate', Response(201, lambda r: order_body(
            r['json'], 'REVIEW', order_id=kount_order_id, tx_id='KTX000100')))
        order = self.make_order()
        tx = self.make_tx(order)
        self.screen(tx)
        self.assertEqual(tx.kount_screen_action, 'allow', 'REVIEW payments proceed to the provider')
        return order, tx, self.evaluation(tx)

    def event(self, decision, kount_order_id='KORD000100', key=None, merchant_order_id=None):
        Event = self.env['kount.webhook.event']
        event, _new = Event._record({
            'event_key': key or f'evt-{decision}-{kount_order_id}', 'event_type': 'Order.StatusChange',
            'kount_order_id': kount_order_id, 'merchant_order_id': merchant_order_id,
            'field_name': 'status', 'old_value': 'REVIEW', 'new_value': decision,
            'signature_verified': True})
        return event

    def validate_delivery(self, order):
        picking = order.picking_ids.filtered(lambda p: p.picking_type_code == 'outgoing')
        self.assertTrue(picking)
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
        return picking.button_validate()

    def test_review_capture_hold_approve_release(self):
        order, tx, ev = self.review_order()
        self.pay(tx)
        self.assertEqual(tx.state, 'authorized')
        self.assertEqual(order.state, 'sale')
        self.assertEqual(ev.capture_state, 'requested')
        self.env['kount.evaluation']._cron_recover()
        self.env.invalidate_all()
        self.assertEqual(tx.state, 'done', 'REVIEW payments are always captured')
        self.assertEqual(ev.capture_state, 'captured')
        self.assertEqual(order._kount_fulfillment_block_reason(), 'Kount review is open.')
        with self.assertRaises(UserError):
            self.validate_delivery(order)
        event = self.event('APPROVE')
        self.assertEqual(event._process(), 'applied')
        self.assertEqual(ev.review_state, 'approved')
        self.assertFalse(order._kount_fulfillment_block_reason())
        self.validate_delivery(order)
        self.assertEqual(order.picking_ids.state, 'done')

    def test_review_direct_capture_is_recorded(self):
        order, tx, ev = self.review_order(capture_manually=False)
        self.pay(tx)
        self.assertEqual(tx.state, 'done')
        self.env['kount.evaluation']._cron_recover()
        self.assertEqual(ev.capture_state, 'captured')
        self.event('APPROVE')._process()
        self.assertFalse(order._kount_fulfillment_block_reason())

    def test_approve_waits_for_capture(self):
        order, tx, ev = self.review_order()
        self.pay(tx)
        self.event('APPROVE')._process()
        self.assertIn('capture', order._kount_fulfillment_block_reason())
        self.env['kount.evaluation']._cron_recover()
        self.assertFalse(order._kount_fulfillment_block_reason())

    def test_reviewer_decline_refunds_captured_payment(self):
        order, tx, ev = self.review_order()
        self.pay(tx)
        self.env['kount.evaluation']._cron_recover()
        self.assertEqual(tx.state, 'done')
        self.event('DECLINE')._process()
        self.assertEqual(ev.refund_state, 'requested')
        self.env['kount.evaluation']._cron_recover()
        self.env.invalidate_all()
        refunds = tx.child_transaction_ids.filtered(lambda c: c.operation == 'refund')
        self.assertEqual(len(refunds), 1)
        self.assertEqual(refunds.state, 'done')
        self.assertEqual(ev.refund_state, 'refunded')
        self.assertEqual(order._kount_fulfillment_block_reason(), 'Kount declined this order.')
        # Stale or repeated callbacks and recovery runs never refund twice.
        self.event('DECLINE', key='evt-redelivered')._process()
        refunds._apply_updates({'reference': refunds.reference, 'simulated_state': 'done'})
        self.env['kount.evaluation']._cron_recover()
        self.env.invalidate_all()
        self.assertEqual(len(tx.child_transaction_ids.filtered(lambda c: c.operation == 'refund')), 1)
        statuses = self.env['kount.report'].search([('attempt_id', '=', ev.name)]).mapped('status')
        self.assertEqual(statuses.count('REFUNDED'), 1)

    def test_reviewer_decline_before_capture_voids(self):
        order, tx, ev = self.review_order()
        self.pay(tx)
        self.event('DECLINE')._process()  # arrives before the capture job runs
        self.env['kount.evaluation']._cron_recover()
        self.env.invalidate_all()
        self.assertEqual(tx.state, 'cancel')
        self.assertEqual(ev.refund_state, 'voided')
        self.assertNotEqual(ev.capture_state, 'captured')

    def test_reviewer_decline_before_payment_settles(self):
        order, tx, ev = self.review_order()
        self.event('DECLINE')._process()
        self.env['kount.evaluation']._cron_recover()
        self.assertEqual(ev.refund_state, 'requested', 'waits for the payment outcome')
        self.pay(tx)
        self.env['kount.evaluation']._cron_recover()
        self.env.invalidate_all()
        self.assertEqual(ev.refund_state, 'voided')

    def test_conflicting_reviewer_decisions(self):
        order, tx, ev = self.review_order()
        self.pay(tx)
        self.env['kount.evaluation']._cron_recover()
        self.assertEqual(self.event('APPROVE')._process(), 'applied')
        self.assertEqual(self.event('DECLINE')._process(), 'conflict')
        self.assertEqual(ev.reviewer_decision, 'APPROVE', 'first decision kept')
        self.assertEqual(ev.review_state, 'conflict')
        self.assertTrue(ev.escalated)
        self.assertEqual(ev.refund_state, 'none', 'no automatic refund on a conflict')
        self.assertIn('Conflicting', order._kount_fulfillment_block_reason())

    def test_duplicate_reviewer_decision(self):
        order, tx, ev = self.review_order()
        self.assertEqual(self.event('APPROVE')._process(), 'applied')
        self.assertEqual(self.event('APPROVE', key='evt-2')._process(), 'duplicate')

    def test_early_callback_is_deferred_then_applied(self):
        event = self.event('APPROVE', kount_order_id='KORD000200')
        self.assertEqual(event._process(), 'deferred')
        order, tx, ev = self.review_order(kount_order_id='KORD000200')
        self.pay(tx)
        self.env['kount.evaluation']._cron_recover()
        self.env.invalidate_all()
        self.assertEqual(event.state, 'applied')
        self.assertEqual(ev.review_state, 'approved')
        self.assertFalse(order._kount_fulfillment_block_reason())

    def test_mismatched_merchant_order_is_ignored(self):
        order, tx, ev = self.review_order()
        event = self.event('DECLINE', merchant_order_id='S99999')
        self.assertEqual(event._process(), 'ignored')
        self.assertFalse(ev.reviewer_decision)
        self.assertTrue(ev.escalated)

    def test_event_verified_for_another_website_is_ignored(self):
        order, tx, ev = self.review_order()
        other = self.env['website'].create({'name': 'Other Shop'})
        event = self.event('DECLINE')
        event.website_id = other
        self.assertEqual(event._process(), 'ignored')
        self.assertFalse(ev.reviewer_decision)
        self.assertTrue(ev.escalated)

    def test_late_hold_after_delivery_escalates(self):
        order, tx, ev = self.review_order()
        self.pay(tx)
        self.env['kount.evaluation']._cron_recover()
        self.event('APPROVE')._process()
        self.validate_delivery(order)
        self.event('DECLINE', key='evt-late')._process()
        summaries = order.activity_ids.mapped('summary')
        self.assertTrue(any('already completed' in s for s in summaries))
