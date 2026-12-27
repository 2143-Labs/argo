import logging
import os
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import psycopg2
from markupsafe import Markup

from odoo import fields, models
from odoo.tools import SQL

from .payment_provider import BtcpayUnavailable

_logger = logging.getLogger(__name__)

METHOD = "XMR-CHAIN"
PRICE_MINUTES = 15
# How long BTCPay, and the cron here, keep watching an address after its price expired.
MONITORING_MINUTES = 24 * 60
# An invoice left over from a rolled back request is used if its price still
# holds for at least this long.
REUSE_SECONDS = 10 * 60
WATCH_CANCELLED = timedelta(days=2)


def _xmr(value):
    """An XMR amount as BTCPay sends it: a string, never a float."""
    try:
        amount = Decimal(str(value))
    except InvalidOperation as error:
        raise BtcpayUnavailable("not an amount") from error
    if not amount.is_finite():
        raise BtcpayUnavailable("not an amount")
    return amount


def _plain(amount):
    """ "0.12", not "0.120000000000" or "1.2E-1"."""
    text = format(amount, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    # Money arrived that Odoo cannot match to the order by itself.
    btcpay_needs_review = fields.Boolean(readonly=True, copy=False)
    btcpay_paid = fields.Char("XMR received", readonly=True, copy=False)

    def _btcpay_create_invoice(self):
        self.ensure_one()
        store = os.environ.get("BTCPAY_STORE_ID")
        if not store:
            raise BtcpayUnavailable("BTCPay is not set up")
        path = "stores/%s/invoices" % store
        amount = "%.*f" % (self.currency_id.decimal_places, self.amount)
        # Odoo runs a request again after a database conflict. The transaction is
        # rolled back, the invoice at BTCPay is not: look for it first.
        query = urlencode({"orderId": self.reference, "status": "New"})
        for invoice in self.provider_id._btcpay_request("GET", "%s?%s" % (path, query)):
            if (
                (invoice.get("metadata") or {}).get("orderId") == self.reference
                and invoice["currency"] == self.currency_id.name
                and Decimal(str(invoice["amount"])) == Decimal(amount)
                and int(invoice["expirationTime"]) - time.time() > REUSE_SECONDS
            ):
                self.provider_reference = invoice["id"]
                return
        invoice = self.provider_id._btcpay_request(
            "POST",
            path,
            {
                "amount": amount,
                "currency": self.currency_id.name,
                "metadata": {"orderId": self.reference},
                "checkout": {
                    "paymentMethods": [METHOD],
                    "expirationMinutes": PRICE_MINUTES,
                    "monitoringMinutes": MONITORING_MINUTES,
                    "paymentTolerance": 0,
                },
            },
        )
        self.provider_reference = invoice["id"]

    def _btcpay_fetch(self):
        """The invoice as BTCPay sees it now; amounts are Decimal XMR."""
        self.ensure_one()
        path = "invoices/%s" % self.provider_reference
        invoice = self.provider_id._btcpay_request("GET", path)
        methods = self.provider_id._btcpay_request("GET", path + "/payment-methods")
        monero = next((m for m in methods if m.get("paymentMethodId") == METHOD), None)
        if not monero or not monero.get("destination"):
            # The node or the wallet was away when the invoice was made.
            raise BtcpayUnavailable("the invoice has no Monero address")
        return {
            "status": invoice["status"],
            "expires_at": int(invoice["expirationTime"]),
            "address": monero["destination"],
            "due": _xmr(monero["due"]),
            "paid": _xmr(monero["totalPaid"]),
            "uri": monero["paymentLink"],
        }

    def _btcpay_flag(self):
        """Ask staff to look at money that does not fit the order. Once."""
        self.ensure_one()
        if self.btcpay_needs_review:
            return
        self.btcpay_needs_review = True
        for order in self.sale_order_ids:
            order.activity_schedule(
                "mail.mail_activity_data_todo",
                user_id=self.env.ref("base.user_admin").id,
                summary="Check a Monero payment",
                note=Markup(
                    "Monero received that does not match this order: check invoice %s in BTCPay."
                )
                % self.provider_reference,
            )

    def _btcpay_sync(self):
        """Apply the invoice's state to this transaction and return the invoice."""
        self.ensure_one()
        invoice = self._btcpay_fetch()
        status, received = invoice["status"], invoice["paid"] > 0
        if received and self.btcpay_paid != _plain(invoice["paid"]):
            self.btcpay_paid = _plain(invoice["paid"])
        if status == "Processing":
            if self.state == "draft":
                self._set_pending()
            elif self.state == "cancel":
                self._btcpay_flag()
        elif status == "Settled":
            if self.state == "cancel":
                self._btcpay_flag()
            elif self.state != "done":
                self._set_done()
        elif status in ("Expired", "Invalid"):
            if received:
                if self.state == "draft":
                    self._set_pending()
                if self.state != "done":
                    self._btcpay_flag()
            elif self.state in ("draft", "pending"):
                self._set_canceled()
        return invoice

    def _btcpay_release(self):
        """Make this attempt unpayable. False if the customer already sent money."""
        self.ensure_one()
        invoice = self._btcpay_sync()
        if self.state in ("pending", "done") or invoice["paid"] > 0:
            return False
        if self.state != "cancel":
            self.provider_id._btcpay_request(
                "POST",
                "invoices/%s/status" % self.provider_reference,
                {"status": "Invalid"},
            )
            self._set_canceled()
        return True

    def _btcpay_trigger_post_processing(self):
        """Confirm the order and mail the customer now, not in up to ten minutes."""
        if self.filtered(lambda tx: tx.state in ("pending", "done") and not tx.is_post_processed):
            self.env.ref("payment.cron_post_process_payment_tx")._trigger()

    def _cron_btcpay_sync(self):
        # Recently cancelled ones too: the address may still be open in a wallet.
        transactions = self.search(
            [
                ("provider_code", "=", "btcpay"),
                ("provider_reference", "!=", False),
                "|",
                ("state", "in", ("draft", "pending")),
                "&",
                "&",
                ("state", "=", "cancel"),
                ("btcpay_needs_review", "=", False),
                ("last_state_change", ">=", fields.Datetime.now() - WATCH_CANCELLED),
            ],
            order="id",
        ).filtered(
            # Staff settled the matter by cancelling the order.
            lambda tx: not (
                tx.btcpay_needs_review and set(tx.sale_order_ids.mapped("state")) == {"cancel"}
            )
        )
        for tx in transactions:
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        SQL(
                            "SELECT 1 FROM sale_order WHERE id IN %s FOR NO KEY UPDATE NOWAIT",
                            tuple(tx.sale_order_ids.ids) or (0,),
                        )
                    )
                    tx._btcpay_sync()
            except psycopg2.OperationalError:
                continue  # the customer is changing this order: next minute
            except BtcpayUnavailable:
                break
        transactions._btcpay_trigger_post_processing()
