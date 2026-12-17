"""Run inside odoo shell with an exclusive setup window."""
import os
from odoo import Command
from odoo.tools import BinaryBytes, file_open

env = env(context=dict(env.context, no_reset_password=True, tracking_disable=True))
us = env.ref('base.us')
address = dict(city='Boise', zip='83702', country_id=us.id,
               phone='208-555-0142')
address['state_id'] = env['res.country.state'].search([
    ('country_id', '=', us.id), ('code', '=', 'ID')], limit=1).id


def ensure(key, model, **values):
    record = env.ref('reference_store.' + key, raise_if_not_found=False)
    if record:
        record.write(values)
    else:
        record = env[model].create(values)
        env['ir.model.data'].create(dict(module='reference_store', name=key,
                                         model=model, res_id=record.id, noupdate=True))
    return record


env.company.write(dict(address, name='Alder Office Supply', street='120 Sample Plaza',
                       email='orders@example.test', currency_id=env.ref('base.USD').id))
env.ref('base.user_admin').write(dict(login='admin@example.test', email='admin@example.test',
                                      password=os.environ['ADMIN_PASSWORD']))
params = env['ir.config_parameter']
params.set_str('web.base.url', 'http://localhost:' + os.environ['STORE_PORT'])
params.set_bool('web.base.url.freeze', True)
params.set_str('auth_signup.invitation_scope', 'b2c')
env['website'].search([], limit=1).write(dict(name='Alder Office Supply',
    homepage_url='/shop', account_on_checkout='optional', auth_signup_uninvited='b2c'))
env.ref('payment.payment_provider_demo').write(dict(is_live=False, active=True, is_published=True,
    capture_manually=True, allow_express_checkout=False, allow_tokenization=False))

# Authorize.Net in sandbox (test) mode with manual capture, listed before Demo. It is published
# only when the local .env supplies sandbox credentials; Odoo then fetches the public client key.
authorize = env.ref('payment.payment_provider_authorize')
credentials = dict(authorize_login=os.environ.get('AUTHORIZE_LOGIN_ID', ''),
                   authorize_transaction_key=os.environ.get('AUTHORIZE_TRANSACTION_KEY', ''),
                   authorize_signature_key=os.environ.get('AUTHORIZE_SIGNATURE_KEY', ''))
configured = all(credentials.values())
# ACH Direct Debit cannot be captured manually, so only cards stay enabled.
authorize.payment_method_ids.filtered(lambda m: m.code == 'ach_direct_debit').active = False
authorize.write(dict(credentials if configured else {}, is_live=False, active=True,
    is_published=configured, capture_manually=True, allow_express_checkout=False,
    allow_tokenization=False, sequence=1,
    available_currency_ids=[Command.set([env.ref('base.USD').id])]))
if configured:
    authorize.action_update_merchant_details()
    print('Authorize.Net sandbox configured for', authorize.available_currency_ids.mapped('name'))
else:
    print('Authorize.Net installed but unpublished: set AUTHORIZE_* in .env and rerun make seed')

for login, name in [('alex', 'Alex Grove'), ('sam', 'Sam Reed')]:
    email = login + '@example.test'
    user = ensure(login, 'res.users', name=name, login=email, email=email,
                  password=os.environ['SHOPPER_PASSWORD'],
                  group_ids=[Command.set([env.ref('base.group_portal').id])])
    user.partner_id.write(dict(address, street='42 Sample Lane'))
    for kind, street in [('delivery', '18 Example Park'), ('invoice', '25 Fiction Way')]:
        ensure(login + kind, 'res.partner', **address, name=name, type=kind,
               street=street, parent_id=user.partner_id.id, email=email)

tax = ensure('sales_tax', 'account.tax', name='Retail 6%', amount=6,
             amount_type='percent', type_tax_use='sale', price_include_override='tax_excluded')
categories = [ensure('cat%d' % i, 'product.public.category', name=name)
              for i, name in enumerate(['Accessories', 'Furniture', 'Storage'])]
products = [
    ('Desk Pad', 10, 0, 'desk_pad.jpg', 'Protect your writing surface and soften keyboard noise.'),
    ('Desk Organizer', 24, 0, 'desk_organizer.jpg', 'Keep pens and everyday tools within reach.'),
    ('Monitor Stand', 65, 0, 'monitor_stand.jpg', 'Raise your screen and store a keyboard below.'),
    ('Reading Lamp', 89, 0, 'product_lamp.png', 'Focused lighting for a quiet reading corner.'),
    ('Studio Chair', 245, 1, 'product_chair.jpg', 'Comfortable seating for your home office.'),
    ('Conference Chair', 175, 1, 'product_product_11-image.jpg', 'Flexible seating for meeting rooms.'),
    ('Executive Desk', 1450, 1, 'product_product_8-image.jpg', 'A spacious worktop for dual displays.'),
    ('Corner Desk', 890, 1, 'product_product_5-image.jpg', 'Make the most of a compact corner.'),
    ('Archive Cabinet', 520, 2, 'product_product_6-image.jpg', 'Organize project files and supplies.'),
    ('Storage Box', 8, 2, 'product_product_7-image.png', 'Sort small supplies by project.'),
]
location = env.ref('stock.stock_location_stock')
for i, (name, price, category, image, description) in enumerate(products):
    with file_open('product/static/img/' + image, 'rb') as stream:
        product = ensure('item%d' % i, 'product.template', name=name, list_price=price,
            public_categ_ids=[Command.set([categories[category].id])],
            description_sale=description, description_ecommerce='<p>' + description + '</p>',
            image_1920=BinaryBytes(stream.read()), is_storable=True,
            taxes_id=[Command.set([tax.id])], is_published=True)
    if name == 'Desk Organizer' and not product.attribute_line_ids:
        attr = ensure('size', 'product.attribute', name='Size')
        sizes = [ensure(key, 'product.attribute.value', name=key.title(), attribute_id=attr.id)
                 for key in ('compact', 'wide')]
        product.write(dict(attribute_line_ids=[Command.create(dict(
            attribute_id=attr.id, value_ids=[Command.set([s.id for s in sizes])]))]))
    for variant in product.product_variant_ids:
        if not env['stock.quant'].search_count([('product_id', '=', variant.id),
                                                ('location_id', '=', location.id)]):
            quant = env['stock.quant'].with_context(inventory_mode=True).create(dict(
                product_id=variant.id, location_id=location.id, inventory_quantity=500))
            quant.action_apply_inventory()

for key, name, price in [('ground', 'Ground', 5), ('priority', 'Priority', 15)]:
    service = ensure(key + '_service', 'product.product', name=name, type='service',
                     taxes_id=[Command.clear()], list_price=price)
    ensure(key, 'delivery.carrier', name=name, delivery_type='fixed', product_id=service.id,
           fixed_price=price, is_published=True, country_ids=[Command.set([us.id])])
env.cr.commit()
print('Store seeded')
