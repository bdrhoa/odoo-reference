from odoo import _, api, fields, models

from ..services.client import TokenCache
from ..services.config import (SETTINGS, KountConfigError, build_config, env_locked, parse_value,
                               raw_values, stored_values, website_field)

EDITABLE = [s for s in SETTINGS if not s.secret]


def _website_value_compute(fname, setting_name):
    """Compute for one settings field: the website's value, or the environment/default value."""
    @api.depends('website_id')
    def compute(self):
        locked = env_locked()
        for settings in self:
            website = settings.website_id
            if setting_name in locked or not website:
                raw, _source = raw_values(stored_values(website))[setting_name]
                try:
                    value = parse_value(setting_name, raw)
                except ValueError:
                    value = 0 if settings._fields[fname].type == 'integer' else False
                settings[fname] = value if value != '' else False
            else:
                settings[fname] = website.sudo()[fname]
    compute.__name__ = '_compute_' + fname
    return compute


class ResConfigSettings(models.TransientModel):
    """Kount settings for the website chosen in Website > Configuration > Settings.

    Same definitions, defaults, validation and precedence as the environment variables
    (services/config.py). Values fixed by an environment variable are shown read-only with their
    effective value. The API key is write-only. Everything is written to the website in one
    validated write when the settings are saved.
    """
    _inherit = 'res.config.settings'

    kount_enabled = fields.Boolean('Screen payments with Kount', compute='_compute_kount_enabled',
                                   store=True, readonly=False)
    kount_environment = fields.Selection([('SANDBOX', 'Sandbox'), ('PRODUCTION', 'Production')],
                                         string='Environment', compute='_compute_kount_environment',
                                         store=True, readonly=False)
    kount_client_id = fields.Char('Client ID', compute='_compute_kount_client_id', store=True,
                                  readonly=False)
    kount_api_key = fields.Char('API key')  # write-only input, never filled from the website
    kount_api_key_clear = fields.Boolean('Remove the saved API key')
    kount_api_key_set = fields.Boolean(compute='_compute_kount_status')
    kount_max_retries = fields.Integer('Maximum retries', compute='_compute_kount_max_retries',
                                       store=True, readonly=False)
    kount_fallback_decision = fields.Selection([('APPROVE', 'Approve'), ('DECLINE', 'Decline')],
                                               string='Fallback decision',
                                               compute='_compute_kount_fallback_decision', store=True,
                                               readonly=False)
    kount_webhook_public_key = fields.Text('Webhook public key', compute='_compute_kount_webhook_public_key',
                                           store=True, readonly=False)
    kount_timeout_seconds = fields.Integer('Attempt timeout (s)', compute='_compute_kount_timeout_seconds',
                                           store=True, readonly=False)
    kount_deadline_seconds = fields.Integer('Operation deadline (s)',
                                            compute='_compute_kount_deadline_seconds', store=True,
                                            readonly=False)
    kount_webhook_max_age_seconds = fields.Integer('Webhook max age (s)',
                                                   compute='_compute_kount_webhook_max_age_seconds', store=True,
                                                   readonly=False)
    kount_webhook_max_future_skew_seconds = fields.Integer('Webhook future skew (s)',
                                                           compute='_compute_kount_webhook_max_future_skew_seconds',
                                                           store=True, readonly=False)
    kount_ddc_wait_ms = fields.Integer('Device collection wait (ms)',
                                       compute='_compute_kount_ddc_wait_ms', store=True, readonly=False)
    kount_webhook_base_url = fields.Char('Public webhook base URL',
                                         compute='_compute_kount_webhook_base_url', store=True,
                                         readonly=False)
    kount_test_double_url = fields.Char('Test double URL', compute='_compute_kount_test_double_url',
                                        store=True, readonly=False)
    kount_env_locked = fields.Char(compute='_compute_kount_status')
    kount_channel = fields.Char('Channel', compute='_compute_kount_status')
    kount_webhook_url = fields.Char('Webhook URL', compute='_compute_kount_status')
    kount_webhook_key_fingerprint = fields.Char('Public key fingerprint (SHA-256)',
                                                compute='_compute_kount_status')
    kount_config_status = fields.Char('Status', compute='_compute_kount_status')

    # One compute method per field: Odoo protects every field of a shared compute method from
    # recomputation when any of them is written, which would save untouched fields as 0/empty.
    for _setting in EDITABLE:
        locals()['_compute_' + website_field(_setting.name)] = _website_value_compute(
            website_field(_setting.name), _setting.name)
    del _setting

    @api.depends('website_id', 'website_id.name')
    def _compute_kount_status(self):
        locked = env_locked()
        for settings in self:
            website = settings.website_id
            settings.kount_env_locked = ','.join(locked)
            settings.kount_api_key_set = bool(website and website.sudo().kount_api_key) or \
                'KOUNT_API_KEY' in locked
            settings.kount_channel = website.name if website else False
            settings.kount_webhook_url = website.sudo().kount_webhook_url() if website else False
            try:
                cfg = build_config(stored_values(website), channel=website.name if website else '')
            except KountConfigError as exc:
                settings.kount_config_status = _('Invalid: %s', exc)
                settings.kount_webhook_key_fingerprint = False
                continue
            settings.kount_webhook_key_fingerprint = cfg.webhook_key_fingerprint or False
            status = (_('Enabled · %s', cfg.environment.capitalize()) if cfg.enabled
                      else _('Disabled'))
            if cfg.test_double_url:
                status += ' · ' + _('TEST DOUBLE ACTIVE')
            if cfg.enabled and not cfg.webhook_public_key_der:
                status += ' · ' + _('no webhook public key: reviewer decisions are refused')
            if not (settings.kount_webhook_url or '').startswith('https://'):
                status += ' · ' + _('webhook URL is not HTTPS; Kount needs a public HTTPS URL')
            settings.kount_config_status = status

    def _kount_website_values(self):
        """Values to write to the website: changed, not fixed by an environment variable."""
        self.ensure_one()
        website = self.website_id.sudo()
        locked = env_locked()
        vals = {}
        for setting in SETTINGS:
            if setting.name in locked:
                continue
            fname = website_field(setting.name)
            if setting.secret:
                if self.kount_api_key_clear:
                    vals[fname] = False
                elif (self.kount_api_key or '').strip():
                    vals[fname] = self.kount_api_key.strip()
                continue
            value = self[fname]
            if isinstance(value, str):
                value = value.strip() or False
            if (website[fname] or False) != (value or False) or \
                    (self._fields[fname].type == 'integer' and website[fname] != value):
                vals[fname] = value
        return vals

    def set_values(self):
        super().set_values()
        if not self.website_id or not self.env.user.has_group('base.group_system'):
            return
        vals = self._kount_website_values()
        if vals:
            # One write: enabling and entering credentials are validated together.
            self.website_id.sudo().write(vals)
            TokenCache.clear()
