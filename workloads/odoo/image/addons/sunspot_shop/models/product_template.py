from odoo import fields, models


class ProductTemplate(models.Model):
    _inherit = "product.template"

    # Shows who changed these in the product's log. Odoo already does it for the price.
    name = fields.Char(tracking=True)
    is_published = fields.Boolean(tracking=True)

    # Set on the products sunspot.pet sells; its page copy is keyed by this.
    sunspot_shop_slug = fields.Char(index=True, copy=False)
    sunspot_shop_sort = fields.Integer(default=100, copy=False)

    _sql_constraints = [
        (
            "sunspot_shop_slug_uniq",
            "unique(sunspot_shop_slug)",
            "Another product already uses this sunspot.pet slug.",
        )
    ]
