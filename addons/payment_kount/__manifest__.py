{
    "name": "Kount 360 for Alder checkout",
    "author": "Alder Office Supply",
    "version": "19.0.1.0.0",
    "license": "LGPL-3",
    "depends": [
        "payment_demo",
        "website_sale_stock",
        "sale_management",
        "delivery",
        "account_payment",
    ],
    "external_dependencies": {"python": ["cryptography", "urllib3"]},
    "data": ["views.xml", "cron.xml"],
    "assets": {"web.assets_frontend": ["payment_kount/static/src/checkout.js"]},
}
