from odoo.tests import tagged

from .common import KountHttpCase
from .kount_stub import Response, order_body


@tagged('post_install', '-at_install', 'sale_kount')
class TestHttpFlows(KountHttpCase):

    def pay_portal(self, order):
        token = order._portal_ensure_token()
        self.env.flush_all()
        return self.make_jsonrpc_request(f'/my/orders/{order.id}/transaction', {
            'access_token': token, 'provider_id': self.provider.id,
            'payment_method_id': self.payment_method.id, 'token_id': None,
            'amount': order.amount_total, 'flow': 'direct', 'tokenization_requested': False,
            'landing_route': order.get_portal_url(),
        })

    def test_portal_payment_with_device_collection(self):
        config = self.make_jsonrpc_request('/kount/ddc/config', {})
        self.assertTrue(config['enabled'])
        self.assertEqual(config['environment'], 'TEST')
        self.assertEqual(config['clientId'], 'synthetic-client')
        self.assertEqual(len(config['sessionId']), 32)
        self.assertEqual(config['sdkUrl'], '/sale_kount/static/lib/kount-web-client-sdk.js')
        self.assertFalse(self.make_jsonrpc_request('/kount/ddc/collected', {
            'session_id': 'forged', 'status': 'collected'})['accepted'])
        self.assertTrue(self.make_jsonrpc_request('/kount/ddc/collected', {
            'session_id': config['sessionId'], 'status': 'collected'})['accepted'])
        again = self.make_jsonrpc_request('/kount/ddc/config', {})
        self.assertEqual(again['sessionId'], config['sessionId'])
        self.assertTrue(again['collected'])

        order = self.make_order()
        values = self.pay_portal(order)
        self.assertNotEqual(values.get('state'), 'error')
        sent = self.stub.calls('evaluate')[0]['json']
        self.assertEqual(sent['deviceSessionId'], config['sessionId'])
        self.assertEqual(sent['merchantOrderId'], order.name)
        self.assertNotIn('userIp', sent, 'loopback addresses are never sent')
        tx = self.env['payment.transaction'].search([('reference', '=', values['reference'])])
        self.assertEqual(tx.kount_screen_action, 'allow')
        self.assertEqual(self.evaluation(tx).ddc_status, 'collected')

    def test_portal_payment_without_collection_omits_session(self):
        self.make_jsonrpc_request('/kount/ddc/config', {})
        order = self.make_order()
        self.pay_portal(order)
        sent = self.stub.calls('evaluate')[0]['json']
        self.assertNotIn('deviceSessionId', sent)
        tx = self.env['payment.transaction'].search([('sale_order_ids', 'in', order.ids)])
        self.assertEqual(self.evaluation(tx).ddc_status, 'not_collected')

    def test_portal_decline_returns_error_without_provider(self):
        self.stub.script('evaluate', Response(201, lambda r: order_body(r['json'], 'DECLINE')))
        order = self.make_order()
        values = self.pay_portal(order)
        self.assertEqual(values['state'], 'error')
        self.assertIn('could not accept', values['state_message'])
        self.assertNotIn('redirect_form_html', values)
        self.env.invalidate_all()
        self.assertEqual(order.state, 'draft')

    def test_ddc_disabled(self):
        self.set_kount(KOUNT_ENABLED='false')
        self.assertEqual(self.make_jsonrpc_request('/kount/ddc/config', {}), {'enabled': False})
        page = self.url_open('/shop').text
        self.assertNotIn('/sale_kount/static/src/ddc/loader.js', page)

    def test_ddc_loader_on_storefront(self):
        page = self.url_open('/shop').text
        self.assertIn('/sale_kount/static/src/ddc/loader.js', page)
        loader = self.url_open('/sale_kount/static/src/ddc/loader.js')
        self.assertEqual(loader.status_code, 200)

    def test_settings_page_renders(self):
        view = self.env.ref('sale_kount.res_config_settings_view_form_kount')
        arch = self.env['res.config.settings'].get_views([(False, 'form')])['views']['form']['arch']
        self.assertIn('kount_webhook_url', arch)
        self.assertTrue(view.active)
