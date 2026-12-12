from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..controllers.webhooks.kount import webhook_url
from ..services.client import TokenCache
from ..services.config import (PARAM_PREFIX, SETTINGS, KountConfigError, build_config, raw_values,
                               stored_values)


def field_name(setting_name):
    return 'kount_' + setting_name[len('KOUNT_'):].lower()


class ResConfigSettings(models.TransientModel):
    """Kount settings in the existing Sales settings screen.

    Uses the same definitions, defaults, validation and precedence as the environment variables
    (services/config.py). Values set by environment variable are shown read-only and cannot be
    overridden here. The API key is write-only.
    """
    _inherit = 'res.config.settings'

    kount_enabled = fields.Boolean('Enable Kount screening')
    kount_environment = fields.Selection([('SANDBOX', 'Sandbox'), ('PRODUCTION', 'Production')],
                                         string='Kount environment')
    kount_client_id = fields.Char('Kount client ID')
    kount_api_key = fields.Char('Kount API key (write-only)')
    kount_api_key_clear = fields.Boolean('Remove stored API key')
    kount_api_key_set = fields.Boolean('API key configured', readonly=True)
    kount_channel = fields.Char('Kount channel')
    kount_max_retries = fields.Integer('Maximum retries')
    kount_fallback_decision = fields.Selection([('APPROVE', 'Approve'), ('DECLINE', 'Decline')],
                                               string='Fallback decision')
    kount_webhook_public_key = fields.Text('Webhook public key')
    kount_timeout_seconds = fields.Integer('Attempt timeout (s)')
    kount_deadline_seconds = fields.Integer('Operation deadline (s)')
    kount_webhook_max_age_seconds = fields.Integer('Webhook max age (s)')
    kount_webhook_max_future_skew_seconds = fields.Integer('Webhook future skew (s)')
    kount_ddc_wait_ms = fields.Integer('Device collection wait (ms)')
    kount_test_double_url = fields.Char('Test double URL')
    kount_env_locked = fields.Char(readonly=True)
    kount_webhook_url = fields.Char('Kount webhook URL', readonly=True)
    kount_webhook_key_fingerprint = fields.Char('Webhook key fingerprint (SHA-256)', readonly=True)
    kount_config_status = fields.Char('Kount configuration status', readonly=True)

    @api.model
    def get_values(self):
        res = super().get_values()
        stored = stored_values(self.env)
        raw = raw_values(stored)
        locked = []
        for setting in SETTINGS:
            value, source = raw[setting.name]
            if source == 'env':
                locked.append(setting.name)
            if setting.secret:
                continue
            fname = field_name(setting.name)
            field = self._fields[fname]
            if field.type == 'boolean':
                res[fname] = str(value).strip().lower() in ('1', 'true', 'yes', 'on')
            elif field.type == 'integer':
                try:
                    res[fname] = int(value)
                except (TypeError, ValueError):
                    res[fname] = 0
            else:
                res[fname] = str(value).strip().upper() if field.type == 'selection' else value
        res['kount_api_key'] = False
        res['kount_api_key_set'] = bool(raw['KOUNT_API_KEY'][0])
        res['kount_env_locked'] = ','.join(locked)
        url = webhook_url(self.env)
        res['kount_webhook_url'] = url
        try:
            cfg = build_config(stored)
            status = _('Valid') + (f" · {cfg.environment}" if cfg.enabled else ' · ' + _('disabled'))
            if cfg.test_double_url:
                status += ' · ' + _('TEST DOUBLE ACTIVE')
            if not url.startswith('https://'):
                status += ' · ' + _('webhook URL is not HTTPS; Kount requires a public HTTPS URL')
            res['kount_webhook_key_fingerprint'] = cfg.webhook_key_fingerprint
        except KountConfigError as exc:
            status = _('Invalid: %s', exc)
            res['kount_webhook_key_fingerprint'] = False
        res['kount_config_status'] = status
        return res

    def _kount_submitted_values(self):
        """Settings values the form may change (not locked by an environment variable)."""
        raw = raw_values(stored_values(self.env))
        values = {}
        for setting in SETTINGS:
            if raw[setting.name][1] == 'env':
                continue
            fname = field_name(setting.name)
            value = self[fname]
            if setting.secret:
                if self.kount_api_key_clear:
                    values[setting.name] = ''
                elif value:
                    values[setting.name] = value.strip()
                continue
            if isinstance(value, bool) and self._fields[fname].type == 'boolean':
                values[setting.name] = 'true' if value else 'false'
            elif value is False or value is None:
                values[setting.name] = ''
            else:
                values[setting.name] = str(value)
        return values

    def set_values(self):
        super().set_values()
        if not self.env.user.has_group('base.group_system'):
            return
        stored = stored_values(self.env)
        defaults = {setting.name: setting.default for setting in SETTINGS}
        changes = {
            name: value for name, value in self._kount_submitted_values().items()
            if (stored.get(name) or '') != value
            and not (not stored.get(name) and value == defaults[name])
        }
        if not changes:
            return  # unrelated settings saved; never block them on Kount configuration
        candidate = {**stored, **changes}
        try:
            build_config(candidate)
        except KountConfigError as exc:
            raise UserError(_("Kount settings were not saved: %s", exc)) from None
        params = self.env['ir.config_parameter'].sudo()
        for name, value in changes.items():
            params.set_param(PARAM_PREFIX + name.lower(), value)
        TokenCache.clear()  # credentials or environment may have changed
