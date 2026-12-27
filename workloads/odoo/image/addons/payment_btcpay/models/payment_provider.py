import logging
import os

import requests

from odoo import fields, models

_logger = logging.getLogger(__name__)

# Seconds to connect and to answer. The storefront's backend gives up after 10.
TIMEOUT = (3, 8)


class BtcpayUnavailable(Exception):
    """BTCPay did not answer, refused the request, or is not set up."""


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    code = fields.Selection(
        selection_add=[("btcpay", "BTCPay")], ondelete={"btcpay": "set default"}
    )

    def _get_compatible_providers(self, *args, **kwargs):
        # Odoo's own payment pages cannot show a Monero address: only the
        # storefront API offers this provider.
        providers = super()._get_compatible_providers(*args, **kwargs)
        return providers.filtered(lambda provider: provider.code != "btcpay")

    def _get_default_payment_method_codes(self):
        if self.code != "btcpay":
            return super()._get_default_payment_method_codes()
        return {"monero"}

    def _btcpay_request(self, method, path, payload=None):
        """Call BTCPay's API for this store and return the decoded answer.

        `path` is relative to /api/v1/. The settings come from the environment
        (workloads/odoo templates/deployment.yaml), never from the database.
        """
        url, key = os.environ.get("BTCPAY_URL"), os.environ.get("BTCPAY_API_KEY")
        if not url or not key:
            raise BtcpayUnavailable("BTCPay is not set up")
        try:
            response = requests.request(
                method,
                "%s/api/v1/%s" % (url.rstrip("/"), path),
                json=payload,
                headers={"Authorization": "token " + key},
                timeout=TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as error:
            _logger.warning("btcpay: %s %s: %s", method, path, type(error).__name__)
            raise BtcpayUnavailable("no answer") from error
        if response.status_code // 100 != 2:
            _logger.warning("btcpay: %s %s: HTTP %s", method, path, response.status_code)
            raise BtcpayUnavailable("HTTP %s" % response.status_code)
        try:
            return response.json()
        except ValueError as error:
            _logger.warning("btcpay: %s %s: not JSON", method, path)
            raise BtcpayUnavailable("not JSON") from error
