"""Move Kount settings from global system parameters (1.0) to every website (1.1)."""
import logging

from odoo import SUPERUSER_ID, api
from odoo.exceptions import ValidationError

from odoo.addons.sale_kount.services.config import SETTINGS, website_field

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    params = env['ir.config_parameter'].sudo()
    old = {s: params.get_param('sale_kount.' + s.name.lower()) for s in SETTINGS}
    vals = {}
    for setting, value in old.items():
        if value in (None, False, ''):
            continue
        field = env['website']._fields[website_field(setting.name)]
        if field.type == 'boolean':
            vals[field.name] = str(value).strip().lower() in ('1', 'true', 'yes', 'on')
        elif field.type == 'integer':
            try:
                vals[field.name] = int(value)
            except ValueError:
                continue
        else:
            vals[field.name] = value
    for website in env['website'].search([]):
        try:
            with cr.savepoint():
                website.write(vals)
        except ValidationError as exc:
            _logger.warning('Kount settings not copied to website %s: %s', website.name, exc)
    env['ir.config_parameter'].sudo().search([('key', '=like', 'sale_kount.%')]).unlink()
