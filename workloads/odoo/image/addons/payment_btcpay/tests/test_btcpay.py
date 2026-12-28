import os
import time
from datetime import timedelta
from unittest.mock import patch

import requests

from odoo import fields
from odoo.fields import Command
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

from odoo.addons.payment_btcpay.models.payment_provider import BtcpayUnavailable

from .common import patch_btcpay

ENV = {"BTCPAY_URL": "http://btcpay/", "BTCPAY_STORE_ID": "store", "BTCPAY_API_KEY": "s3cret"}


@tagged("post_install", "-at_install")
class TestBtcpay(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(patch.dict(os.environ, ENV))
        cls.provider = cls.env.ref("payment_btcpay.payment_provider_btcpay")
        cls.provider.state = "test"
        cls.partner = cls.env["res.partner"].create({"name": "Ada", "email": "ada@example.com"})
        cls.product = cls.env["product.product"].create({"name": "Collar", "list_price": 120})

    def attempt(self):
        """A 120 USD order with one Monero attempt: 1.2 XMR."""
        order = self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "order_line": [
                    Command.create(
                        {"product_id": self.product.id, "price_unit": 120, "tax_id": [Command.clear()]}
                    )
                ],
            }
        )
        tx = self.env["payment.transaction"].create(
            {
                "provider_id": self.provider.id,
                "payment_method_id": self.env.ref("payment_btcpay.payment_method_monero").id,
                "amount": order.amount_total,
                "currency_id": order.currency_id.id,
                "partner_id": self.partner.id,
                "operation": "online_direct",
                "sale_order_ids": [Command.set(order.ids)],
            }
        )
        tx._btcpay_create_invoice()
        return tx

    def activities(self, tx):
        return tx.sale_order_ids.activity_ids.filtered(lambda a: a.summary == "Check a Monero payment")

    def test_shipped_switched_off(self):
        self.assertEqual(self.provider.payment_method_ids.mapped("code"), ["monero"])
        self.assertTrue(self.env["account.payment.method"].search([("code", "=", "btcpay")]))
        self.assertFalse(self.provider.is_published)

    def test_odoo_pages_never_offer_it(self):
        for state in ("test", "enabled"):
            self.provider.write({"state": state, "is_published": True})
            providers = self.env["payment.provider"]._get_compatible_providers(
                self.env.company.id, self.partner.id, 120, currency_id=self.env.company.currency_id.id
            )
            self.assertNotIn("btcpay", providers.mapped("code"))

    def test_invoice_request(self):
        fake = patch_btcpay(self)
        tx = self.attempt()
        self.assertEqual(tx.provider_reference, "inv1")
        self.assertEqual(
            fake.invoices["inv1"]["payload"],
            {
                "amount": "120.00",
                "currency": tx.currency_id.name,
                "metadata": {"orderId": tx.reference},
                "checkout": {
                    "paymentMethods": ["XMR-CHAIN"],
                    "expirationMinutes": 15,
                    "monitoringMinutes": 1440,
                    "paymentTolerance": 0,
                },
            },
        )

    def test_a_repeated_request_uses_the_same_invoice(self):
        """Odoo rolled the transaction back and runs the request again."""
        fake = patch_btcpay(self)
        tx = self.attempt()

        def again():
            tx.provider_reference = False
            tx._btcpay_create_invoice()
            return tx.provider_reference, len(fake.invoices)

        self.assertEqual(again(), ("inv1", 1))
        fake.invoices["inv1"]["expirationTime"] = int(time.time()) + 5 * 60
        self.assertEqual(again(), ("inv2", 2))
        tx.amount = 60
        self.assertEqual(again(), ("inv3", 3))
        # Another order's invoice is never used.
        self.assertEqual(self.attempt().provider_reference, "inv4")

    def test_status_table(self):
        fake = patch_btcpay(self)
        for before, status, paid, after, review in (
            ("draft", "New", "0", "draft", False),
            ("draft", "New", "0.5", "draft", False),
            ("draft", "Processing", "1.2", "pending", False),
            ("pending", "Processing", "1.2", "pending", False),
            ("draft", "Settled", "1.2", "done", False),
            ("pending", "Settled", "1.2", "done", False),
            ("cancel", "Settled", "1.2", "cancel", True),
            ("cancel", "Processing", "1.2", "cancel", True),
            ("draft", "Expired", "0", "cancel", False),
            ("draft", "Invalid", "0", "cancel", False),
            ("cancel", "Invalid", "0", "cancel", False),
            ("draft", "Expired", "0.5", "pending", True),
            ("draft", "Invalid", "0.5", "pending", True),
            ("pending", "Invalid", "1.2", "pending", True),
            ("cancel", "Expired", "1.2", "cancel", True),
            ("cancel", "Invalid", "0.5", "cancel", True),
            ("done", "Settled", "1.2", "done", False),
        ):
            with self.subTest(before=before, status=status, paid=paid):
                tx = self.attempt()
                tx.state = before
                fake.pay(tx.provider_reference, paid, status)
                for _again in range(2):
                    tx._btcpay_sync()
                    self.assertEqual((tx.state, tx.btcpay_needs_review), (after, review))
                    self.assertEqual(len(self.activities(tx)), int(review))
                self.assertEqual(tx.btcpay_paid, False if paid == "0" else paid)

    def test_staff_settle_a_part_payment(self):
        fake = patch_btcpay(self)
        tx = self.attempt()
        fake.pay("inv1", "0.5", "Expired")
        self.env["payment.transaction"]._cron_btcpay_sync()
        self.assertEqual((tx.state, tx.btcpay_needs_review), ("pending", True))
        fake.invoices["inv1"]["status"] = "Settled"
        self.env["payment.transaction"]._cron_btcpay_sync()
        self.assertEqual(tx.state, "done")

    def test_release(self):
        fake = patch_btcpay(self)
        tx = self.attempt()
        self.assertTrue(tx._btcpay_release())
        self.assertEqual((tx.state, fake.payable()), ("cancel", []))
        for paid, status in (("0.1", "New"), ("1.2", "Processing"), ("1.2", "Settled")):
            tx = self.attempt()
            fake.pay(tx.provider_reference, paid, status)
            self.assertFalse(tx._btcpay_release())
            self.assertEqual(fake.invoices[tx.provider_reference]["status"], status)

    def test_cron(self):
        fake = patch_btcpay(self)
        paid, late, old, settled_by_cancelling = (self.attempt() for _ in range(4))
        for tx in late, old:
            tx._btcpay_release()
        old.last_state_change = fields.Datetime.now() - timedelta(days=3)
        fake.pay(settled_by_cancelling.provider_reference, "0.5", "Expired")
        self.env["payment.transaction"]._cron_btcpay_sync()
        settled_by_cancelling.sale_order_ids.state = "cancel"
        seen = []
        original = fake.request
        fake.request = lambda provider, method, path, payload=None: (
            seen.append(path.split("/")[1]),
            original(provider, method, path, payload),
        )[1]
        fake.pay(paid.provider_reference, "1.2", "Settled")
        fake.pay(late.provider_reference, "1.2")
        fake.pay(old.provider_reference, "1.2")
        post_processing = self.env.ref("payment.cron_post_process_payment_tx")
        triggers = [("cron_id", "=", post_processing.id)]
        before = self.env["ir.cron.trigger"].search_count(triggers)
        self.env["payment.transaction"]._cron_btcpay_sync()
        self.assertEqual(self.env["ir.cron.trigger"].search_count(triggers), before + 1)
        self.assertEqual(set(seen), {paid.provider_reference, late.provider_reference})
        self.assertEqual(paid.state, "done")
        self.assertEqual((late.state, late.btcpay_needs_review), ("cancel", True))
        # Flagged for staff: nothing more to learn from BTCPay about it.
        seen.clear()
        self.env["payment.transaction"]._cron_btcpay_sync()
        self.assertEqual(seen, [])

    def test_cron_stops_when_btcpay_is_down(self):
        fake = patch_btcpay(self)
        transactions = self.attempt() + self.attempt()
        fake.down = True
        self.env["payment.transaction"]._cron_btcpay_sync()
        self.assertEqual(transactions.mapped("state"), ["draft", "draft"])
        fake.down = False
        for tx in transactions:
            fake.pay(tx.provider_reference, "1.2", "Settled")
        self.env["payment.transaction"]._cron_btcpay_sync()
        self.assertEqual(transactions.mapped("state"), ["done", "done"])

    def test_request(self):
        def answer(status, body):
            response = requests.Response()
            response.status_code = status
            response._content = body
            return response

        target = "odoo.addons.payment_btcpay.models.payment_provider.requests.request"
        with patch(target, return_value=answer(200, b'{"id": 1}')) as request:
            self.assertEqual(self.provider._btcpay_request("GET", "invoices/1"), {"id": 1})
        (method, url), options = request.call_args
        self.assertEqual((method, url), ("GET", "http://btcpay/api/v1/invoices/1"))
        self.assertEqual(options["headers"], {"Authorization": "token s3cret"})
        self.assertIs(options["allow_redirects"], False)
        self.assertTrue(options["timeout"])
        logger = "odoo.addons.payment_btcpay.models.payment_provider"
        for outcome in (
            {"return_value": answer(302, b"{}")},
            {"return_value": answer(401, b'{"message": "private"}')},
            {"return_value": answer(200, b"<html>")},
            {"side_effect": requests.ConnectTimeout("private")},
        ):
            with patch(target, **outcome), self.assertLogs(logger) as logs:
                with self.assertRaises(BtcpayUnavailable):
                    self.provider._btcpay_request("GET", "invoices/1")
            self.assertNotIn("s3cret", "".join(logs.output))
            self.assertNotIn("private", "".join(logs.output))
        for name in ENV:
            with patch.dict(os.environ, {name: ""}), patch(target) as request:
                with self.assertRaises(BtcpayUnavailable):
                    self.attempt()
                request.assert_not_called()

    def test_no_address(self):
        """The node was away: BTCPay makes an invoice nobody can pay."""
        fake = patch_btcpay(self)
        tx = self.attempt()
        original = fake.request
        for methods in ([], [{"paymentMethodId": "XMR-CHAIN", "destination": None}]):
            fake.request = lambda provider, method, path, payload=None, methods=methods: (
                methods
                if path.endswith("/payment-methods")
                else original(provider, method, path, payload)
            )
            with self.assertRaises(BtcpayUnavailable):
                tx._btcpay_fetch()

    @mute_logger("odoo.addons.mail.models.mail_mail")
    def test_books(self):
        fake = patch_btcpay(self)
        tx = self.attempt()
        fake.pay("inv1", "1.2", "Settled")
        tx._btcpay_sync()
        tx._post_process()
        self.assertEqual(tx.sale_order_ids.state, "sale")
        self.assertEqual(tx.payment_id.amount, 120)
        self.assertEqual(tx.payment_id.payment_method_line_id.payment_provider_id, self.provider)
