"""Pre-authorization mapping from trusted Odoo records only."""
from decimal import Decimal, ROUND_HALF_UP
from ipaddress import ip_address


def minor(currency, amount):
    value = Decimal(str(amount)).scaleb(currency.decimal_places)
    return str(int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))


def present(**values):
    return {k: v for k, v in values.items() if v}


def person(partner):
    first, _, family = (partner.name or partner.parent_id.name or "").strip().partition(" ")
    address = present(
        line1=partner.street,
        line2=partner.street2,
        city=partner.city,
        region=partner.state_id.code,
        countryCode=partner.country_id.code,
        postalCode=partner.zip,
    )
    return present(
        name=present(first=first, family=family),
        phoneNumber=partner.phone,
        emailAddress=partner.email_normalized,
        address=address,
    )


def order_body(tx, merchant, cfg, session="", ip=""):
    currency = tx.currency_id
    payment = dict(
        payment={"type": "NONE"},
        processor="Demo",
        merchantTransactionId=merchant,
        billedPerson=person(tx.partner_id),
        orderTotal=minor(currency, tx.amount),
        currency=currency.name,
    )
    body = present(
        merchantOrderId=merchant,
        channel=cfg.channel,
        deviceSessionId=session,
        transactions=[payment],
    )
    try:
        if ip_address(ip).version == 4:
            body["userIp"] = ip
    except ValueError:
        pass
    order = tx.sale_order_ids
    invoices = tx.invoice_ids
    if not order and invoices:
        order = invoices.invoice_line_ids.sale_line_ids.order_id
    buyer = order.partner_id if len(order) == 1 else tx.partner_id
    if buyer.user_ids:
        body["account"] = {
            "id": str(buyer.id),
            "accountIsActive": any(buyer.user_ids.mapped("active")),
        }
    if invoices and (len(order) != 1 or currency.compare_amounts(order.amount_total, tx.amount)):
        # A standalone or grouped invoice can have no quote, or cover only
        # some sale lines. Do not attribute the entire cart to a deposit.
        if invoices.currency_id == currency and not currency.compare_amounts(
            sum(invoices.mapped("amount_total")), tx.amount
        ):
            lines = invoices.invoice_line_ids.filtered(lambda l: l.display_type == "product")
            shipping = lines.filtered(lambda l: any(l.sale_line_ids.mapped("is_delivery")))
            payment["subtotal"] = minor(
                currency, max(0, sum((lines - shipping).mapped("price_subtotal")))
            )
            payment["tax"] = {"taxAmount": minor(currency, sum(invoices.mapped("amount_tax")))}
            items = []
            for line in lines - shipping:
                qty = line.quantity
                if qty <= 0 or int(qty) != qty or line.price_subtotal < 0:
                    continue
                items.append(
                    present(
                        id=str(line.id),
                        name=line.product_id.display_name or line.name,
                        sku=line.product_id.default_code,
                        quantity=int(qty),
                        price=minor(currency, line.price_subtotal / qty),
                    )
                )
            if items:
                body["items"] = items
        return body
    if len(order) != 1 or order.currency_id != currency:
        return body
    delivery = order.order_line.filtered("is_delivery")
    shipping = sum(delivery.mapped("price_subtotal"))
    full = not currency.compare_amounts(order.amount_total, tx.amount)
    if full:
        payment.update(
            subtotal=minor(currency, max(0, order.amount_untaxed - shipping)),
            tax={"taxAmount": minor(currency, order.amount_tax)},
        )
    items, shipped = [], []
    for line in order.order_line - delivery:
        qty = line.product_uom_qty
        if line.display_type or qty <= 0 or qty != int(qty) or line.price_subtotal < 0:
            continue
        item = present(
            id=str(line.id),
            name=line.product_id.display_name,
            sku=line.product_id.default_code,
            category=line.product_id.categ_id.name,
            quantity=int(qty),
            price=minor(currency, line.price_subtotal / qty),
        )
        item["isService"] = line.product_id.type == "service"
        items.append(item)
        if not item["isService"]:
            shipped.append(dict(id=item["id"], quantity=item["quantity"]))
    if items:
        body["items"] = items
    if shipped:
        method = {"Ground": "STANDARD", "Priority": "EXPRESS", "Free delivery": "STANDARD"}.get(
            order.carrier_id.name
        )
        body["fulfillment"] = [
            dict(
                type="SHIPPED",
                items=shipped,
                recipientPerson=person(order.partner_shipping_id),
                shipping=present(amount=minor(currency, shipping) if full else None, method=method),
            )
        ]
    return body
