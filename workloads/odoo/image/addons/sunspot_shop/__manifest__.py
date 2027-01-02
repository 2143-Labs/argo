{
    "name": "Sunspot shop API",
    "summary": "JSON cart, checkout and payment API for the sunspot.pet storefront",
    "version": "18.0.1.5.0",
    "license": "AGPL-3",
    "author": "2143 Labs",
    "depends": ["website_sale", "payment_stripe", "payment_btcpay", "delivery", "mass_mailing"],
    "data": [
        "security/ir.model.access.csv",
        "data/mailing.xml",
        "data/mail_template.xml",
    ],
    "post_init_hook": "post_init_hook",
    "installable": True,
    "application": False,
}
