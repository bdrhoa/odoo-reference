from odoo import _, models
from odoo.exceptions import UserError


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    def _kount_check_release(self):
        for picking in self:
            if picking.picking_type_code != 'outgoing' or not picking.sale_id:
                continue
            reason = picking.sale_id._kount_fulfillment_block_reason()
            if reason:
                raise UserError(_("Delivery %(picking)s is on hold by Kount fraud screening: "
                                  "%(reason)s", picking=picking.name, reason=reason))

    def button_validate(self):
        self._kount_check_release()
        return super().button_validate()

    def _action_done(self):
        # Enforced at the actual release boundary, whatever path validates the transfer.
        self._kount_check_release()
        return super()._action_done()
