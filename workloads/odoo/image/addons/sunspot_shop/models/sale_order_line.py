from odoo import models


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    def _reset_price_unit(self):
        """Charge the listed price everywhere.

        Listed prices include Maryland's sales tax. Where a fiscal position maps
        that to no tax, Odoo would take the tax off the price; the store shows
        and charges the same price instead.
        """
        super()._reset_price_unit()
        if self.order_id.is_sunspot_shop:
            price = self.with_company(self.company_id)._get_display_price()
            self.update({"price_unit": price, "technical_price_unit": price})
