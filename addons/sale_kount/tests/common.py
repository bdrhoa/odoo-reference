"""Shared fixtures: synthetic customer, demo payment provider, local Kount stub configuration."""
from odoo import Command
from odoo.tests import HttpCase, TransactionCase

from odoo.addons.sale_kount.services.client import TokenCache
from odoo.addons.sale_kount.services.config import website_field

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
        cls.website = cls.env['website'].get_current_website()

    def setUp(self):
        super().setUp()
        TokenCache.clear()
        self.stub.reset()
        self.set_kount(KOUNT_ENABLED='true', KOUNT_CLIENT_ID='synthetic-client',
                       KOUNT_API_KEY=SYNTHETIC_API_KEY, KOUNT_TEST_DOUBLE_URL=self.stub.url,
                       KOUNT_TIMEOUT_SECONDS='2', KOUNT_DEADLINE_SECONDS='6',
                       KOUNT_MAX_RETRIES='2', KOUNT_FALLBACK_DECISION='APPROVE',
                       KOUNT_WEBHOOK_PUBLIC_KEY='')

    def set_kount(self, website=None, **values):
        """Save Kount settings on a website (default: the current one) in one validated write."""
        website = (website or self.website).sudo()
        vals = {}
        for name, value in values.items():
            field = website._fields[website_field(name)]
            if field.type == 'boolean':
                value = str(value).lower() == 'true'
            elif field.type == 'integer':
                value = int(value)
            vals[field.name] = value or False if field.type != 'integer' else value
        website.write(vals)
        self.env.flush_all()
        TokenCache.clear()

    def make_order(self, qty=2, website=None):
        type(self).order_counter += 1
        return self.env['sale.order'].create({
            'partner_id': self.partner.id, 'website_id': (website or self.website).id,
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
