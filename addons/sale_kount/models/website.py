from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from urllib.parse import urlsplit

from ..services.config import KountConfigError, build_config, parse_value, raw_values, stored_values

KOUNT_FIELDS = (
    'kount_enabled', 'kount_environment', 'kount_client_id', 'kount_api_key', 'kount_max_retries',
    'kount_fallback_decision', 'kount_webhook_public_key', 'kount_timeout_seconds',
    'kount_deadline_seconds', 'kount_webhook_max_age_seconds',
    'kount_webhook_max_future_skew_seconds', 'kount_ddc_wait_ms', 'kount_test_double_url',
    'kount_webhook_base_url',
)


class Website(models.Model):
    """Kount 360 configuration per website. The Kount channel is the website name.

    Environment variables (``KOUNT_*``) override these values for every website.
    """
    _inherit = 'website'

    kount_enabled = fields.Boolean('Kount screening enabled')
    kount_environment = fields.Selection([('SANDBOX', 'Sandbox'), ('PRODUCTION', 'Production')],
                                         string='Kount environment', default='SANDBOX', required=True)
    kount_client_id = fields.Char('Kount client ID')
    kount_api_key = fields.Char('Kount API key', groups='base.group_system', copy=False)
    kount_max_retries = fields.Integer('Kount maximum retries', default=2)
    kount_fallback_decision = fields.Selection([('APPROVE', 'Approve'), ('DECLINE', 'Decline')],
                                               string='Kount fallback decision', default='APPROVE',
                                               required=True)
    kount_webhook_public_key = fields.Text('Kount webhook public key', copy=False)
    kount_timeout_seconds = fields.Integer('Kount attempt timeout (s)', default=5)
    kount_deadline_seconds = fields.Integer('Kount operation deadline (s)', default=15)
    kount_webhook_max_age_seconds = fields.Integer('Kount webhook max age (s)', default=2700)
    kount_webhook_max_future_skew_seconds = fields.Integer('Kount webhook future skew (s)', default=300)
    kount_ddc_wait_ms = fields.Integer('Kount device collection wait (ms)', default=3000)
    kount_test_double_url = fields.Char('Kount test double URL', groups='base.group_system', copy=False)
    kount_webhook_base_url = fields.Char('Kount public webhook base URL', copy=False)
    kount_api_key_set = fields.Boolean(compute='_compute_kount_api_key_set')

    @api.depends('kount_api_key')
    def _compute_kount_api_key_set(self):
        for website in self:
            website.kount_api_key_set = bool(website.sudo().kount_api_key)

    @api.constrains(*KOUNT_FIELDS)
    def _check_kount_configuration(self):
        for website in self:
            try:
                build_config(stored_values(website), channel=website.name)
            except KountConfigError as exc:
                # Problems caused only by environment variables are reported in the settings
                # status line; they must not block saving this website.
                own = [p for p in exc.problems if ', env]' not in p]
                if own:
                    raise ValidationError(_("Kount settings for %(site)s were not saved:\n%(problems)s",
                                            site=website.name, problems='\n'.join(own)))

    def _kount_webhook_base(self):
        """Effective public origin for this website's webhook (ENV > website > website URL)."""
        self.ensure_one()
        value, _source = raw_values(stored_values(self))['KOUNT_WEBHOOK_BASE_URL']
        try:
            origin = parse_value('KOUNT_WEBHOOK_BASE_URL', value)
        except ValueError:
            origin = ''
        return origin or self.get_base_url().rstrip('/')

    def kount_webhook_url(self):
        return self._kount_webhook_base() + '/kount/webhook'

    @api.model
    def _kount_website_for_host(self, host):
        """Website whose public webhook origin has this host; else the current website."""
        host = (host or '').lower()
        for website in self.sudo().search([]):
            if urlsplit(website._kount_webhook_base()).netloc.lower() == host:
                return website
        return self.get_current_website()

