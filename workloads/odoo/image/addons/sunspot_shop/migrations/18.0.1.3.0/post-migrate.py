from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Delete the PayPal cron: its data file was noupdate, so Odoo keeps the record."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    cron = env.ref("sunspot_shop.ir_cron_sunspot_paypal_sync", raise_if_not_found=False)
    if cron:
        action = cron.ir_actions_server_id
        cron.unlink()
        action.unlink()
