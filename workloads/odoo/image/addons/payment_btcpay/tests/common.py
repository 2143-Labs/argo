import time
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from odoo.addons.payment_btcpay.models.payment_provider import BtcpayUnavailable


class FakeBtcpay:
    """The part of BTCPay's API the addon relies on. 1 XMR is 100 USD."""

    def __init__(self):
        self.invoices = {}
        self.down = False

    def request(self, provider, method, path, payload=None):
        if self.down:
            raise BtcpayUnavailable("down")
        parts = path.split("/")
        if parts[0] == "stores" and method == "GET":
            query = parse_qs(urlsplit(path).query)
            return [
                invoice
                for invoice in self.invoices.values()
                if invoice["metadata"]["orderId"] in query["orderId"]
                and invoice["status"] in query["status"]
            ]
        if parts[0] == "stores":
            invoice_id = "inv%d" % (len(self.invoices) + 1)
            self.invoices[invoice_id] = {
                "id": invoice_id,
                "status": "New",
                "expirationTime": int(time.time())
                + 60 * payload["checkout"]["expirationMinutes"],
                "amount": payload["amount"],
                "currency": payload["currency"],
                "metadata": payload["metadata"],
                "payload": payload,
                "paid": Decimal(0),
            }
            return self.invoices[invoice_id]
        invoice = self.invoices[parts[1]]
        if parts[2:] == ["status"]:
            assert method == "POST"
            invoice["status"] = payload["status"]
        if parts[2:] == ["payment-methods"]:
            total = Decimal(invoice["amount"]) / 100
            due = max(total - invoice["paid"], Decimal(0))
            address = "4addr-%s-%s" % (invoice["id"], invoice["paid"])
            return [
                {
                    "paymentMethodId": "XMR-CHAIN",
                    "destination": address,
                    "due": "%.12f" % due,
                    "totalPaid": "%.12f" % invoice["paid"],
                    "paymentLink": "monero:%s?tx_amount=%s" % (address, due),
                }
            ]
        return invoice

    def payable(self):
        return [i["id"] for i in self.invoices.values() if i["status"] == "New"]

    def pay(self, invoice_id, amount, status=None):
        self.invoices[invoice_id]["paid"] += Decimal(amount)
        if status:
            self.invoices[invoice_id]["status"] = status


def patch_btcpay(test):
    fake = FakeBtcpay()
    test.patch(
        type(test.env["payment.provider"]),
        "_btcpay_request",
        lambda provider, *args, **kwargs: fake.request(provider, *args, **kwargs),
    )
    return fake
