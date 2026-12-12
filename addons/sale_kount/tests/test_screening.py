import dataclasses
import os
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged

from odoo.addons.sale_kount.services import client as kclient

from .common import KountCase
from .kount_stub import Response, order_body, unused_port_url


@tagged('post_install', '-at_install', 'sale_kount')
class TestScreening(KountCase):

    def test_disabled_changes_nothing(self):
        self.set_kount(KOUNT_ENABLED='false')
        order = self.make_order()
        tx = self.make_tx(order)
        values = self.screen(tx)
        self.assertNotEqual(values.get('state'), 'error')
        self.assertFalse(tx.kount_attempt_id)
        self.assertFalse(self.stub.requests)

    def test_approve_allows_provider(self):
        order = self.make_order()
        tx = self.make_tx(order)
        with patch('odoo.addons.payment.models.payment_transaction.PaymentTransaction'
                   '._get_specific_processing_values', return_value={}) as provider_values:
            values = self.screen(tx)
        provider_values.assert_called_once()
        self.assertNotEqual(values.get('state'), 'error')
        self.assertEqual(tx.kount_screen_action, 'allow')
        ev = self.evaluation(tx)
        self.assertEqual((ev.state, ev.decision, ev.decision_source), ('decided', 'APPROVE', 'kount'))
        self.assertEqual(ev.kount_order_id, 'KORD000001')
        self.assertEqual(ev.ddc_status, 'no_session')
        sent = self.stub.calls('evaluate')[0]['json']
        self.assertEqual(sent['transactions'][0]['merchantTransactionId'], ev.name)
        self.pay(tx)
        self.assertEqual(tx.state, 'done')
        self.assertEqual(order.state, 'sale')
        self.assertFalse(order._kount_fulfillment_block_reason())

    def test_channel_and_configuration_follow_the_website(self):
        second = self.env['website'].create({'name': 'Second Shop'})
        self.set_kount(website=second, KOUNT_ENABLED='true', KOUNT_CLIENT_ID='second-client',
                       KOUNT_API_KEY='c2Vjb25k', KOUNT_TEST_DOUBLE_URL=self.stub.url,
                       KOUNT_FALLBACK_DECISION='DECLINE')
        tx1 = self.make_tx(self.make_order())
        self.screen(tx1)
        tx2 = self.make_tx(self.make_order(website=second))
        self.screen(tx2)
        posts = self.stub.calls('evaluate')
        self.assertEqual([p['json']['channel'] for p in posts], [self.website.name, 'Second Shop'])
        tokens = [c['headers']['Authorization'] for c in self.stub.calls('token')]
        self.assertEqual(tokens, ['Basic c3ludGhldGljLXRlc3Qta2V5', 'Basic c2Vjb25k'],
                         'each website authenticates with its own credentials')
        self.assertEqual(self.evaluation(tx2).website_id, second)
        # Disabling one website leaves the other screening.
        self.set_kount(website=second, KOUNT_ENABLED='false')
        tx3 = self.make_tx(self.make_order(website=second))
        self.screen(tx3)
        self.assertFalse(tx3.kount_attempt_id)

    def test_decline_never_reaches_provider(self):
        self.stub.script('evaluate', Response(201, lambda r: order_body(r['json'], 'DECLINE')))
        order = self.make_order()
        tx = self.make_tx(order)
        with patch('odoo.addons.payment.models.payment_transaction.PaymentTransaction'
                   '._get_specific_processing_values') as provider_values:
            values = self.screen(tx)
        provider_values.assert_not_called()
        self.assertEqual(values['state'], 'error')
        self.assertIn('could not accept', values['state_message'])
        self.assertEqual(tx.state, 'error')
        self.assertEqual(tx.kount_screen_action, 'decline')
        self.assertEqual(order.state, 'draft')
        self.assertFalse(self.env['kount.report'].search([('attempt_id', '=', tx.kount_attempt_id)]),
                         'the refusal itself is not reported as a provider error')

    def test_token_charge_is_screened(self):
        self.stub.script('evaluate', Response(201, lambda r: order_body(r['json'], 'DECLINE')))
        order = self.make_order()
        tx = self.make_tx(order, operation='online_token')
        with patch('odoo.addons.payment.models.payment_transaction.PaymentTransaction'
                   '._send_payment_request') as send:
            self.env.flush_all()
            tx._charge_with_token()
        send.assert_not_called()
        self.assertEqual(tx.state, 'error')

    def test_unknown_outcome_holds_without_fallback_or_replay(self):
        self.stub.script('evaluate', Response(503, {}))
        order = self.make_order()
        tx = self.make_tx(order)
        values = self.screen(tx)
        self.assertEqual(values['state'], 'error')
        self.assertIn('on hold', values['state_message'])
        ev = self.evaluation(tx)
        self.assertEqual(ev.state, 'unknown')
        self.assertFalse(ev.decision)
        self.assertEqual(len(self.stub.calls('evaluate')), 1)
        # A new payment attempt for the same order stays held and sends nothing.
        tx2 = self.make_tx(order)
        values = self.screen(tx2)
        self.assertEqual(tx2.kount_screen_action, 'held')
        self.assertEqual(len(self.stub.calls('evaluate')), 1)
        self.assertTrue(order._kount_fulfillment_block_reason())

    def test_lost_response_survives_restart_and_redelivery(self):
        """crash_after_send: one POST whose response is lost; restart and a re-run request never
        replay it, fall back or let payment progress."""
        self.stub.script('evaluate', Response(drop=True))
        order = self.make_order()
        tx = self.make_tx(order)
        self.screen(tx)
        ev = self.evaluation(tx)
        self.assertEqual(ev.state, 'unknown')
        # Restart: the recovery job runs (no Kount order ID known -> escalate, no replay).
        self.env['kount.evaluation']._cron_recover()
        # Redelivery: Odoo re-runs the same transaction request with the same content.
        tx.write({'kount_screen_action': False, 'kount_attempt_id': False, 'state': 'draft'})
        values = self.screen(tx)
        self.assertEqual(values['state'], 'error')
        self.assertEqual(tx.kount_screen_action, 'held')
        self.assertEqual(tx.kount_attempt_id, ev.name)
        self.assertEqual(len(self.stub.calls('evaluate')), 1)
        self.assertFalse(ev.decision, 'no fallback while unresolved')
        self.assertTrue(ev.escalated)
        self.assertTrue(order._kount_fulfillment_block_reason())
        self.assertEqual(order.state, 'draft')

    def test_definitive_failure_uses_fallback(self):
        self.stub.script('evaluate', Response(400, {'error': 'invalid'}))
        order = self.make_order()
        tx = self.make_tx(order)
        self.screen(tx)
        ev = self.evaluation(tx)
        self.assertEqual((ev.decision, ev.decision_source), ('APPROVE', 'fallback'))
        self.assertEqual(tx.kount_screen_action, 'allow')

    def test_fallback_decline_and_unsent(self):
        self.set_kount(KOUNT_FALLBACK_DECISION='DECLINE')
        order = self.make_order()
        tx = self.make_tx(order)
        # Token succeeds against the stub, then the API host refuses connections (unsent).
        original = kclient.KountClient.evaluate_order

        def refuse(client, payload, budget, risk_inquiry=True):
            client.cfg = dataclasses.replace(client.cfg, test_double_url=unused_port_url())
            kclient.TokenCache.put(client.cfg.credential_key, 'cached-token', 3600)
            return original(client, payload, budget, risk_inquiry)
        with patch.object(kclient.KountClient, 'evaluate_order', refuse):
            self.screen(tx)
        ev = self.evaluation(tx)
        self.assertEqual((ev.state, ev.decision, ev.decision_source), ('decided', 'DECLINE', 'fallback'))
        self.assertIn('not sent', ev.fallback_reason)
        self.assertEqual(tx.state, 'error')

    def test_token_failure_never_falls_back(self):
        self.stub.script('token', Response(401, {}))
        order = self.make_order()
        tx = self.make_tx(order)
        values = self.screen(tx)
        ev = self.evaluation(tx)
        self.assertEqual(ev.state, 'failed')
        self.assertFalse(ev.decision)
        self.assertEqual(values['state'], 'error')
        self.assertIn('temporarily unavailable', values['state_message'])
        self.assertFalse(self.stub.calls('evaluate'))
        self.assertFalse(order._kount_fulfillment_block_reason())

    def test_invalid_configuration_fails_closed(self):
        order = self.make_order()
        tx = self.make_tx(order)
        with patch.dict(os.environ, {'KOUNT_MAX_RETRIES': '9'}):
            values = self.screen(tx)
        self.assertEqual(values['state'], 'error')
        self.assertEqual(tx.kount_screen_action, 'unavailable')
        self.assertFalse(self.stub.requests)

    def test_rerun_reuses_saved_decision(self):
        """Odoo re-runs a request after a serialization failure: never evaluate twice."""
        order = self.make_order()
        tx = self.make_tx(order)
        self.screen(tx)
        first = self.evaluation(tx)
        tx.write({'kount_screen_action': False, 'kount_attempt_id': False, 'state': 'draft'})
        self.screen(tx)
        self.assertEqual(tx.kount_attempt_id, first.name)
        self.assertEqual(len(self.stub.calls('evaluate')), 1)

    def test_concurrent_attempt_on_same_order_is_held(self):
        order = self.make_order()
        tx = self.make_tx(order)
        self.env['kount.evaluation'].create({
            'name': 'inflight', 'sale_order_id': order.id, 'tx_reference': 'OTHER-REF',
            'fingerprint': 'x', 'state': 'sending'})
        values = self.screen(tx)
        self.assertEqual(tx.kount_screen_action, 'held')
        self.assertEqual(values['state'], 'error')
        self.assertFalse(self.stub.calls('evaluate'))

    def test_crash_recovery(self):
        order = self.make_order()
        old = fields.Datetime.now() - timedelta(minutes=10)
        pending = self.env['kount.evaluation'].create({
            'name': 'crash-before-send', 'sale_order_id': order.id, 'tx_reference': 'R1',
            'fingerprint': 'a', 'state': 'pending'})
        sending = self.env['kount.evaluation'].create({
            'name': 'crash-after-send', 'sale_order_id': order.id, 'tx_reference': 'R2',
            'fingerprint': 'b', 'state': 'sending', 'sent_at': old,
            'merchant_order_id': order.name})
        self.env.cr.execute("UPDATE kount_evaluation SET create_date = %s WHERE id = %s",
                            [old, pending.id])
        self.env.invalidate_all()
        self.env['kount.evaluation']._cron_recover()
        self.assertEqual(pending.state, 'failed')
        self.assertEqual(sending.state, 'unknown')
        self.assertTrue(sending.escalated, 'no Kount order ID: escalated to an operator')
        self.assertFalse(self.stub.calls('evaluate'), 'never replayed automatically')
        self.assertTrue(order.activity_ids)

    def test_reconcile_known_order(self):
        order = self.make_order()
        ev = self.env['kount.evaluation'].create({
            'name': 'att-recon', 'sale_order_id': order.id, 'tx_reference': 'R3',
            'fingerprint': 'c', 'state': 'unknown', 'kount_order_id': 'KORD000009',
            'merchant_order_id': order.name})
        body = order_body({'merchantOrderId': order.name,
                           'transactions': [{'merchantTransactionId': 'att-recon'}]},
                          'APPROVE', order_id='KORD000009')
        self.stub.script('get', Response(200, body))
        ev.action_reconcile_now()
        self.assertEqual((ev.state, ev.decision, ev.decision_source),
                         ('decided', 'APPROVE', 'reconciliation'))
        self.assertEqual(self.stub.calls('get')[0]['path'], '/commerce/v2/orders/KORD000009')

    def test_reconcile_mismatch_keeps_hold(self):
        order = self.make_order()
        ev = self.env['kount.evaluation'].create({
            'name': 'att-mismatch', 'sale_order_id': order.id, 'tx_reference': 'R4',
            'fingerprint': 'd', 'state': 'unknown', 'kount_order_id': 'KORD000010',
            'merchant_order_id': order.name})
        body = order_body({'merchantOrderId': order.name,
                           'transactions': [{'merchantTransactionId': 'someone-else'}]},
                          'APPROVE', order_id='KORD000010')
        self.stub.script('get', Response(200, body))
        ev.action_reconcile_now()
        self.assertEqual(ev.state, 'unknown')
        self.assertTrue(ev.escalated)

    def test_operator_reconcile_and_close(self):
        order = self.make_order()
        ev = self.env['kount.evaluation'].create({
            'name': 'att-op', 'sale_order_id': order.id, 'tx_reference': 'R5',
            'fingerprint': 'e', 'state': 'unknown', 'merchant_order_id': order.name})
        body = order_body({'merchantOrderId': order.name,
                           'transactions': [{'merchantTransactionId': 'att-op'}]},
                          'DECLINE', order_id='KORD000011')
        self.stub.script('get', Response(200, body))
        ev.operator_kount_order_id = 'KORD000011'
        ev.action_reconcile_operator_order_id()
        self.assertEqual((ev.state, ev.decision), ('decided', 'DECLINE'))
        other = self.env['kount.evaluation'].create({
            'name': 'att-close', 'sale_order_id': order.id, 'tx_reference': 'R6',
            'fingerprint': 'f', 'state': 'unknown'})
        other.action_close_attempt()
        self.assertEqual(other.state, 'abandoned')
        self.assertFalse(order._kount_fulfillment_block_reason())

    def test_bypass_is_detected(self):
        self.stub.script('evaluate', Response(201, lambda r: order_body(r['json'], 'DECLINE')))
        order = self.make_order()
        tx = self.make_tx(order)
        self.screen(tx)
        tx.state = 'draft'  # a provider notification arrives anyway
        self.pay(tx)
        ev = self.evaluation(tx)
        self.assertTrue(ev.bypass_detected)
        self.assertTrue(ev.escalated)
        self.assertTrue(order._kount_fulfillment_block_reason())
