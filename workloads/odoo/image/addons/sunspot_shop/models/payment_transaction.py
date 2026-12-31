from odoo import models


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    def _stripe_prepare_payment_intent_payload(self):
        """Offer what is switched on in Stripe's dashboard, not only cards."""
        payload = super()._stripe_prepare_payment_intent_payload()
        if self.operation == "online_direct" and any(
            self.sale_order_ids.mapped("is_sunspot_shop")
        ):
            del payload["payment_method_types[]"]
            payload["automatic_payment_methods[enabled]"] = "true"
        return payload
