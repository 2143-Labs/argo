import logging
from datetime import timedelta

import psycopg2
import requests

from odoo import fields, models
from odoo.exceptions import ValidationError
from odoo.tools import SQL

from .sale_order import COMMITTED, PaymentUnavailable, _paypal_capture

_logger = logging.getLogger(__name__)

# Seconds to connect and to answer. The storefront's backend gives up after 10.
PAYPAL_TIMEOUT = (3, 8)
# How long the cron looks for a capture whose answer never reached us.
PAYPAL_WATCH_DRAFT = timedelta(days=1)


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

    # PayPal. Odoo's payment_paypal keeps the settings, fetches the access token and
    # creates the order. Its webhook and its capture route are not used: they mark an
    # order as paid while PayPal still holds the money.

    def _sunspot_paypal_request(self, method, path, key=None):
        """Call PayPal and return (HTTP status, decoded answer).

        A refusal (4xx) is the caller's to interpret. `key` makes PayPal answer a
        repeated request with the result of the first.
        """
        self.ensure_one()
        provider = self.provider_id
        try:
            headers = {
                "Authorization": "Bearer %s" % provider._paypal_fetch_access_token(),
                "Content-Type": "application/json",
                "Prefer": "return=representation",
            }
            if key:
                headers["PayPal-Request-Id"] = key
            response = requests.request(
                method,
                provider._paypal_get_api_url() + path,
                headers=headers,
                timeout=PAYPAL_TIMEOUT,
            )
            status, body = response.status_code, response.json()
        except (ValidationError, requests.RequestException) as error:
            _logger.warning(
                "sunspot_shop: PayPal %s for %s: %s", method, self.reference, type(error).__name__
            )
            raise PaymentUnavailable() from error
        if status in (401, 429) or status >= 500:
            _logger.warning(
                "sunspot_shop: PayPal %s for %s: HTTP %s", method, self.reference, status
            )
            raise PaymentUnavailable()
        return status, body

    def _sunspot_paypal_apply(self, capture):
        """Move this transaction to the state of its PayPal capture."""
        self.ensure_one()
        status = capture["status"]
        if status in ("DECLINED", "FAILED"):
            self._set_canceled()
            return
        if status in ("REFUNDED", "PARTIALLY_REFUNDED"):
            status = "COMPLETED"  # it was paid; refunds are made and booked by hand
        self._handle_notification_data(
            "paypal",
            {
                "reference_id": self.reference,
                "id": capture["id"],
                "txn_type": "CAPTURE",
                "status": status,
                "amount": capture["amount"],
                "pending_reason": (capture.get("status_details") or {}).get("reason"),
            },
        )

    def _sunspot_paypal_sync(self):
        """Read this attempt back from PayPal and apply any payment found.

        Returns "CAPTURED", "GONE", or the status of a PayPal order without payment.
        """
        self.ensure_one()
        # Applying a capture replaces the order's id with the capture's.
        captured = self.state == "pending"
        status, body = self._sunspot_paypal_request(
            "GET",
            "/v2/%s/%s"
            % ("payments/captures" if captured else "checkout/orders", self.provider_reference),
        )
        if status == 404:
            return "GONE"
        if status >= 400:
            _logger.warning("sunspot_shop: PayPal GET for %s: HTTP %s", self.reference, status)
            raise PaymentUnavailable()
        capture = body if captured else _paypal_capture(body)
        if not capture:
            return body["status"]
        self._sunspot_paypal_apply(capture)
        return "CAPTURED"

    def _cron_sunspot_paypal_sync(self):
        """Finish payments PayPal held for review, and captures whose answer was lost."""
        transactions = self.search(
            [
                ("provider_code", "=", "paypal"),
                ("provider_reference", "!=", False),
                ("sale_order_ids.is_sunspot_shop", "=", True),
                "|",
                ("state", "=", "pending"),
                "&",
                ("state", "=", "draft"),
                ("create_date", ">=", fields.Datetime.now() - PAYPAL_WATCH_DRAFT),
            ],
            order="id",
        )
        for tx in transactions:
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        SQL(
                            "SELECT 1 FROM sale_order WHERE id IN %s FOR NO KEY UPDATE NOWAIT",
                            tuple(tx.sale_order_ids.ids),
                        )
                    )
                    tx._sunspot_paypal_sync()
            except psycopg2.OperationalError:
                continue  # the customer is changing this order: next time
            except PaymentUnavailable:
                break
        if transactions.filtered(lambda tx: tx.state in COMMITTED and not tx.is_post_processed):
            self.env.ref("payment.cron_post_process_payment_tx")._trigger()
