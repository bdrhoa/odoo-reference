from odoo import _, api, fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    kount_evaluation_ids = fields.One2many('kount.evaluation', 'sale_order_id', readonly=True)
    kount_evaluation_count = fields.Integer(compute='_compute_kount_status')
    kount_status = fields.Char('Kount', compute='_compute_kount_status')
    kount_hold_reason = fields.Char('Kount Fulfillment Hold', compute='_compute_kount_status')

    @api.depends('kount_evaluation_ids.state', 'kount_evaluation_ids.decision',
                 'kount_evaluation_ids.review_state', 'kount_evaluation_ids.capture_state',
                 'kount_evaluation_ids.refund_state')
    def _compute_kount_status(self):
        for order in self:
            evaluations = order.sudo().kount_evaluation_ids
            order.kount_evaluation_count = len(evaluations)
            order.kount_hold_reason = order._kount_fulfillment_block_reason() or False
            latest = evaluations[:1]
            if not latest:
                order.kount_status = False
            elif latest.state == 'decided':
                label = dict(latest._fields['decision'].selection).get(latest.decision)
                if latest.decision_source == 'fallback':
                    label = _('%s (fallback)', label)
                if latest.review_state not in ('none', False):
                    label = _('%(d)s · review %(r)s', d=label,
                              r=dict(latest._fields['review_state'].selection)[latest.review_state])
                order.kount_status = label
            else:
                order.kount_status = dict(latest._fields['state'].selection)[latest.state]

    def _kount_fulfillment_block_reason(self):
        self.ensure_one()
        for evaluation in self.sudo().kount_evaluation_ids:
            reason = evaluation._block_reason()
            if reason:
                return reason
        return False

    def _kount_schedule_activity(self, summary):
        """Escalate to the order's salesperson (or the administrator) once per open issue."""
        activity_type = self.env.ref('mail.mail_activity_data_todo', raise_if_not_found=False)
        for order in self.sudo():
            summary_text = (summary or '')[:250]
            if order.activity_ids.filtered(lambda a: a.summary == summary_text):
                continue
            user = order.user_id or self.env.ref('base.user_admin')
            order.activity_schedule(
                activity_type_id=activity_type.id if activity_type else False,
                summary=summary_text, note=summary_text, user_id=user.id)

    def _kount_check_completed_deliveries(self):
        """A delivery already shipped cannot be blocked: escalate it as an operational exception."""
        for order in self.sudo():
            done = order.picking_ids.filtered(
                lambda p: p.state == 'done' and p.picking_type_code == 'outgoing')
            if done:
                order._kount_schedule_activity(_(
                    "Kount hold raised after delivery %s was already completed; investigate.",
                    ', '.join(done.mapped('name'))))

    def action_view_kount_evaluations(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Kount Evaluations'),
            'res_model': 'kount.evaluation',
            'view_mode': 'list,form',
            'domain': [('sale_order_id', '=', self.id)],
        }
