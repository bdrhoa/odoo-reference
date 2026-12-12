"""Shared fixtures: synthetic customer, demo payment provider, local Kount stub configuration."""
from odoo import Command
from odoo.tests import HttpCase, TransactionCase

from odoo.addons.sale_kount.services.client import TokenCache
from odoo.addons.sale_kount.services.config import PARAM_PREFIX

from .kount_stub import KountStub

SYNTHETIC_API_KEY = 'c3ludGhldGljLXRlc3Qta2V5'  # synthetic, not a real credential


class KountFixtures:
    """Mixin used by TransactionCase and HttpCase based tests."""

    @classmethod
    def _kount_setup(cls):
        cls.stub = KountStub().start()
        cls.addClassCleanup(cls.stub.stop)
        cls.provider = cls.env.ref('payment.payment_provider_demo')
        cls.provider.write({'state': 'test', 'is_published': True, 'capture_manually': False})
        cls.payment_method = cls.env.ref('payment_demo.payment_method_demo')
        cls.country = cls.env.ref('base.us')
        cls.partner = cls.env['res.partner'].create({
            'name': 'Test Buyer', 'email': 'buyer@example.com', 'phone': '+1 208-555-0100',
            'street': '1 Test Way', 'city': 'Boise', 'zip': '83702',
            'state_id': cls.env.ref('base.state_us_13').id, 'country_id': cls.country.id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Synthetic Desk Pad', 'type': 'consu', 'list_price': 40.0,
            'default_code': 'SYN-PAD', 'taxes_id': [Command.clear()],
        })
        cls.order_counter = 0

    def setUp(self):
        super().setUp()
        TokenCache.clear()
        self.stub.reset()
        self.set_kount(KOUNT_ENABLED='true', KOUNT_CLIENT_ID='synthetic-client',
                       KOUNT_API_KEY=SYNTHETIC_API_KEY, KOUNT_TEST_DOUBLE_URL=self.stub.url,
                       KOUNT_TIMEOUT_SECONDS='2', KOUNT_DEADLINE_SECONDS='6',
                       KOUNT_MAX_RETRIES='2', KOUNT_FALLBACK_DECISION='APPROVE',
                       KOUNT_WEBHOOK_PUBLIC_KEY='')

    def set_kount(self, **values):
        params = self.env['ir.config_parameter'].sudo()
        for name, value in values.items():
            params.set_param(PARAM_PREFIX + name.lower(), value)
        TokenCache.clear()

    def make_order(self, qty=2):
        type(self).order_counter += 1
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [Command.create({'product_id': self.product.id,
                                           'product_uom_qty': qty, 'price_unit': 40.0,
                                           'tax_ids': [Command.clear()]})],
        })

    def make_tx(self, order, operation='online_direct', amount=None):
        type(self).order_counter += 1
        return self.env['payment.transaction'].sudo().create({
            'provider_id': self.provider.id, 'payment_method_id': self.payment_method.id,
            'amount': order.amount_total if amount is None else amount,
            'currency_id': order.currency_id.id, 'partner_id': self.partner.id,
            'operation': operation, 'reference': f'{order.name}-K{self.order_counter}',
            'sale_order_ids': [Command.set(order.ids)],
        })

    def screen(self, tx):
        """Run the transaction route's server step: screening + processing values."""
        self.env.flush_all()
        values = tx._get_processing_values()
        self.env.invalidate_all()
        return values

    def pay(self, tx, state='done'):
        """Simulate the demo provider's payment result and Odoo post-processing."""
        tx._apply_updates({'reference': tx.reference, 'payment_details': '4242',
                           'simulated_state': state})
        tx._post_process()
        self.env.flush_all()
        self.env.invalidate_all()

    def evaluation(self, tx):
        return self.env['kount.evaluation'].search([('name', '=', tx.kount_attempt_id)])


class KountCase(KountFixtures, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._kount_setup()
        # Separate cursors opened by the module wrap the test cursor (rolled back afterwards).
        cls.registry_enter_test_mode_cls()


class KountHttpCase(KountFixtures, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._kount_setup()
