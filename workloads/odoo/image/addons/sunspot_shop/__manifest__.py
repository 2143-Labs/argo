{
    "name": "Sunspot shop API",
    "summary": "JSON cart, checkout and Stripe payment API for the sunspot.pet storefront",
    "version": "18.0.1.0.0",
    "license": "AGPL-3",
    "author": "2143 Labs",
    "depends": ["website_sale", "payment_stripe", "delivery"],
    "post_init_hook": "post_init_hook",
    "installable": True,
    "application": False,
}
