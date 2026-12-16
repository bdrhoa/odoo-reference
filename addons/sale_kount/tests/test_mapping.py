from odoo.tests import tagged

from odoo.addons.sale_kount.services import mapping

from .common import KountCase


@tagged('post_install', '-at_install', 'sale_kount')
class TestMapping(KountCase):

    def test_evaluation_payload(self):
        order = self.make_order(qty=2)
        tx = self.make_tx(order)
        payload = mapping.build_evaluation_payload(order, tx, 'att-1', channel='WEB',
                                                   device_session_id='a' * 32, user_ip='203.0.113.9')
        self.assertEqual(payload['merchantOrderId'], order.name)
        self.assertEqual(payload['channel'], 'WEB')
        self.assertEqual(payload['deviceSessionId'], 'a' * 32)
        self.assertNotIn('userIp', payload, 'documentation range addresses are not public')
        self.assertNotIn('account', payload, 'guest partner without a user has no account')
        item = payload['items'][0]
        self.assertEqual(item['price'], '4000')
        self.assertEqual(item['quantity'], 2)
        self.assertEqual(item['sku'], 'SYN-PAD')
        transaction = payload['transactions'][0]
        self.assertEqual(transaction['payment'], {'type': 'NONE'})
        self.assertEqual(transaction['orderTotal'], '8000')
        self.assertEqual(transaction['currency'], order.currency_id.name)
        self.assertEqual(transaction['merchantTransactionId'], 'att-1')
        self.assertEqual(transaction['processor'], 'DEMO')
        billed = transaction['billedPerson']
        self.assertEqual(billed['name'], {'first': 'Test', 'family': 'Buyer'})
        self.assertEqual(billed['phoneNumber'], '+12085550100')
        self.assertEqual(billed['address']['countryCode'], 'US')
        self.assertEqual(payload['fulfillment'][0]['type'], 'SHIPPED')
        self.assertNotIn('creationDateTime', payload)
        for key in ('paymentToken', 'bin', 'last4'):
            self.assertNotIn(key, transaction['payment'])

    def test_account_for_registered_user(self):
        user = self.env['res.users'].create({
            'name': 'Synthetic Member', 'login': 'member@example.test',
            'group_ids': [(6, 0, [self.env.ref('base.group_portal').id])],
        })
        # The account was opened long before this order.
        self.env.cr.execute("UPDATE res_users SET create_date = %s WHERE id = %s",
                            ('2021-03-04 05:06:07.891', user.id))
        user.invalidate_recordset(['create_date'])
        self.partner.user_ids = user
        order = self.make_order()
        payload = mapping.build_evaluation_payload(order, self.make_tx(order), 'att-1')
        self.assertEqual(payload['account'], {
            'id': str(user.id), 'username': 'member@example.test',
            'creationDateTime': '2021-03-04T05:06:07.891Z', 'accountIsActive': True})
        self.assertNotEqual(payload['account']['creationDateTime'][:10], str(order.date_order)[:10])

    def test_no_account_for_guest_checkout(self):
        order = self.make_order()
        order.partner_id.user_ids = self.env.ref('base.public_user')
        payload = mapping.build_evaluation_payload(order, self.make_tx(order), 'att-1')
        self.assertNotIn('account', payload)

    def test_phone_numbers(self):
        us = self.env.ref('base.us')
        self.assertEqual(mapping.e123_phone('+1 208-555-1212', us), '+12085551212')
        self.assertEqual(mapping.e123_phone('(208) 555-1212', us), '+12085551212')
        # Not a possible US number (extra digit): left out, never sent as entered.
        self.assertIsNone(mapping.e123_phone('20855512121', us))
        self.assertIsNone(mapping.e123_phone('n/a', us))
        self.assertIsNone(mapping.e123_phone('', us))
        self.assertIsNone(mapping.e123_phone(False, us))

    def test_phones_on_billed_and_recipient_person(self):
        order = self.make_order()
        order.partner_id.phone = '(208) 555-1212'
        shipping = self.env['res.partner'].create({
            'name': 'Ship To', 'type': 'delivery', 'parent_id': order.partner_id.id,
            'street': '1 Dock St', 'city': 'Boise', 'zip': '83702',
            'country_id': self.env.ref('base.us').id, 'phone': False})
        order.partner_shipping_id = shipping
        payload = mapping.build_evaluation_payload(order, self.make_tx(order), 'att-1')
        self.assertEqual(payload['transactions'][0]['billedPerson']['phoneNumber'], '+12085551212')
        self.assertEqual(payload['fulfillment'][0]['recipientPerson']['phoneNumber'], '+12085551212',
                         'an address without its own phone uses its customer\'s phone')

    def test_kount_datetime(self):
        from datetime import datetime
        self.assertEqual(mapping.kount_datetime(datetime(2019, 8, 24, 14, 15, 22)), '2019-08-24T14:15:22.000Z')
        self.assertIsNone(mapping.kount_datetime(False))

    def test_public_ip_only(self):
        self.assertEqual(mapping.public_ipv4('8.8.8.8'), '8.8.8.8')
        for value in ('127.0.0.1', '10.0.0.1', '172.17.0.1', '::1', 'junk', None):
            self.assertIsNone(mapping.public_ipv4(value))

    def test_fingerprint_ignores_attempt_id(self):
        order = self.make_order()
        tx = self.make_tx(order)
        one = mapping.build_evaluation_payload(order, tx, 'att-1')
        two = mapping.build_evaluation_payload(order, tx, 'att-2')
        self.assertEqual(mapping.payload_fingerprint(one), mapping.payload_fingerprint(two))
        order.order_line.product_uom_qty = 3
        three = mapping.build_evaluation_payload(order, tx, 'att-3')
        self.assertNotEqual(mapping.payload_fingerprint(one), mapping.payload_fingerprint(three))

    def test_update_payloads(self):
        usd = self.env.ref('base.USD')
        self.assertEqual(mapping.authorization_update('KTX1', 'authorized', 'S1'), {
            'merchantOrderId': 'S1', 'transactions': [{
                'transactionId': 'KTX1', 'transactionStatus': 'AUTHORIZED',
                'authorizationStatus': {'authResult': 'APPROVED'}}]})
        refund = mapping.status_update('KTX1', 'REFUNDED', 'S1', refunded=-80.0, currency=usd)
        self.assertEqual(refund['transactions'][0]['reversals'], [{'refundAmount': '8000'}])
        void = mapping.status_update('KTX1', 'CANCELED', 'S1', voided=80.0, currency=usd)
        self.assertEqual(void['transactions'][0]['reversals'], [{'voidedAmount': '8000'}])
