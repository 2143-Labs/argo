import logging
import time

import requests

from odoo import fields, models
from odoo.exceptions import ValidationError
from odoo.fields import Command
from odoo.tools import SQL, email_normalize

from odoo.addons.payment import utils as payment_utils
from odoo.addons.payment_btcpay.models.payment_provider import BtcpayUnavailable
from odoo.addons.payment_btcpay.models.payment_transaction import _plain
from odoo.addons.payment_stripe import const as stripe_const

_logger = logging.getLogger(__name__)

# Odoo states of a transaction whose money is on its way or here.
COMMITTED = ("pending", "authorized", "done")
# Stripe statuses of the same (payment_stripe/const.py STATUS_MAPPING).
INTENT_COMMITTED = ("processing", "requires_capture", "succeeded")
# PayPal order statuses in which the customer can still approve or pay.
PAYPAL_PAYABLE = ("CREATED", "PAYER_ACTION_REQUIRED", "APPROVED")


class PaymentInProgress(Exception):
    """The order is being paid, or was: it must not change any more."""


class PaymentUnavailable(Exception):
    """Stripe, PayPal or BTCPay did not answer, or refused the request."""


def _paypal_capture(order):
    """The payment inside a PayPal order, or None if it was never captured."""
    units = order.get("purchase_units") or [{}]
    captures = (units[0].get("payments") or {}).get("captures") or [None]
    return captures[0]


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
        return self.state == "draft" and not self._sunspot_has_money()

    def _sunspot_has_money(self):
        """Whether money for this order is on its way, here, or waiting for staff."""
        return bool(
            self._sunspot_payments().filtered(
                lambda tx: tx.state in COMMITTED or tx.btcpay_needs_review
            )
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

    def _sunspot_open_payments(self, code=None):
        """Attempts the customer could still pay: a declined card may be retried."""
        return self._sunspot_payments().filtered(
            lambda tx: tx.state in ("draft", "error")
            and tx.provider_reference
            and code in (None, tx.provider_code)
        )

    def _sunspot_release_payment(self):
        """Cancel this cart's payment attempts, at Stripe or BTCPay as well as here.

        PayPal needs no call: only our own capture route can take that money.

        Cancelling only in Odoo would leave the PaymentIntent payable from a tab
        that is still open: the customer is charged the old total, and Odoo
        refuses to move the cancelled transaction to done.
        """
        for tx in self._sunspot_open_payments("btcpay"):
            try:
                released = tx._btcpay_release()
            except BtcpayUnavailable as error:
                raise PaymentUnavailable() from error
            if not released:
                raise PaymentInProgress()
        for tx in self._sunspot_open_payments("paypal"):
            tx._sunspot_paypal_sync()
            if tx.state in COMMITTED:
                raise PaymentInProgress()
            if tx.state != "cancel":
                tx._set_canceled(extra_allowed_states=("error",))
        for tx in self._sunspot_open_payments("stripe"):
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
        for tx in self._sunspot_open_payments("stripe"):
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

    def _sunspot_paypal_provider(self):
        """The PayPal provider, if the shop may offer it.

        Not a sandbox PayPal on a live store: it would give the goods away.
        """
        providers = self.env["payment.provider"].search(
            [
                ("code", "in", ("paypal", "stripe")),
                ("state", "in", ("test", "enabled")),
                ("is_published", "=", True),
                ("company_id", "=", self.company_id.id),
            ]
        )
        paypal = providers.filtered(lambda provider: provider.code == "paypal")[:1]
        if paypal.state == "test" and "enabled" in (providers - paypal).mapped("state"):
            return paypal.browse()
        return paypal

    def _sunspot_paypal_order(self, create_transaction):
        """Id of the one payable PayPal order of this order, new or still good."""
        for tx in self._sunspot_open_payments("paypal"):
            status = tx._sunspot_paypal_sync()
            if tx.state in COMMITTED:
                raise PaymentInProgress()
            if status in PAYPAL_PAYABLE and not self.currency_id.compare_amounts(
                tx.amount, self.amount_total
            ):
                return tx.provider_reference
        self._sunspot_release_payment()
        tx = create_transaction()
        try:
            tx.provider_reference = tx._get_processing_values()["order_id"]
        except (ValidationError, requests.RequestException) as error:
            _logger.warning("sunspot_shop: no PayPal order for %s", tx.reference)
            raise PaymentUnavailable() from error
        return tx.provider_reference

    def _sunspot_paypal_capture(self):
        """Take the money the customer has just approved at PayPal.

        Returns "captured", "declined", or None without an attempt to capture.
        """
        tx = self._sunspot_open_payments("paypal")[-1:]
        if not tx:
            return None
        status, body = tx._sunspot_paypal_request(
            "POST",
            "/v2/checkout/orders/%s/capture" % tx.provider_reference,
            key=payment_utils.generate_idempotency_key(tx, scope="sunspot_capture"),
        )
        capture = _paypal_capture(body) if status < 300 else None
        if capture:
            tx._sunspot_paypal_apply(capture)
        else:
            tx._sunspot_paypal_sync()  # it may have been captured before
        if tx.state in COMMITTED:
            self.env.ref("payment.cron_post_process_payment_tx")._trigger()
            return "captured"
        if tx.state != "cancel":
            tx._set_canceled(extra_allowed_states=("error",))
        return "declined"

    def _sunspot_monero_provider(self):
        """The BTCPay provider, if this customer may pay with Monero.

        In test mode only staff may: the coins are real there too.
        """
        provider = self.env["payment.provider"].search(
            [
                ("code", "=", "btcpay"),
                ("state", "in", ("test", "enabled")),
                ("company_id", "=", self.company_id.id),
            ],
            limit=1,
        )
        if provider.state == "test":
            email = email_normalize(self.partner_id.email)
            staff = self.env["res.users"].search([("share", "=", False)])
            addresses = {
                email_normalize(address) for address in staff.mapped("email") + staff.mapped("login")
            }
            if not email or email not in addresses:
                return provider.browse()
        return provider

    def _sunspot_crypto_values(self, invoice):
        """What the storefront needs to show an unpaid BTCPay invoice."""
        return {
            "address": invoice["address"],
            "amount_due": _plain(invoice["due"]),
            "amount_paid": _plain(invoice["paid"]),
            "currency": "XMR",
            "uri": invoice["uri"],
            "expires_at": invoice["expires_at"],
            "order_total": "%.2f" % self.amount_total,
        }

    def _sunspot_crypto(self, provider):
        """The one payable Monero invoice of this order, new or still good."""
        try:
            for tx in self._sunspot_open_payments("btcpay"):
                invoice = tx._btcpay_sync()
                if (
                    invoice["status"] == "New"
                    and invoice["expires_at"] > time.time()
                    and not self.currency_id.compare_amounts(tx.amount, self.amount_total)
                ):
                    return self._sunspot_crypto_values(invoice)
            if self._sunspot_has_money():
                raise PaymentInProgress()
            self._sunspot_release_payment()
            tx = self._sunspot_monero_transaction(provider)
            tx._btcpay_create_invoice()
            return self._sunspot_crypto_values(tx._btcpay_fetch())
        except BtcpayUnavailable as error:
            raise PaymentUnavailable() from error

    def _sunspot_monero_transaction(self, provider):
        """What PaymentPortal._create_transaction does, which refuses a provider
        that is not published. In test mode this one is not.
        """
        Transaction = self.env["payment.transaction"]
        orders = [Command.set(self.ids)]
        tx = Transaction.create(
            {
                "provider_id": provider.id,
                "payment_method_id": provider.payment_method_ids[:1].id,
                "reference": Transaction._compute_reference("btcpay", sale_order_ids=orders),
                "amount": self.amount_total,
                "currency_id": self.currency_id.id,
                "partner_id": self.partner_invoice_id.id,
                "operation": "online_direct",
                "sale_order_ids": orders,
            }
        )
        tx._log_sent_message()
        return tx

    def _sunspot_sync_payment(self):
        """Read a payment that has just gone through, without waiting for the webhook.

        This is what Odoo does on its own return page (payment_stripe
        controllers/main.py stripe_return), which our customers never visit.
        Returns the Monero invoice the customer can still pay, if there is one.
        """
        crypto = None
        for tx in self._sunspot_open_payments("btcpay"):
            try:
                invoice = tx._btcpay_sync()
            except BtcpayUnavailable as error:
                # Not "unpaid": the page would tell a paying customer to start over.
                raise PaymentUnavailable() from error
            if invoice["status"] == "New":
                crypto = self._sunspot_crypto_values(invoice)
        for tx in self._sunspot_open_payments("paypal"):
            tx._sunspot_paypal_sync()
        for tx in self._sunspot_open_payments("stripe"):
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
        return crypto

    def _sunspot_method(self):
        """How the customer is paying, or paid: "card", "paypal", "monero" or None."""
        payments = self._sunspot_payments().filtered(
            lambda tx: tx.state != "cancel" or tx.btcpay_needs_review
        )
        payment = (payments.filtered(lambda tx: tx.state == "done") or payments)[-1:]
        return {"stripe": "card", "paypal": "paypal", "btcpay": "monero"}.get(
            payment.provider_code
        )

    def _sunspot_status(self):
        if self.state == "cancel":
            return "cancelled"
        payments = self._sunspot_payments()
        paid = sum(payments.filtered(lambda tx: tx.state == "done").mapped("amount"))
        if payments and self.currency_id.compare_amounts(paid, self.amount_total) >= 0:
            return "paid"
        if payments.filtered("btcpay_needs_review"):
            return "review"
        if payments.filtered(lambda tx: tx.state in COMMITTED):
            return "processing"
        return "failed" if payments[-1:].state == "error" else "unpaid"
