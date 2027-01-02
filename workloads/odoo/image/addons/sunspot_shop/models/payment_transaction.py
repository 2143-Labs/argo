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

    def _process_notification_data(self, notification_data):
        """Ignore Stripe repeating that a shop payment went through.

        The webhook usually arrives just after the return page has read the same
        payment (sale.order._sunspot_sync_payment). Writing it a second time
        makes the running post-processing job fail to serialize, and Odoo then
        confirms the order only on that job's next run, up to ten minutes later.
        """
        if (
            self.provider_code == "stripe"
            and self.operation == "online_direct"
            and self.state == "done"
            and any(self.sale_order_ids.mapped("is_sunspot_shop"))
        ):
            return
        super()._process_notification_data(notification_data)
