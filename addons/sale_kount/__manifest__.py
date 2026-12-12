{
    'name': 'Kount 360 Fraud Prevention',
    'version': '19.0.1.2.0',
    'category': 'Sales/Sales',
    'summary': 'Pre-authorization Kount 360 Payments Fraud screening for sales order payments',
    'description': """
Screens customer payments for sales orders with Kount 360 Payments Fraud v2
before the payment provider is asked to authorize them, collects device data
on storefront and portal pages, captures REVIEW payments while holding
delivery, applies verified reviewer decisions received by webhook, and reports
payment lifecycle updates back to Kount through a durable queue.
""",
    'depends': ['website_sale', 'sale_stock', 'payment'],
    'data': [
        'security/ir.model.access.csv',
        'data/ir_cron.xml',
        'views/kount_evaluation_views.xml',
        'views/kount_report_views.xml',
        'views/kount_webhook_event_views.xml',
        'views/sale_order_views.xml',
        'views/res_config_settings_views.xml',
        'views/templates.xml',
        'views/menus.xml',
    ],
    'assets': {
        'web.assets_frontend': [
            'sale_kount/static/src/js/payment_form.js',
        ],
    },
    'author': 'Store engineering',
    'license': 'LGPL-3',
    'installable': True,
}
