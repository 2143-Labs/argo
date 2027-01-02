from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Send replies to labs@2143.me: sale's template is noupdate, so XML skips it."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    template = env.ref("sale.mail_template_sale_confirmation", raise_if_not_found=False)
    if template:
        template.write({"reply_to": "labs@2143.me"})
