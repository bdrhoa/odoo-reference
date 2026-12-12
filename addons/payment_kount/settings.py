from dataclasses import asdict
import os

from odoo import fields, models
from odoo.exceptions import AccessError, ValidationError
from .config import Config, DEFAULTS, ROUTE, overrides


def settings(env, changes=None):
    params = env["ir.config_parameter"].sudo()
    if any(
        os.getenv(k)
        for k in (
            "KOUNT_TOKEN_URL",
            "KOUNT_API_BASE_URL",
            "KOUNT_ORDERS_URL",
            "KOUNT_DDC_ENVIRONMENT",
        )
    ):
        raise ValidationError("Remove endpoint overrides. Use only KOUNT_ENVIRONMENT.")
    values = {k: params.get_param("payment_kount." + k, v) for k, v in DEFAULTS.items()}
    try:
        return Config.parse(values | (changes or {}) | overrides())
    except ValueError as exc:
        raise ValidationError(str(exc)) from None


ADMIN = "base.group_system"
OPTION = dict(groups=ADMIN, compute="_compute_kount", readonly=False, store=False, copy=False)


class Provider(models.Model):
    _inherit = "payment.provider"

    kount_enabled = fields.Boolean(**OPTION)
    kount_environment = fields.Selection(
        [("SANDBOX", "Sandbox"), ("PRODUCTION", "Production")], **OPTION
    )
    kount_client_id = fields.Char(**OPTION)
    kount_api_key = fields.Char(**OPTION)
    kount_webhook_public_key = fields.Text(**OPTION)
    kount_max_retries = fields.Integer(**OPTION)
    kount_fallback_decision = fields.Selection(
        [("APPROVE", "Approve"), ("DECLINE", "Decline")], **OPTION
    )
    kount_channel = fields.Char(**OPTION)
    kount_url = fields.Char(groups=ADMIN, compute="_compute_kount")
    kount_status = fields.Char(groups=ADMIN, compute="_compute_kount")

    def _compute_kount(self):
        cfg = settings(self.env)
        base = self.env["ir.config_parameter"].sudo().get_param("web.base.url", "")
        values = asdict(cfg)
        values["api_key"] = False
        for provider in self:
            for key, value in values.items():
                provider["kount_" + key] = value
            provider.kount_url = base.rstrip("/") + ROUTE
            provider.kount_status = "API key %s. Webhook key %s. ENV locks: %s" % (
                "set" if cfg.api_key else "missing",
                "set" if cfg.webhook_public_key else "missing",
                ", ".join(overrides()) or "none",
            )

    def write(self, vals):
        vals = dict(vals)
        changes = {k: vals.pop("kount_" + k) for k in DEFAULTS if "kount_" + k in vals}
        if changes:
            self.ensure_one()
            if not self.env.user.has_group(ADMIN) or self.code != "demo":
                raise AccessError("Only administrators can configure Kount on Demo.")
            self.check_access("write")
            if not changes.get("api_key"):
                changes.pop("api_key", None)
            params = self.env["ir.config_parameter"].sudo()
            for key, value in changes.items():
                if key in overrides():
                    raise ValidationError("Change KOUNT_" + key.upper() + " in the environment.")
                if key == "enabled":
                    value = "true" if value else "false"
                changes[key] = str(value) if value is not False else ""
            settings(self.env, changes)
            for key, value in changes.items():
                params.set_param("payment_kount." + key, value)
            self.invalidate_recordset(["kount_" + k for k in DEFAULTS] + ["kount_status"])
        return super().write(vals) if vals else True
