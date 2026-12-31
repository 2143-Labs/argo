# nonprod-post, every start (files/nonprod.sh): the Stripe sandbox, or no Stripe at all.
import os
keys = {
    'stripe_publishable_key': os.environ.get('STRIPE_PUBLISHABLE_KEY', ''),
    'stripe_secret_key': os.environ.get('STRIPE_SECRET_KEY', ''),
    'stripe_webhook_secret': os.environ.get('STRIPE_WEBHOOK_SECRET', ''),
}
stripe = env['payment.provider'].sudo().search([('code', '=', 'stripe'), ('company_id', '=', 1)], limit=1)
if (keys['stripe_publishable_key'].startswith('pk_test_')
        and keys['stripe_secret_key'].startswith('sk_test_')
        and keys['stripe_webhook_secret']):
    stripe.write({**keys, 'state': 'test', 'is_published': True})
    print('nonprod: Stripe sandbox on')
else:
    stripe.write({'state': 'disabled'})
    print('nonprod: no Stripe sandbox keys')
env.cr.commit()
