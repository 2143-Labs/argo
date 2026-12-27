from unittest.mock import patch

import requests

from odoo import fields
from odoo.fields import Command
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.sunspot_shop.models.sale_order import PaymentUnavailable

TARGET = "odoo.addons.sunspot_shop.models.payment_transaction.requests.request"


@tagged("post_install", "-at_install")
class TestPaypalRequest(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        provider = cls.env.ref("payment.payment_provider_paypal")
        provider.write(
            {
                "paypal_email_account": "shop@example.com",
                "paypal_client_id": "client",
                "paypal_client_secret": "s3cret",
                "paypal_access_token": "t0ken",
                "paypal_access_token_expiry": fields.Datetime.add(fields.Datetime.now(), hours=8),
                "state": "test",
            }
        )
        partner = cls.env["res.partner"].create({"name": "Ada"})
        order = cls.env["sale.order"].create({"partner_id": partner.id})
        cls.tx = cls.env["payment.transaction"].create(
            {
                "provider_id": provider.id,
                "payment_method_id": cls.env.ref("payment.payment_method_paypal").id,
                "amount": 120,
                "currency_id": order.currency_id.id,
                "partner_id": partner.id,
                "operation": "online_direct",
                "provider_reference": "PP1",
                "sale_order_ids": [Command.set(order.ids)],
            }
        )

    def answer(self, status, body):
        response = requests.Response()
        response.status_code = status
        response._content = body
        return response

    def test_request(self):
        with patch(TARGET, return_value=self.answer(201, b'{"id": "PP1"}')) as request:
            result = self.tx._sunspot_paypal_request("POST", "/v2/x", key="k")
        self.assertEqual(result, (201, {"id": "PP1"}))
        (method, url), options = request.call_args
        self.assertEqual((method, url), ("POST", "https://api-m.sandbox.paypal.com/v2/x"))
        self.assertEqual(options["headers"]["Authorization"], "Bearer t0ken")
        self.assertEqual(options["headers"]["PayPal-Request-Id"], "k")
        self.assertTrue(options["timeout"])
        # A refusal is for the caller to interpret.
        with patch(TARGET, return_value=self.answer(422, b'{"name": "X"}')) as request:
            self.assertEqual(
                self.tx._sunspot_paypal_request("GET", "/v2/x"), (422, {"name": "X"})
            )
        self.assertNotIn("PayPal-Request-Id", request.call_args[1]["headers"])

    def test_no_usable_answer(self):
        logger = "odoo.addons.sunspot_shop.models.payment_transaction"
        for outcome in (
            {"return_value": self.answer(401, b'{"private": 1}')},
            {"return_value": self.answer(429, b'{"private": 1}')},
            {"return_value": self.answer(503, b'{"private": 1}')},
            {"return_value": self.answer(200, b"<html>private")},
            {"side_effect": requests.ConnectTimeout("private")},
        ):
            with patch(TARGET, **outcome), self.assertLogs(logger) as logs:
                with self.assertRaises(PaymentUnavailable):
                    self.tx._sunspot_paypal_request("GET", "/v2/x")
            self.assertNotIn("t0ken", "".join(logs.output))
            self.assertNotIn("private", "".join(logs.output))

    def test_sync_reads_an_unexpected_refusal_as_unavailable(self):
        with patch(TARGET, return_value=self.answer(403, b"{}")):
            with self.assertRaises(PaymentUnavailable):
                self.tx._sunspot_paypal_sync()
        with patch(TARGET, return_value=self.answer(404, b"{}")):
            self.assertEqual(self.tx._sunspot_paypal_sync(), "GONE")
        self.assertEqual(self.tx.state, "draft")
