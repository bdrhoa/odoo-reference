import time

from odoo.tests import TransactionCase, tagged

from odoo.addons.sale_kount.services import client as kclient
from odoo.addons.sale_kount.services.config import build_config

from .common import SYNTHETIC_API_KEY
from .kount_stub import KountStub, Response, order_body, unused_port_url


@tagged('post_install', '-at_install', 'sale_kount')
class TestClient(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.stub = KountStub().start()
        cls.addClassCleanup(cls.stub.stop)

    def setUp(self):
        super().setUp()
        kclient.TokenCache.clear()
        self.stub.reset()

    def cfg(self, url=None, **extra):
        environ = {'KOUNT_ENABLED': 'true', 'KOUNT_CLIENT_ID': 'synthetic-client',
                   'KOUNT_API_KEY': SYNTHETIC_API_KEY, 'KOUNT_TEST_DOUBLE_URL': url or self.stub.url,
                   'KOUNT_TIMEOUT_SECONDS': '1', 'KOUNT_DEADLINE_SECONDS': '6', **extra}
        return build_config({}, environ=environ)

    def payload(self):
        return {'merchantOrderId': 'S0001', 'transactions': [{'merchantTransactionId': 'att1'}]}

    def test_token_request_shape_and_cache(self):
        client = kclient.KountClient(self.cfg())
        budget = kclient.Budget(6)
        token = client.token(budget)
        self.assertEqual(client.token(budget), token)
        calls = self.stub.calls('token')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['headers']['Authorization'], 'Basic ' + SYNTHETIC_API_KEY)
        self.assertIn(b'grant_type=client_credentials', calls[0]['raw'])
        self.assertIn(b'scope=k1_integration_api', calls[0]['raw'])
        self.assertEqual(budget.token_requests, 1)

    def test_token_transient_failures_are_retried(self):
        self.stub.script('token', Response(503, {}), Response(503, {}))
        budget = kclient.Budget(6)
        kclient.KountClient(self.cfg()).token(budget)
        self.assertEqual(len(self.stub.calls('token')), 3)
        self.assertEqual(budget.token_requests, 3, 'token requests are counted separately')
        self.assertEqual(budget.api_requests, 0)

    def test_token_rejection_is_not_retried(self):
        self.stub.script('token', Response(401, {'error': 'invalid_client'}))
        with self.assertRaises(kclient.TokenError) as ctx:
            kclient.KountClient(self.cfg()).token(kclient.Budget(6))
        self.assertEqual(ctx.exception.kind, 'rejected')
        self.assertEqual(len(self.stub.calls('token')), 1)

    def test_retry_after_beyond_deadline_stops(self):
        self.stub.script('token', Response(503, {}, headers={'Retry-After': '30'}))
        start = time.monotonic()
        with self.assertRaises(kclient.TokenError):
            kclient.KountClient(self.cfg()).token(kclient.Budget(6))
        self.assertLess(time.monotonic() - start, 3, 'did not sleep past the deadline')
        self.assertEqual(len(self.stub.calls('token')), 1)

    def test_retry_after_is_honoured(self):
        self.stub.script('token', Response(429, {}, headers={'Retry-After': '1'}))
        start = time.monotonic()
        kclient.KountClient(self.cfg()).token(kclient.Budget(6))
        self.assertGreaterEqual(time.monotonic() - start, 1.0)

    def test_max_retries_zero(self):
        self.stub.script('token', Response(503, {}))
        with self.assertRaises(kclient.TokenError):
            kclient.KountClient(self.cfg(KOUNT_MAX_RETRIES='0')).token(kclient.Budget(6))
        self.assertEqual(len(self.stub.calls('token')), 1)

    def test_max_retries_three_then_exhaustion(self):
        cfg = self.cfg(KOUNT_MAX_RETRIES='3', KOUNT_DEADLINE_SECONDS='30')
        self.stub.script('token', *[Response(503, {}) for _ in range(3)])
        budget = kclient.Budget(30)
        kclient.KountClient(cfg).token(budget)
        self.assertEqual(budget.token_requests, 4, 'initial request plus three retries')
        kclient.TokenCache.clear()
        self.stub.reset()
        self.stub.script('token', *[Response(503, {}) for _ in range(4)])
        with self.assertRaises(kclient.TokenError):
            kclient.KountClient(cfg).token(kclient.Budget(30))
        self.assertEqual(len(self.stub.calls('token')), 4)

    def test_evaluate_decided(self):
        result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['outcome'], 'decided')
        self.assertEqual(result['decision'], 'APPROVE')
        self.assertEqual(result['kount_order_id'], 'KORD000001')
        self.assertEqual(result['kount_transaction_id'], 'KTX000001')
        call = self.stub.calls('evaluate')[0]
        self.assertEqual(call['query'], {'riskInquiry': ['true']})
        self.assertTrue(call['headers']['Authorization'].startswith('Bearer synthetic-token'))

    def test_evaluate_array_inquiry(self):
        self.stub.script('evaluate', Response(201, lambda r: order_body(r['json'], 'REVIEW',
                                                                         inquiry_shape='array')))
        result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['decision'], 'REVIEW')

    def test_evaluate_503_is_unknown_and_not_replayed(self):
        self.stub.script('evaluate', Response(503, {}))
        result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(len(self.stub.calls('evaluate')), 1)

    def test_evaluate_429_is_unknown(self):
        self.stub.script('evaluate', Response(429, {}, headers={'Retry-After': '1'}))
        result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(len(self.stub.calls('evaluate')), 1)

    def test_evaluate_400_is_rejected(self):
        self.stub.script('evaluate', Response(400, {'error': 'bad request'}))
        result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['outcome'], 'rejected')

    def test_evaluate_lost_response_is_unknown(self):
        self.stub.script('evaluate', Response(drop=True))
        result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(len(self.stub.calls('evaluate')), 1)

    def test_evaluate_timeout_is_unknown(self):
        self.stub.script('evaluate', Response(201, {}, delay=1.5))
        result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(len(self.stub.calls('evaluate')), 1)

    def test_evaluate_malformed_success_is_unknown(self):
        for body in (b'not json', {'order': {'orderId': 'K1'}}, {'order': {'riskInquiry': {
                'decision': 'APPROVE'}}}, {'order': {'orderId': 'K1', 'riskInquiry': {'decision': 'MAYBE'}}}):
            self.stub.script('evaluate', Response(200, body))
            result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), kclient.Budget(6))
            self.assertEqual(result['outcome'], 'unknown', body)

    def test_connection_refused_is_unsent(self):
        # Token comes from the cache; the order endpoint refuses connections.
        cfg = self.cfg(url=unused_port_url())
        kclient.TokenCache.put(cfg.credential_key, 'cached-token', 3600)
        result = kclient.KountClient(cfg).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['outcome'], 'unsent')

    def test_token_unavailable_has_no_evaluation(self):
        cfg = self.cfg(url=unused_port_url())
        result = kclient.KountClient(cfg).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['outcome'], 'token_failed')

    def test_401_refreshes_token_once(self):
        self.stub.script('evaluate', Response(401, {}))
        budget = kclient.Budget(6)
        result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), budget)
        self.assertEqual(result['outcome'], 'decided')
        self.assertEqual(len(self.stub.calls('token')), 2)
        self.assertEqual(len(self.stub.calls('evaluate')), 2)
        self.stub.reset()
        kclient.TokenCache.clear()
        self.stub.script('evaluate', Response(401, {}), Response(401, {}))
        result = kclient.KountClient(self.cfg()).evaluate_order(self.payload(), kclient.Budget(6))
        self.assertEqual(result['outcome'], 'rejected')
        self.assertEqual(len(self.stub.calls('evaluate')), 2)

    def test_update_outcomes(self):
        client = kclient.KountClient(self.cfg())
        self.assertEqual(client.update_order('K1', {}, kclient.Budget(6))['outcome'], 'confirmed')
        self.stub.script('update', Response(503, {}))
        self.assertEqual(client.update_order('K1', {}, kclient.Budget(6))['outcome'], 'unknown')
        self.stub.script('update', Response(422, {}))
        self.assertEqual(client.update_order('K1', {}, kclient.Budget(6))['outcome'], 'rejected')
        self.stub.script('update', Response(200, {'order': {'orderId': 'OTHER'}}))
        self.assertEqual(client.update_order('K1', {}, kclient.Budget(6))['outcome'], 'unknown')
        self.assertEqual(self.stub.calls('update')[0]['path'], '/commerce/v2/orders/K1')

    def test_get_order_retries_reads(self):
        self.stub.script('get', Response(503, {}), Response(200, {'order': {'orderId': 'K1'}}))
        result = kclient.KountClient(self.cfg()).get_order('K1', kclient.Budget(6))
        self.assertEqual(result['outcome'], 'ok')
        self.assertEqual(len(self.stub.calls('get')), 2)
