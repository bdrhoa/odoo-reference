import base64
import os
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged

from odoo.addons.sale_kount.services.config import (KountConfigError, build_config,
                                                    normalize_public_key, raw_values)

PORTAL_KEY = (  # format shown by the Kount portal: one line of base64 SPKI (4096-bit RSA)
    'MIICIjANBgkqhkiG9w0BAQEFAAOCAg8AMIICCgKCAgEAxb9oBqD4m5/KsF/f3N3UpceiOjrze2kjc8sB1T363AjDIEITvNGHZa'
    'nRRS4WhNFjzMOK3xVy/1Qo2Uh44I3hVWT+kUdtfRLoQMWb2xVyOgEwjIUOT8Q63e4zwRhX7e0OTDdtdhelBQdsxWJP9DmT8R+L'
    'hns8v/Uh13hoEuT7vbbwvqLOb4v+On/bjuDz1x+4mBi2yi9qehmCBtKPtmIunWv2IvWP8ooLECPHdxeFdKHwcqfLLtHFbXYPOV'
    'jLeWK9dKxLDo08tB39URA8X1bqOK+U0eGuXx8tzhkqt6Bej17zCt9V37F1HvV4ghlKyLsUDCoZIv0dKyVED2avhwMMAJUmqKTG'
    'E7ZtZ67XyZ6PskHko4gip9SyWzOp44qiXJmSK15gMA3E2jmIq/F8qxN5pKF1G6CJO/Rvc+sqCjm7NcQ6a5lLVoS8ybFfZ93/n6'
    '8d7IxNICID/VoGGBc9L6hcJEi/3uQvKVEnzGCQWiVvLJ2gCKcZNtsIv0SYErZo2P3/moMp+nxzE+Y94fIDRbZ4VtRrlnAZs+ua'
    'LAxFBCQhvcbNluzhrYiZ8AZ0ZYgALd6WHwh3lO9EcVDv0xTYrMHwcu7J5t8R1bxCZdFrU+ONUNaBNX2DDjshNbWwo15aybQuvs'
    'cafmn3TmGoS+V59QsY8wntdrzH2ZoWgbpnM7Pj3TkCAwEAAQ==')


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
        self.assertEqual(raw['KOUNT_MAX_RETRIES'], ('1', 'website'))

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

    def test_public_webhook_origin(self):
        cfg = build_config({'KOUNT_WEBHOOK_BASE_URL': 'https://Abc-1.trycloudflare.com/'}, environ={})
        self.assertEqual(cfg.webhook_base_url, 'https://abc-1.trycloudflare.com')
        for bad in ('http://abc.trycloudflare.com', 'https://x.example.com/kount/webhook',
                    'https://x.example.com?a=1', 'not a url'):
            with self.assertRaises(KountConfigError, msg=bad):
                build_config({'KOUNT_WEBHOOK_BASE_URL': bad}, environ={})
        website = self.env['website'].create({'name': 'Hook Shop'})
        self.assertTrue(website.kount_webhook_url().endswith('/kount/webhook'))
        settings = self.settings(website, kount_webhook_base_url='https://hook.example.com')
        settings.execute()
        self.assertEqual(website.kount_webhook_url(), 'https://hook.example.com/kount/webhook')
        self.assertEqual(self.settings(website).kount_webhook_url,
                         'https://hook.example.com/kount/webhook')
        with self.assertRaises(ValidationError):
            self.settings(website, kount_webhook_base_url='http://hook.example.com').execute()

    def test_portal_key_format(self):
        der = normalize_public_key(PORTAL_KEY)
        self.assertEqual(der, normalize_public_key('  ' + PORTAL_KEY + '\n'))
        cfg = build_config({'KOUNT_WEBHOOK_PUBLIC_KEY': PORTAL_KEY}, environ={})
        self.assertTrue(cfg.webhook_key_fingerprint.startswith('522fddfa428fc3f0'))

    def settings(self, website, **vals):
        return self.env['res.config.settings'].create({'website_id': website.id, **vals})

    def test_settings_save_per_website(self):
        website = self.env['website'].get_current_website()
        other = self.env['website'].create({'name': 'Other Shop'})
        self.settings(website, kount_enabled=True, kount_client_id='synthetic-client',
                      kount_api_key='c3ludGhldGlj', kount_webhook_public_key=PORTAL_KEY,
                      kount_max_retries=1).execute()
        self.assertTrue(website.kount_enabled)
        self.assertEqual(website.kount_client_id, 'synthetic-client')
        self.assertEqual(website.sudo().kount_api_key, 'c3ludGhldGlj')
        self.assertEqual(website.kount_max_retries, 1)
        self.assertFalse(other.kount_enabled, 'other websites are unaffected')
        shown = self.settings(website)
        self.assertFalse(shown.kount_api_key, 'the API key is never displayed')
        self.assertTrue(shown.kount_api_key_set)
        self.assertEqual(shown.kount_channel, website.name)
        self.assertTrue(shown.kount_webhook_url.endswith('/kount/webhook'))
        self.assertTrue(shown.kount_webhook_key_fingerprint.startswith('522fddfa'))
        self.assertTrue(shown.kount_config_status.startswith('Enabled'))
        # Saving again without re-entering the key keeps it; clearing it while enabled is refused.
        shown.execute()
        self.assertEqual(website.sudo().kount_api_key, 'c3ludGhldGlj')
        with self.assertRaises(ValidationError):
            self.settings(website, kount_api_key_clear=True).execute()

    def test_enable_without_key_then_retry(self):
        """The reported problem: enabling without an API key fails clearly; entering it saves."""
        website = self.env['website'].create({'name': 'Retry Shop'})
        with self.assertRaises(ValidationError) as ctx:
            self.settings(website, kount_enabled=True, kount_client_id='synthetic-client').execute()
        self.assertIn('API key is missing', str(ctx.exception))
        self.assertFalse(website.kount_enabled)
        self.settings(website, kount_enabled=True, kount_client_id='synthetic-client',
                      kount_api_key='c3ludGhldGlj').execute()
        self.assertTrue(website.kount_enabled)

    def test_invalid_values_rejected_and_unrelated_saves_allowed(self):
        website = self.env['website'].create({'name': 'Validation Shop'})
        with self.assertRaises(ValidationError):
            self.settings(website, kount_max_retries=7).execute()
        with self.assertRaises(ValidationError):
            self.settings(website, kount_webhook_public_key='not a key').execute()
        self.settings(website).execute()  # nothing changed: never blocked

    def test_environment_overrides_every_website(self):
        website = self.env['website'].create({'name': 'Env Shop'})
        with patch.dict(os.environ, {'KOUNT_MAX_RETRIES': '3', 'KOUNT_CLIENT_ID': 'env-client'}):
            shown = self.settings(website)
            self.assertIn('KOUNT_MAX_RETRIES', shown.kount_env_locked)
            self.assertEqual(shown.kount_max_retries, 3)
            self.assertEqual(shown.kount_client_id, 'env-client')
            shown.kount_max_retries = 1
            shown.execute()
            self.assertEqual(website.kount_max_retries, 2, 'locked values are not written')
