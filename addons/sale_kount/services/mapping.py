"""Map Odoo sales orders and payment transactions to Kount Payments Fraud v2 payloads.

Only data Odoo actually holds is sent. Odoo's payment providers tokenize card data in the browser,
so no PAN, BIN or last4 reaches the server: payment.type is NONE and paymentToken is omitted, as
the maintainer payment policy requires. Timestamps are omitted because the published schema's
date-time pattern conflicts with its own examples (MCP conflict "timestamp-pattern").
"""
import hashlib
import ipaddress
import json
import re

SHIPPING_METHODS = [
    (re.compile(r'same[\s-]?day', re.I), 'SAME_DAY'),
    (re.compile(r'next[\s-]?day|overnight', re.I), 'NEXT_DAY'),
    (re.compile(r'(second|2nd|two|2)[\s-]?day', re.I), 'SECOND_DAY'),
    (re.compile(r'express|priority', re.I), 'EXPRESS'),
]

TX_STATE_TO_STATUS = {
    'pending': 'PENDING',
    'authorized': 'AUTHORIZED',
    'done': 'CAPTURED',
    'cancel': 'CANCELED',
    'error': 'ERROR',
}


def minor_units(amount, currency):
    return str(int(round((amount or 0.0) * (10 ** currency.decimal_places))))


def _clean(value, limit=255):
    text = (value or '').strip() if isinstance(value, str) else ''
    return text[:limit] or None


def _compact(data):
    """Drop None/empty values recursively so optional fields are omitted, not null."""
    if isinstance(data, dict):
        result = {}
        for key, value in data.items():
            value = _compact(value)
            if value not in (None, '', [], {}):
                result[key] = value
        return result
    if isinstance(data, list):
        return [v for v in (_compact(i) for i in data) if v not in (None, '', [], {})]
    return data


def split_name(name):
    parts = (name or '').strip().split()
    if not parts:
        return {}
    if len(parts) == 1:
        return {'first': parts[0][:64]}
    return {'first': ' '.join(parts[:-1])[:64], 'family': parts[-1][:64]}


def e123_phone(phone, country):
    """Phone in E.123 international form (+CC...), or None when it is not a possible number for its
    country: invalid input is left out rather than sent to Kount. Validating it is the checkout's job."""
    if not phone:
        return None
    try:
        import phonenumbers
    except ImportError:
        return None
    try:
        parsed = phonenumbers.parse(phone, (country.code or '').upper() or None)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_possible_number(parsed):
        return None
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def kount_datetime(value):
    """UTC ISO 8601 with milliseconds, as Kount's date-time fields expect: 2019-08-24T14:15:22.000Z.
    Odoo stores datetimes as naive UTC."""
    if not value:
        return None
    return value.strftime('%Y-%m-%dT%H:%M:%S.') + f'{value.microsecond // 1000:03d}Z'


def build_account(order):
    """The registered user who placed the order, or None for a guest checkout. creationDateTime is
    when the user's account (res.users) was created, never the order date."""
    user = order.partner_id.user_ids[:1]
    if not user or user._is_public():
        return None
    return {
        'id': str(user.id),
        'username': _clean(user.login, 64),
        'creationDateTime': kount_datetime(user.create_date),
        'accountIsActive': bool(user.active),
    }


def address(partner):
    return {
        'line1': _clean(partner.street),
        'line2': _clean(partner.street2),
        'city': _clean(partner.city),
        'region': _clean(partner.state_id.code),
        'countryCode': _clean(partner.country_id.code),
        'postalCode': _clean(partner.zip),
    }


def person(partner):
    return {
        'name': split_name(partner.name or partner.parent_id.name),
        'emailAddress': _clean(partner.email),
        'phoneNumber': e123_phone(partner.phone or partner.parent_id.phone,
                                  partner.country_id or partner.parent_id.country_id),
        'address': address(partner),
    }


def public_ipv4(value):
    try:
        ip = ipaddress.ip_address((value or '').strip())
    except ValueError:
        return None
    if ip.version != 4 or not ip.is_global:
        return None
    return str(ip)


def shipping_method(carrier):
    name = carrier.name or ''
    for pattern, method in SHIPPING_METHODS:
        if pattern.search(name):
            return method
    return 'STANDARD'


def item_id(line):
    return str(line.product_id.id)


def product_lines(order):
    return order.order_line.filtered(
        lambda l: not l.display_type and not l.is_delivery and l.product_id and l.product_uom_qty > 0)


def build_items(order):
    currency = order.currency_id
    items = []
    for line in product_lines(order):
        product = line.product_id
        categories = product.public_categ_ids or product.product_tmpl_id.public_categ_ids
        quantity = line.product_uom_qty
        items.append({
            'id': item_id(line),
            'name': _clean(product.display_name, 255),
            'description': _clean(line.name, 255),
            'price': minor_units(line.price_reduce_taxexcl, currency),
            'quantity': int(quantity) if float(quantity).is_integer() else int(round(quantity)),
            'category': _clean(categories[:1].name),
            'sku': _clean(product.default_code),
            'isDigital': False,
            'isService': product.type == 'service',
        })
    return items


def build_fulfillment(order):
    lines = product_lines(order)
    physical = lines.filtered(lambda l: l.product_id.type != 'service')
    if not physical:
        return []
    shipping_amount = sum(order.order_line.filtered('is_delivery').mapped('price_subtotal'))
    carrier = order.carrier_id
    return [{
        'type': 'SHIPPED',
        'status': 'PENDING',
        'shipping': {
            'amount': minor_units(shipping_amount, order.currency_id),
            'method': shipping_method(carrier) if carrier else None,
            'provider': 'FBM',
        },
        'recipientPerson': person(order.partner_shipping_id),
        'items': [{'id': item_id(l), 'quantity': int(round(l.product_uom_qty))} for l in physical],
    }]


def build_evaluation_payload(order, tx, attempt_id, *, channel='', device_session_id=None,
                             user_ip=None):
    currency = tx.currency_id
    lines = product_lines(order)
    subtotal = sum(lines.mapped('price_subtotal'))
    tax = order.amount_tax
    payload = {
        'merchantOrderId': order.name,
        'channel': channel or None,
        'deviceSessionId': device_session_id or None,
        'userIp': public_ipv4(user_ip),
        'account': build_account(order),
        'items': build_items(order),
        'fulfillment': build_fulfillment(order),
        'transactions': [{
            'processor': _clean((tx.provider_id.code or '').upper(), 64),
            'payment': {'type': 'NONE'},
            'subtotal': minor_units(subtotal, currency),
            'orderTotal': minor_units(tx.amount, currency),
            'currency': currency.name,
            'tax': {'isTaxable': bool(tax), 'taxAmount': minor_units(tax, currency),
                    'taxableCountryCode': _clean(order.partner_shipping_id.country_id.code)},
            'billedPerson': person(order.partner_invoice_id),
            'merchantTransactionId': attempt_id,
            'items': [{'id': item_id(l), 'quantity': int(round(l.product_uom_qty))} for l in lines],
        }],
    }
    return _compact(payload)


def payload_fingerprint(payload):
    """Stable hash of the order content, excluding attempt-specific identifiers."""
    stripped = json.loads(json.dumps(payload))
    for transaction in stripped.get('transactions', []):
        transaction.pop('merchantTransactionId', None)
    return hashlib.sha256(json.dumps(stripped, sort_keys=True).encode()).hexdigest()


def authorization_update(kount_transaction_id, tx_state, merchant_order_id):
    """PATCH body reporting the provider authorization outcome of the screened transaction."""
    transaction = {'transactionId': kount_transaction_id,
                   'transactionStatus': TX_STATE_TO_STATUS.get(tx_state)}
    if tx_state in ('authorized', 'done'):
        transaction['authorizationStatus'] = {'authResult': 'APPROVED'}
    elif tx_state == 'error':
        transaction['authorizationStatus'] = {'authResult': 'ERROR'}
    return _compact({'merchantOrderId': merchant_order_id, 'transactions': [transaction]})


def status_update(kount_transaction_id, status, merchant_order_id, *, voided=None, refunded=None,
                  currency=None):
    reversal = {}
    if voided is not None:
        reversal['voidedAmount'] = minor_units(voided, currency)
    if refunded is not None:
        reversal['refundAmount'] = minor_units(abs(refunded), currency)
    transaction = {'transactionId': kount_transaction_id, 'transactionStatus': status,
                   'reversals': [reversal] if reversal else None}
    return _compact({'merchantOrderId': merchant_order_id, 'transactions': [transaction]})
