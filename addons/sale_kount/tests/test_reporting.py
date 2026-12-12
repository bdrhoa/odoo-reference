from odoo.tests import tagged

from odoo.addons.sale_kount.services.client import TokenCache

from .common import KountCase
from .kount_stub import Response, order_body


@tagged('post_install', '-at_install', 'sale_kount')
class TestReporting(KountCase):

    def paid_order(self, capture_manually=False):
        self.provider.capture_manually = capture_manually
        order = self.make_order()
        tx = self.make_tx(order)
        self.screen(tx)
        self.pay(tx)
        return order, tx, self.evaluation(tx)

    def test_capture_is_reported(self):
        order, tx, ev = self.paid_order()
        reports = self.env['kount.report'].search([('attempt_id', '=', ev.name)])
        self.assertEqual(reports.mapped('status'), ['CAPTURED'])
        self.env['kount.report']._cron_send()
        self.assertEqual(reports.state, 'confirmed')
        call = self.stub.calls('update')[0]
        self.assertEqual(call['path'], '/commerce/v2/orders/KORD000001')
        self.assertEqual(call['json']['transactions'][0]['transactionId'], 'KTX000001')
        self.assertEqual(call['json']['transactions'][0]['transactionStatus'], 'CAPTURED')

    def test_authorization_then_capture_in_order(self):
        order, tx, ev = self.paid_order(capture_manually=True)
        tx.with_context(payment_backend_action=True)._capture()
        self.env.invalidate_all()
        self.env['kount.report']._cron_send()
        statuses = [c['json']['transactions'][0]['transactionStatus'] for c in self.stub.calls('update')]
        self.assertEqual(statuses, ['AUTHORIZED', 'CAPTURED'])

    def test_unknown_update_is_not_replayed(self):
        order, tx, ev = self.paid_order()
        self.stub.script('update', Response(503, {}))
        report = self.env['kount.report'].search([('attempt_id', '=', ev.name)])
        self.env['kount.report']._cron_send()
        self.assertEqual(report.state, 'unknown')
        self.env['kount.report']._cron_send()
        self.assertEqual(len(self.stub.calls('update')), 1)
        self.assertTrue(order.activity_ids)
        report.action_requeue()
        self.env['kount.report']._cron_send()
        self.assertEqual(report.state, 'confirmed')

    def test_unsent_update_backs_off(self):
        order, tx, ev = self.paid_order()
        TokenCache.clear()
        self.stub.script('token', Response(401, {}))
        report = self.env['kount.report'].search([('attempt_id', '=', ev.name)])
        self.env['kount.report']._cron_send()
        self.assertEqual(report.state, 'pending')
        self.assertEqual(report.attempts, 1)
        self.assertGreater(report.next_attempt_at, report.create_date)
        self.assertFalse(self.stub.calls('update'))

    def test_fallback_attempts_are_not_reported(self):
        self.stub.script('evaluate', Response(400, {}))
        order, tx, ev = self.paid_order()
        self.assertEqual(ev.decision_source, 'fallback')
        self.env['kount.report']._cron_send()
        self.assertEqual(self.env['kount.report'].search([('attempt_id', '=', ev.name)]).state, 'skipped')
        self.assertFalse(self.stub.calls('update'))
