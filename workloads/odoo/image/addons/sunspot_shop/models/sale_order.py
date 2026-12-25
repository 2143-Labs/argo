import logging

import requests

from odoo import fields, models
from odoo.exceptions import ValidationError
from odoo.tools import SQL

from odoo.addons.payment import utils as payment_utils
from odoo.addons.payment_stripe import const as stripe_const

_logger = logging.getLogger(__name__)

# Odoo states of a transaction whose money is on its way or here.
COMMITTED = ("pending", "authorized", "done")
# Stripe statuses of the same (payment_stripe/const.py STATUS_MAPPING).
INTENT_COMMITTED = ("processing", "requires_capture", "succeeded")


class PaymentInProgress(Exception):
    """The order is being paid, or was: it must not change any more."""


class PaymentUnavailable(Exception):
    """Stripe did not answer, or refused the request."""


class SaleOrder(models.Model):
    _inherit = "sale.order"

    # Orders made by the storefront API. It never reads or changes any other
    # order, even when it is given a valid portal token.
    is_sunspot_shop = fields.Boolean(readonly=True, copy=False)

    def _sunspot_payments(self):
        """The customer's payment attempts, oldest first (no refunds)."""
        return self.transaction_ids.filtered(
            lambda tx: tx.operation == "online_direct"
        ).sorted("id")

    def _sunspot_is_open(self):
        """Whether this is still a cart, not an order being paid or paid.

        Odoo confirms a paid order from a cron job, so for some minutes a paid
        order is still a draft.
        """
        return self.state == "draft" and not self._sunspot_payments().filtered(
            lambda tx: tx.state in COMMITTED
        )

    def _sunspot_lock(self):
        """Serialise payment and cart changes of one order (as website_sale does)."""
        self.env.cr.execute(
            SQL("SELECT 1 FROM sale_order WHERE id = %s FOR NO KEY UPDATE NOWAIT", self.id)
        )

    def _sunspot_stripe(self, tx, endpoint, **kwargs):
        try:
            return tx.provider_id._stripe_make_request(endpoint, **kwargs)
        except (ValidationError, requests.RequestException) as error:
            _logger.warning("sunspot_shop: Stripe request for %s failed", tx.reference)
            raise PaymentUnavailable() from error

    def _sunspot_intent(self, tx):
        return self._sunspot_stripe(
            tx,
            "payment_intents/%s" % tx.provider_reference,
            payload={"expand[]": "payment_method"},
            method="GET",
        )

    def _sunspot_open_payments(self):
        """Attempts the customer could still pay: a declined card may be retried."""
        return self._sunspot_payments().filtered(
            lambda tx: tx.state in ("draft", "error") and tx.provider_reference
        )

    def _sunspot_release_payment(self):
        """Cancel this cart's payment attempts, at Stripe as well as here.

        Cancelling only in Odoo would leave the PaymentIntent payable from a tab
        that is still open: the customer is charged the old total, and Odoo
        refuses to move the cancelled transaction to done.
        """
        for tx in self._sunspot_open_payments():
            intent = self._sunspot_intent(tx)
            if intent["status"] in INTENT_COMMITTED:
                raise PaymentInProgress()
            if intent["status"] != "canceled":
                self._sunspot_stripe(tx, "payment_intents/%s/cancel" % intent["id"])
            tx._set_canceled(extra_allowed_states=("error",))

    def _sunspot_client_secret(self, create_transaction):
        """Client secret of the one payable intent of this order.

        `_get_processing_values` creates a new PaymentIntent on every call, so
        an attempt that is still good is read back from Stripe instead: two
        payable intents for one order could both be paid.
        """
        for tx in self._sunspot_open_payments():
            intent = self._sunspot_intent(tx)
            if intent["status"] in INTENT_COMMITTED:
                raise PaymentInProgress()
            amount = payment_utils.to_minor_currency_units(
                self.amount_total,
                self.currency_id,
                arbitrary_decimal_number=stripe_const.CURRENCY_DECIMALS.get(
                    self.currency_id.name
                ),
            )
            if intent["status"] != "canceled" and intent["amount"] == amount:
                return intent["client_secret"]
        self._sunspot_release_payment()
        tx = create_transaction()
        try:
            secret = tx._get_processing_values()["client_secret"]
        except (ValidationError, requests.RequestException) as error:
            _logger.warning("sunspot_shop: no PaymentIntent for %s", tx.reference)
            raise PaymentUnavailable() from error
        # "pi_123_secret_456" -> "pi_123", what Odoo itself stores on notification.
        tx.provider_reference = secret.split("_secret_")[0]
        return secret

    def _sunspot_sync_payment(self):
        """Read a payment that has just gone through, without waiting for the webhook.

        This is what Odoo does on its own return page (payment_stripe
        controllers/main.py stripe_return), which our customers never visit.
        """
        for tx in self._sunspot_open_payments():
            try:
                intent = self._sunspot_intent(tx)
            except PaymentUnavailable:
                continue  # the webhook will still deliver it
            if intent["status"] in INTENT_COMMITTED:
                tx._handle_notification_data(
                    "stripe",
                    {
                        "reference": tx.reference,
                        "payment_intent": intent,
                        "payment_method": intent.get("payment_method"),
                    },
                )
        if self._sunspot_payments().filtered(
            lambda tx: tx.state in COMMITTED and not tx.is_post_processed
        ):
            # Confirms the order and mails the customer, now rather than in up to
            # ten minutes.
            self.env.ref("payment.cron_post_process_payment_tx")._trigger()

    def _sunspot_status(self):
        if self.state == "cancel":
            return "cancelled"
        payments = self._sunspot_payments()
        paid = sum(payments.filtered(lambda tx: tx.state == "done").mapped("amount"))
        if payments and self.currency_id.compare_amounts(paid, self.amount_total) >= 0:
            return "paid"
        if payments.filtered(lambda tx: tx.state in COMMITTED):
            return "processing"
        return "failed" if payments[-1:].state == "error" else "unpaid"
