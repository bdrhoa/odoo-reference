import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.sale_kount.services.config import (KountConfigError, build_config,
                                                    normalize_public_key, raw_values)


def rsa_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key, key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


@tagged('post_install', '-at_install', 'sale_kount')
class TestConfig(TransactionCase):

    def test_defaults_are_sandbox_disabled(self):
        cfg = build_config({}, environ={})
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.environment, 'SANDBOX')
        self.assertEqual(cfg.token_url, 'https://login-uat.equifax.com/as/token')
        self.assertEqual(cfg.orders_url, 'https://api-sandbox.kount.com/commerce/v2/orders')
        self.assertEqual(cfg.ddc_environment, 'TEST')
        self.assertEqual(cfg.max_retries, 2)
        self.assertEqual(cfg.fallback_decision, 'APPROVE')

    def test_production_mapping(self):
        cfg = build_config({}, environ={'KOUNT_ENVIRONMENT': 'production'})
        self.assertEqual(cfg.token_url, 'https://login.equifax.com/as/token')
        self.assertEqual(cfg.api_base_url, 'https://api.kount.com')
        self.assertEqual(cfg.ddc_environment, 'PROD')

    def test_env_overrides_settings_and_empty_env_does_not(self):
        raw = raw_values({'KOUNT_MAX_RETRIES': '1'}, environ={'KOUNT_MAX_RETRIES': '3'})
        self.assertEqual(raw['KOUNT_MAX_RETRIES'], ('3', 'env'))
        raw = raw_values({'KOUNT_MAX_RETRIES': '1'}, environ={'KOUNT_MAX_RETRIES': ' '})
        self.assertEqual(raw['KOUNT_MAX_RETRIES'], ('1', 'settings'))

    def test_invalid_values_are_reported_together(self):
        with self.assertRaises(KountConfigError) as ctx:
            build_config({}, environ={'KOUNT_MAX_RETRIES': '4', 'KOUNT_FALLBACK_DECISION': 'REVIEW',
                                      'KOUNT_ENVIRONMENT': 'staging'})
        self.assertEqual(len(ctx.exception.problems), 3)

    def test_enabled_requires_credentials(self):
        with self.assertRaises(KountConfigError):
            build_config({}, environ={'KOUNT_ENABLED': 'true', 'KOUNT_CLIENT_ID': 'x'})

    def test_api_key_format(self):
        for bad in ('Basic abc', '"abc"', 'ab c'):
            with self.assertRaises(KountConfigError):
                build_config({}, environ={'KOUNT_API_KEY': bad})

    def test_test_double_restrictions(self):
        build_config({}, environ={'KOUNT_TEST_DOUBLE_URL': 'http://127.0.0.1:9'})
        build_config({}, environ={'KOUNT_TEST_DOUBLE_URL': 'http://kount-stub.test'})
        with self.assertRaises(KountConfigError):
            build_config({}, environ={'KOUNT_TEST_DOUBLE_URL': 'https://api.example.com'})
        with self.assertRaises(KountConfigError):
            build_config({}, environ={'KOUNT_TEST_DOUBLE_URL': 'http://127.0.0.1:9',
                                      'KOUNT_ENVIRONMENT': 'PRODUCTION'})

    def test_public_key_formats(self):
        _key, pem = rsa_pem()
        der = normalize_public_key(pem)
        self.assertEqual(normalize_public_key(pem.replace('\n', '\\n')), der)
        bare = ''.join(pem.strip().splitlines()[1:-1])
        self.assertEqual(normalize_public_key(bare), der)
        self.assertEqual(normalize_public_key(base64.b64encode(der).decode()), der)
        ec_pem = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        for bad in (ec_pem, 'not a key', pem.replace('PUBLIC KEY', 'RSA PUBLIC KEY')):
            with self.assertRaises(ValueError):
                normalize_public_key(bad)
        cfg = build_config({}, environ={'KOUNT_WEBHOOK_PUBLIC_KEY': pem})
        self.assertEqual(len(cfg.webhook_key_fingerprint), 64)

    def test_settings_round_trip_and_validation(self):
        Settings = self.env['res.config.settings']
        settings = Settings.create({'kount_client_id': 'synthetic-client',
                                    'kount_api_key': 'c3ludGhldGlj', 'kount_max_retries': 1})
        settings.execute()
        values = Settings.create({}).get_values() if hasattr(Settings, 'get_values') else {}
        params = self.env['ir.config_parameter'].sudo()
        self.assertEqual(params.get_param('sale_kount.kount_client_id'), 'synthetic-client')
        self.assertEqual(params.get_param('sale_kount.kount_max_retries'), '1')
        self.assertTrue(values.get('kount_api_key_set'))
        self.assertFalse(values.get('kount_api_key'), 'the API key is never displayed')
        self.assertTrue(values.get('kount_webhook_url', '').endswith('/kount/webhook'))
        with self.assertRaises(UserError):
            Settings.create({'kount_max_retries': 7}).execute()
        # Saving unrelated settings is never blocked by Kount values.
        Settings.create({}).execute()
