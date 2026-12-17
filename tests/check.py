import time
# Executed by the Playwright worker in the running server's Odoo shell.
line = env['sale.order.line'].browse(case['line']).exists()
order = line.order_id
tx = order.transaction_ids.ensure_one()
scenario = case['scenario']
member = scenario == 'registered'


def process():
    # Odoo 20 records provider responses as payment.data and applies them in the processing
    # cron. Commit the queued data, trigger the cron and wait until the queue drains, whether
    # this shell or the server's own cron worker processes it.
    for _ in range(30):
        env.cr.commit()
        env['payment.transaction']._run_processing()
        env.cr.commit()
        env.invalidate_all()
        if not env['payment.data'].search_count([]):
            return
        assert not env['payment.data'].search_count([('errored', '=', True)]), 'payment data errored'
        time.sleep(1)
    raise AssertionError('payment data still pending')


expected = 'authorized' if case['outcome'] == 'done' else case['outcome']
print(order.name, order.state, tx.reference, tx.state, tx.amount)
assert order.partner_id.email == case['email']
assert order.carrier_id.name == ('Ground' if member else 'Priority')
assert line.product_id.name == 'Desk Pad' and line.product_uom_qty == 2
assert line.price_subtotal == 20 and order.amount_tax == 1.2
assert order.amount_total == tx.amount == (26.2 if member else 36.2)
assert tx.currency_id.name == 'USD' and tx.provider_code == 'demo'
assert tx.state == expected, tx.state
if not member:
    assert order.partner_shipping_id.street == '11 Sample Rd'
    assert order.partner_invoice_id.street == '22 Sample Rd'
if expected == 'authorized':
    assert order.state == 'sale' and order.picking_ids
else:
    assert order.state in ('draft', 'sent') and not order.picking_ids, order.state

if scenario == 'registered':
    tx.action_void()
    process()
    assert tx.state == 'cancel', tx.state
elif scenario in ('capture', 'partial'):
    action = tx.action_capture()
    wizard = env[action['res_model']].with_context(**action['context']).create({})
    if scenario == 'partial':
        wizard.amount_to_capture = 10
    wizard.action_capture()
    process()
    print('Capture', tx.state, [(c.state, c.amount) for c in tx.child_transaction_ids])
    if scenario == 'partial':
        assert tx.state == 'authorized'
        assert tx.child_transaction_ids.state == 'done' and tx.child_transaction_ids.amount == 10
        tx.action_void()
        process()
        assert any(c.state == 'cancel' and c.amount == 26.2 for c in tx.child_transaction_ids)
    else:
        assert tx.state == 'done'
        tx.action_refund(amount_to_refund=5)
        tx.action_refund(amount_to_refund=31.2)
        process()
        refunds = tx.child_transaction_ids.filtered(lambda c: c.operation == 'refund')
        assert sorted(refunds.mapped('amount')) == [-31.2, -5]
        assert all(c.state == 'done' for c in refunds)
# Verify the committed records without competing with Odoo's background jobs.
env.cr.commit()
env.invalidate_all()
assert tx.state == {'registered': 'cancel', 'capture': 'done', 'partial': 'done'}.get(scenario, expected)
assert (order.state == 'sale') == (expected == 'authorized')
children = sorted((c.state, c.amount) for c in tx.child_transaction_ids)
assert children == {
    'registered': [('cancel', 26.2)],
    'capture': [('done', -31.2), ('done', -5), ('done', 36.2)],
    'partial': [('cancel', 26.2), ('done', 10)],
}.get(scenario, []), children
print('VERIFIED', order.name, order.state, tx.state, children)
