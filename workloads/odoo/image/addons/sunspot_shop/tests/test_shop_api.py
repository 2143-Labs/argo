import json
import os
from unittest.mock import patch

from freezegun import freeze_time

from odoo.exceptions import ValidationError
from odoo.fields import Command
from odoo.tests import tagged
from odoo.tests.common import HttpCase
from odoo.tools import mute_logger

from odoo.addons.payment_btcpay.tests.common import patch_btcpay
from odoo.addons.sunspot_shop.models.sale_order import PaymentUnavailable

API = "/sunspot-shop/api/v1"
KEY = "test-key"
ADDRESS = {
    "email": "ada@example.com",
    "name": "Ada Lovelace",
    "phone": "555 0100",
    "line1": "1 Main St",
    "line2": "",
    "city": "Baltimore",
    "region": "MD",
    "postal_code": "21201",
    "country": "US",
    "note": "Leave at the door",
}


class FakeStripe:
    """The part of Stripe's PaymentIntent API the addon relies on."""

    def __init__(self):
        self.intents = {}
        self.down = False

    def request(self, provider, endpoint, payload=None, method="POST", **kwargs):
        if self.down:
            raise ValidationError("Stripe: down")
        if endpoint == "customers":
            return {"id": "cus_1"}
        if endpoint == "payment_intents":
            intent_id = "pi_%d" % (len(self.intents) + 1)
            self.intents[intent_id] = {
                "id": intent_id,
                "status": "requires_payment_method",
                "amount": payload["amount"],
                "description": payload["description"],
                "client_secret": intent_id + "_secret_x",
                "payload": payload,
            }
            return self.intents[intent_id]
        _, intent_id, *action = endpoint.split("/")
        intent = self.intents[intent_id]
        if action == ["cancel"]:
            if intent["status"] in ("succeeded", "canceled"):
                raise ValidationError("Stripe: cannot cancel")
            intent["status"] = "canceled"
        return intent

    def payable(self):
        return [i for i in self.intents.values() if i["status"].startswith("requires_")]


class FakePaypal:
    """The part of PayPal's Orders API the addon relies on."""

    def __init__(self):
        self.orders = {}
        self.captures = {}
        self.outcome = "COMPLETED"  # of the next capture; None: the card is refused
        self.down = False
        self.lose_answer = False

    def create(self, provider, endpoint, json_payload=None, idempotency_key=None, **kwargs):
        if self.down:
            raise ValidationError("PayPal: down")
        assert endpoint == "/v2/checkout/orders", endpoint
        # As PayPal does: a repeated key returns the first order, whatever is asked.
        for order in self.orders.values():
            if order["key"] == idempotency_key:
                return order
        order_id = "PP%d" % (len(self.orders) + 1)
        self.orders[order_id] = {
            "id": order_id,
            "key": idempotency_key,
            "status": "PAYER_ACTION_REQUIRED",
            "purchase_units": json_payload["purchase_units"],
        }
        return self.orders[order_id]

    def request(self, tx, method, path, key=None):
        if self.down:
            raise PaymentUnavailable()
        _, _, kind, collection, *rest = path.split("/")
        if (kind, collection) == ("payments", "captures"):
            return 200, self.captures[rest[0]]
        order = self.orders.get(rest[0])
        if not order:
            return 404, {"name": "RESOURCE_NOT_FOUND"}
        if rest[1:] == ["capture"]:
            assert method == "POST" and key
            if order["status"] != "APPROVED":
                return 422, {"name": "UNPROCESSABLE_ENTITY"}
            if not self.outcome:
                return 422, {"details": [{"issue": "INSTRUMENT_DECLINED"}]}
            capture = {
                "id": "CAP-" + order["id"],
                "status": self.outcome,
                "amount": {
                    "currency_code": order["purchase_units"][0]["amount"]["currency_code"],
                    "value": "%.2f" % order["purchase_units"][0]["amount"]["value"],
                },
            }
            self.captures[capture["id"]] = capture
            order["purchase_units"][0]["payments"] = {"captures": [capture]}
            order["status"] = "COMPLETED"
            if self.lose_answer:
                raise PaymentUnavailable()
        return 200, order

    def approve(self, order_id):
        """The customer agrees in PayPal's window."""
        self.orders[order_id]["status"] = "APPROVED"


@tagged("post_install", "-at_install")
class TestSunspotShop(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        key = patch.dict(os.environ, {"SUNSPOT_SHOP_API_KEY": KEY, "BTCPAY_STORE_ID": "store"})
        # Not start(): HttpCase inspects every started patch, and fails on a dict one.
        cls.enterClassContext(key)
        cls.provider = cls.env.ref("payment.payment_provider_stripe")
        cls.provider.write(
            {
                "stripe_publishable_key": "pk_test_dummy",
                "stripe_secret_key": "dummy",
                "stripe_webhook_secret": "dummy",
                "state": "test",
                "is_published": True,
            }
        )
        cls.provider.payment_method_ids.filtered(lambda m: m.code == "card").active = True
        cls.monero = cls.env.ref("payment_btcpay.payment_provider_btcpay")
        cls.paypal_provider = cls.env.ref("payment.payment_provider_paypal")
        cls.paypal_provider.write(
            {
                "paypal_email_account": "shop@example.com",
                "paypal_client_id": "paypal-client",
                "paypal_client_secret": "dummy",
            }
        )

    def setUp(self):
        super().setUp()
        self.stripe = FakeStripe()
        fake = self.stripe
        self.patch(
            type(self.env["payment.provider"]),
            "_stripe_make_request",
            lambda provider, *args, **kwargs: fake.request(provider, *args, **kwargs),
        )

        self.btcpay = patch_btcpay(self)
        self.paypal = FakePaypal()
        paypal = self.paypal
        self.patch(
            type(self.env["payment.provider"]),
            "_paypal_make_request",
            lambda provider, *args, **kwargs: paypal.create(provider, *args, **kwargs),
        )
        self.patch(
            type(self.env["payment.transaction"]),
            "_sunspot_paypal_request",
            lambda tx, *args, **kwargs: paypal.request(tx, *args, **kwargs),
        )

    def call(self, path, body=None, status=200, key=KEY):
        headers = {"X-Sunspot-Shop-Key": key} if key is not None else {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = body if isinstance(body, str) else json.dumps(body)
        response = self.url_open(API + path, data=data, headers=headers)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def variant(self, sku):
        return self.env["product.product"].search([("default_code", "=", sku)]).id

    def add(self, sku="SUN-SPOT-MESH-L", qty=1, token=None):
        return self.call(
            "/cart/update", {"token": token, "product_id": self.variant(sku), "qty": qty}
        )

    def order(self, token):
        return self.env["sale.order"].search([("access_token", "=", token)])

    def checked_out(self):
        token = self.add()["token"]
        self.call("/checkout", {"token": token, **ADDRESS})
        return token

    def test_key_is_required(self):
        self.call("/catalog", status=401, key=None)
        self.call("/catalog", status=401, key="wrong")
        self.call("/catalog", status=401, key="n\u00f6")
        with patch.dict(os.environ, {"SUNSPOT_SHOP_API_KEY": ""}):
            self.call("/catalog", status=401, key="")

    def test_catalog(self):
        catalog = self.call("/catalog")
        self.assertEqual(catalog["currency"], self.env.company.currency_id.name)
        self.assertEqual([c["code"] for c in catalog["countries"]], ["US", "GB"])
        self.assertIn({"code": "MD", "name": "Maryland"}, catalog["countries"][0]["states"])
        self.assertEqual(catalog["countries"][1]["states"], [])
        self.assertEqual(
            [
                (p["slug"], v["sku"], v["label"], v["price"])
                for p in catalog["products"]
                for v in p["variants"]
            ],
            [
                ("spot-mesh", "SUN-SPOT-MESH-S", "Small", "120.00"),
                ("spot-mesh", "SUN-SPOT-MESH-L", "Large", "120.00"),
                ("spot-global", "SUN-SPOT-GLOBAL-S", "Small", "210.00"),
                ("spot-global", "SUN-SPOT-GLOBAL-L", "Large", "210.00"),
                ("spot-beacon", "SUN-SPOT-BEACON", None, "60.00"),
                ("battery-charger", "SUN-ACC-CHARGER", None, "24.99"),
                ("spare-strap", "SUN-ACC-STRAP", None, "19.99"),
            ],
        )

    def test_unpublished_product_is_not_sold(self):
        product = self.variant("SUN-SPOT-BEACON")
        self.env["product.product"].browse(product).product_tmpl_id.is_published = False
        slugs = [p["slug"] for p in self.call("/catalog")["products"]]
        self.assertNotIn("spot-beacon", slugs)
        self.call("/cart/update", {"product_id": product, "qty": 1}, status=404)

    def test_cart(self):
        cart = self.add()
        token = cart["token"]
        self.assertTrue(token)
        line = cart["lines"][0]
        self.assertEqual((line["variant"], line["qty"]), ("Large", 1))
        self.assertEqual(cart["amount_total"], "120.00")
        cart = self.add(qty=2, token=token)
        self.assertEqual((cart["token"], cart["amount_total"]), (token, "240.00"))
        cart = self.add("SUN-ACC-STRAP", token=token)
        self.assertEqual(cart["amount_total"], "259.99")
        self.assertEqual(self.call("/cart?token=" + token), cart)
        cart = self.add(qty=0, token=token)
        self.assertEqual([x["slug"] for x in cart["lines"]], ["spare-strap"])
        cart = self.call("/cart/clear", {"token": token})
        self.assertEqual((cart["token"], cart["lines"]), (None, []))
        self.assertFalse(self.order(token))

    def test_bad_cart_requests(self):
        product = self.variant("SUN-SPOT-MESH-L")
        for qty in (-1, 100, 1.5, "1", True, None):
            error = self.call("/cart/update", {"product_id": product, "qty": qty}, status=400)
            self.assertEqual(error["field"], "qty")
        for bad in ("1", None, 0, 2**40):
            error = self.call("/cart/update", {"product_id": bad, "qty": 1}, status=400)
            self.assertEqual(error["field"], "product_id")
        for body in ("[]", "nonsense"):
            self.call("/cart/update", body, status=400)
        # Sold in Odoo, but not a sunspot.pet product.
        other = self.env["product.product"].create({"name": "Other", "is_published": True})
        self.call("/cart/update", {"product_id": other.id, "qty": 1}, status=404)

    def test_empty_cart_for_unknown_token(self):
        for path in ("/cart", "/cart?token=nope"):
            cart = self.call(path)
            self.assertEqual((cart["token"], cart["amount_total"]), (None, "0.00"))
        self.assertNotEqual(self.add(token="nope")["token"], "nope")
        self.call("/order?token=nope", status=404)

    def test_other_orders_are_out_of_reach(self):
        order = self.env["sale.order"].create(
            {
                "partner_id": self.env["res.partner"].create({"name": "Client"}).id,
                "website_id": self.env.ref("website.default_website").id,
            }
        )
        token = order._portal_ensure_token()
        self.call("/order?token=" + token, status=404)
        self.assertNotEqual(self.add(token=token)["token"], token)
        self.assertFalse(order.order_line)

    def test_checkout_validates_the_address(self):
        token = self.add()["token"]
        partners = self.env["res.partner"].search_count([])
        for field, value in (
            ("email", "nope"),
            ("email", ""),
            ("name", "  "),
            ("line1", ""),
            ("city", ""),
            ("postal_code", ""),
            ("region", "ZZ"),
            ("country", "FR"),
            ("phone", "5" * 41),
            ("note", "x" * 501),
            ("name", ["x"]),
        ):
            error = self.call(
                "/checkout", {"token": token, **ADDRESS, field: value}, status=422
            )
            self.assertEqual(error["field"], field)
        self.assertEqual(self.env["res.partner"].search_count([]), partners)
        self.call("/checkout", {"token": "nope", **ADDRESS}, status=422)
        self.add(qty=0, token=token)
        self.call("/checkout", {"token": token, **ADDRESS}, status=422)

    def test_checkout_saves_one_partner(self):
        token = self.checked_out()
        order = self.order(token)
        partner = order.partner_id
        self.assertEqual(partner, order.partner_shipping_id)
        self.assertEqual(partner, order.partner_invoice_id)
        self.assertEqual((partner.email, partner.zip), ("ada@example.com", "21201"))
        self.assertEqual(partner.state_id.code, "MD")
        self.assertEqual(order.carrier_id.name, "Standard delivery")
        self.assertIn("Leave at the door", order.note)
        # Price and address cannot be dictated by the client.
        cart = self.call(
            "/checkout",
            {
                "token": token,
                **ADDRESS,
                "country": "GB",
                "region": "Kent",
                "amount_total": "1.00",
                "partner_id": 1,
            },
        )
        self.assertEqual(cart["amount_total"], "120.00")
        self.assertEqual(len(cart["lines"]), 1)
        self.assertEqual(order.partner_id, partner)
        self.assertEqual((partner.country_id.code, partner.street2), ("GB", "Kent"))

    def test_payment_needs_an_address_and_a_provider(self):
        token = self.add()["token"]
        self.call("/payment/intent", {"token": token}, status=422)
        self.call("/checkout", {"token": token, **ADDRESS})
        self.provider.is_published = False
        self.call("/payment/intent", {"token": token}, status=503)
        self.assertFalse(self.stripe.intents)

    def test_one_payable_intent_per_order(self):
        token = self.checked_out()
        first = self.call("/payment/intent", {"token": token})
        self.assertEqual(first["amount"], "120.00")
        self.assertIs(first["test_mode"], True)
        self.assertEqual(first["publishable_key"], "pk_test_dummy")
        self.assertNotIn("dummy", json.dumps({**first, "publishable_key": None}))
        self.assertEqual(self.call("/payment/intent", {"token": token}), first)
        self.assertEqual(len(self.stripe.intents), 1)
        self.assertEqual(self.stripe.intents["pi_1"]["amount"], 12000)

    def test_changing_the_cart_or_address_cancels_the_intent_at_stripe(self):
        token = self.checked_out()
        self.call("/payment/intent", {"token": token})
        self.add(qty=2, token=token)
        self.assertEqual(self.stripe.payable(), [])
        self.assertEqual(self.call("/order?token=" + token)["status"], "unpaid")
        second = self.call("/payment/intent", {"token": token})
        self.assertEqual(second["amount"], "240.00")
        self.assertEqual([i["amount"] for i in self.stripe.payable()], [24000])
        self.call("/checkout", {"token": token, **ADDRESS})
        self.assertEqual(self.stripe.payable(), [])
        self.call("/payment/intent", {"token": token})
        self.call("/cart/clear", {"token": token})
        self.assertEqual(self.stripe.payable(), [])

    def test_paid_at_stripe_but_not_yet_here(self):
        """The webhook is late: nothing may change the order or charge again."""
        token = self.checked_out()
        self.call("/payment/intent", {"token": token})
        self.stripe.intents["pi_1"]["status"] = "succeeded"
        product = self.variant("SUN-SPOT-MESH-L")
        self.call("/cart/update", {"token": token, "product_id": product, "qty": 5}, status=409)
        self.call("/cart/clear", {"token": token}, status=409)
        self.call("/checkout", {"token": token, **ADDRESS}, status=409)
        self.call("/payment/intent", {"token": token}, status=409)
        order = self.order(token)
        self.assertEqual(order.amount_total, 120)
        status = self.call("/order?token=" + token)
        self.assertEqual((status["status"], status["paid"]), ("paid", True))
        self.assertEqual(status["email"], "ada@example.com")
        self.assertEqual(order.transaction_ids.state, "done")
        # Still a draft until the cron, yet no longer a cart.
        self.assertEqual(self.call("/cart?token=" + token)["lines"], [])
        self.call("/payment/intent", {"token": token}, status=409)
        self.assertNotEqual(self.add(token=token)["token"], token)

    @mute_logger("odoo.addons.mail.models.mail_mail")
    def test_paid_order_is_confirmed(self):
        token = self.checked_out()
        self.call("/payment/intent", {"token": token})
        self.stripe.intents["pi_1"]["status"] = "succeeded"
        self.call("/order?token=" + token)
        order = self.order(token)
        order.transaction_ids._post_process()
        self.assertEqual(order.state, "sale")
        self.assertEqual(self.call("/order?token=" + token)["status"], "paid")

    def test_processing_and_declined(self):
        token = self.checked_out()
        self.call("/payment/intent", {"token": token})
        tx = self.order(token).transaction_ids
        tx._set_error("Your card was declined.")
        self.assertEqual(self.call("/order?token=" + token)["status"], "failed")
        # The declined intent is offered again, not doubled.
        self.call("/payment/intent", {"token": token})
        self.assertEqual(len(self.stripe.intents), 1)
        self.stripe.intents["pi_1"]["status"] = "succeeded"
        self.assertEqual(self.call("/order?token=" + token)["status"], "paid")

        token = self.checked_out()
        self.call("/payment/intent", {"token": token})
        self.stripe.intents["pi_2"]["status"] = "processing"
        self.assertEqual(self.call("/order?token=" + token)["status"], "processing")

    def test_stripe_is_down(self):
        token = self.checked_out()
        self.stripe.down = True
        self.call("/payment/intent", {"token": token}, status=503)
        self.assertFalse(self.order(token).transaction_ids)
        self.stripe.down = False
        self.call("/payment/intent", {"token": token})
        self.stripe.down = True
        self.assertEqual(self.call("/order?token=" + token)["status"], "unpaid")
        product = self.variant("SUN-SPOT-MESH-L")
        self.call("/cart/update", {"token": token, "product_id": product, "qty": 2}, status=503)
        self.assertEqual(self.order(token).amount_total, 120)

    def test_stripe_chooses_the_payment_methods(self):
        token = self.checked_out()
        self.call("/payment/intent", {"token": token})
        payload = self.stripe.intents["pi_1"]["payload"]
        self.assertEqual(payload["automatic_payment_methods[enabled]"], "true")
        self.assertNotIn("payment_method_types[]", payload)
        # Any other order in this Odoo is paid as before.
        partner = self.env["res.partner"].create({"name": "Client"})
        order = self.env["sale.order"].create({"partner_id": partner.id})
        tx = self.env["payment.transaction"].create(
            {
                "provider_id": self.provider.id,
                "payment_method_id": self.env.ref("payment.payment_method_card").id,
                "amount": 10,
                "currency_id": order.currency_id.id,
                "partner_id": partner.id,
                "operation": "online_direct",
                "sale_order_ids": [Command.set(order.ids)],
            }
        )
        payload = tx._stripe_prepare_payment_intent_payload()
        self.assertEqual(payload["payment_method_types[]"], "card")
        self.assertNotIn("automatic_payment_methods[enabled]", payload)

    # PayPal

    def paypal_order(self, approved=True):
        """A checked out order whose customer has just agreed at PayPal."""
        self.paypal_provider.write({"state": "test", "is_published": True})
        token = self.checked_out()
        payment = self.call("/payment/paypal", {"token": token})
        if approved:
            self.paypal.approve(payment["order_id"])
        return token

    def test_when_paypal_is_offered(self):
        for paypal, published, stripe, offered in (
            ("disabled", False, "test", False),
            ("test", False, "test", False),
            ("test", True, "test", True),
            ("test", True, "enabled", False),
            ("enabled", True, "enabled", True),
        ):
            with self.subTest(paypal=paypal, published=published, stripe=stripe):
                self.paypal_provider.write({"state": paypal, "is_published": published})
                self.provider.state = stripe
                token = self.add()["token"]
                cart = self.call("/checkout", {"token": token, **ADDRESS})
                self.assertEqual(
                    cart["payment_methods"], ["card", "paypal"] if offered else ["card"]
                )
                if offered:
                    payment = self.call("/payment/paypal", {"token": token})
                    self.assertIs(payment["test_mode"], paypal == "test")
                else:
                    error = self.call("/payment/paypal", {"token": token}, status=503)
                    self.assertEqual(error["error"], "PayPal is not available")

    def test_one_payable_paypal_order(self):
        token = self.paypal_order(approved=False)
        first = self.call("/payment/paypal", {"token": token})
        self.assertEqual(
            first,
            {
                "client_id": "paypal-client",
                "order_id": "PP1",
                "amount": "120.00",
                "currency": self.env.company.currency_id.name,
                "test_mode": True,
            },
        )
        self.assertEqual(len(self.paypal.orders), 1)
        status = self.call("/order?token=" + token)
        self.assertEqual((status["status"], status["method"]), ("unpaid", "paypal"))
        # PayPal forgot the order: it expires after some hours.
        del self.paypal.orders["PP1"]
        self.paypal.orders["PP0"] = {"key": None}
        self.assertEqual(self.call("/payment/paypal", {"token": token})["order_id"], "PP2")

    def test_one_payable_attempt_across_all_methods(self):
        self.monero.write({"state": "enabled", "is_published": True})
        token = self.paypal_order(approved=False)
        attempts = self.order(token).transaction_ids
        for path, code in (
            ("/payment/intent", "stripe"),
            ("/payment/paypal", "paypal"),
            ("/payment/crypto", "btcpay"),
            ("/payment/paypal", "paypal"),
            ("/payment/intent", "stripe"),
        ):
            self.call(path, {"token": token})
            attempts = self.order(token).transaction_ids
            self.assertEqual(
                attempts.filtered(lambda tx: tx.state == "draft").mapped("provider_code"), [code]
            )
            self.assertEqual(len(self.stripe.payable()), int(code == "stripe"))
            self.assertEqual(len(self.btcpay.payable()), int(code == "btcpay"))
        self.assertEqual(len(attempts), 6)

    def test_cart_change_and_paypal(self):
        token = self.paypal_order()
        self.add(qty=2, token=token)
        error = self.call("/payment/paypal/capture", {"token": token}, status=422)
        self.assertIn("expired", error["error"])
        self.assertFalse(self.paypal.captures)
        payment = self.call("/payment/paypal", {"token": token})
        self.assertEqual((payment["order_id"], payment["amount"]), ("PP2", "240.00"))
        # The old window approves the old order: that takes no money.
        self.paypal.approve("PP1")
        result = self.call("/payment/paypal/capture", {"token": token})
        self.assertEqual(result, {"result": "declined"})
        self.assertFalse(self.paypal.captures)

    def test_paypal_order_of_a_rolled_back_request(self):
        """The first request failed after PayPal had made an order for the old total."""
        self.paypal_provider.write({"state": "test", "is_published": True})
        token = self.checked_out()
        create = self.paypal.create

        def lose_the_answer(*args, **kwargs):
            create(*args, **kwargs)
            raise ValidationError("PayPal: timeout")

        self.paypal.create = lose_the_answer
        with freeze_time("2027-01-01 10:00:00"):
            self.call("/payment/paypal", {"token": token}, status=503)
        self.assertFalse(self.order(token).transaction_ids)
        self.paypal.create = create
        self.add(qty=2, token=token)
        with freeze_time("2027-01-01 10:00:05"):
            payment = self.call("/payment/paypal", {"token": token})
        order = self.paypal.orders[payment["order_id"]]
        self.assertEqual(order["purchase_units"][0]["amount"]["value"], 240)

    @mute_logger("odoo.addons.mail.models.mail_mail")
    def test_paypal_is_paid(self):
        token = self.paypal_order()
        result = self.call("/payment/paypal/capture", {"token": token})
        self.assertEqual(result, {"result": "captured"})
        status = self.call("/order?token=" + token)
        self.assertEqual((status["status"], status["method"]), ("paid", "paypal"))
        order = self.order(token)
        order.transaction_ids._post_process()
        self.assertEqual((order.state, order.transaction_ids.payment_id.amount), ("sale", 120))
        self.assertEqual(order.transaction_ids.provider_reference, "CAP-PP1")
        self.call("/payment/paypal/capture", {"token": token}, status=409)
        self.assertEqual(len(order.transaction_ids), 1)
        self.assertEqual(len(self.paypal.captures), 1)

    @mute_logger("odoo.addons.mail.models.mail_mail")
    def test_paypal_holds_the_money(self):
        token = self.paypal_order()
        self.paypal.outcome = "PENDING"
        result = self.call("/payment/paypal/capture", {"token": token})
        self.assertEqual(result, {"result": "captured"})
        order = self.order(token)
        order.transaction_ids._post_process()
        for _again in range(2):
            self.env["payment.transaction"]._cron_sunspot_paypal_sync()
            status = self.call("/order?token=" + token)
            self.assertEqual((status["status"], status["method"]), ("processing", "paypal"))
        self.call("/payment/intent", {"token": token}, status=409)
        self.paypal.captures["CAP-PP1"]["status"] = "COMPLETED"
        self.env["payment.transaction"]._cron_sunspot_paypal_sync()
        self.assertEqual(self.call("/order?token=" + token)["status"], "paid")
        order.transaction_ids._post_process()
        self.assertEqual((order.state, order.transaction_ids.payment_id.amount), ("sale", 120))

    def test_paypal_refuses_held_money(self):
        token = self.paypal_order()
        self.paypal.outcome = "PENDING"
        self.call("/payment/paypal/capture", {"token": token})
        self.paypal.captures["CAP-PP1"]["status"] = "DECLINED"
        self.env["payment.transaction"]._cron_sunspot_paypal_sync()
        self.assertEqual(self.call("/order?token=" + token)["status"], "unpaid")

    def test_paypal_declines(self):
        for outcome in (None, "DECLINED", "FAILED"):
            with self.subTest(outcome=outcome):
                self.paypal.outcome = outcome
                token = self.paypal_order()
                result = self.call("/payment/paypal/capture", {"token": token})
                self.assertEqual(result, {"result": "declined"})
                first = self.order(token).transaction_ids
                self.assertEqual(first.state, "cancel")
                payment = self.call("/payment/paypal", {"token": token})
                self.assertNotEqual(payment["order_id"], first.provider_reference)
                self.paypal.approve(payment["order_id"])
                self.paypal.outcome = "COMPLETED"
                self.call("/payment/paypal/capture", {"token": token})
                self.assertEqual(self.call("/order?token=" + token)["status"], "paid")

    def test_paypal_capture_answer_is_lost(self):
        for found_by in ("order page", "cron"):
            with self.subTest(found_by=found_by):
                self.paypal.lose_answer = True
                token = self.paypal_order()
                self.call("/payment/paypal/capture", {"token": token}, status=503)
                self.paypal.lose_answer = False
                self.assertEqual(self.order(token).transaction_ids.state, "draft")
                self.call("/payment/intent", {"token": token}, status=409)
                self.call("/payment/paypal", {"token": token}, status=409)
                self.assertFalse(self.stripe.intents)
                if found_by == "cron":
                    self.env["payment.transaction"]._cron_sunspot_paypal_sync()
                    self.assertEqual(self.order(token).transaction_ids.state, "done")
                self.assertEqual(self.call("/order?token=" + token)["status"], "paid")

    def test_paypal_is_down(self):
        self.paypal_provider.write({"state": "test", "is_published": True})
        token = self.checked_out()
        self.paypal.down = True
        self.call("/payment/paypal", {"token": token}, status=503)
        self.assertFalse(self.order(token).transaction_ids)
        self.call("/payment/intent", {"token": token})
        self.paypal.down = False
        token = self.paypal_order()
        self.paypal.down = True
        # A customer who may have paid is never told "unpaid".
        self.call("/order?token=" + token, status=503)
        self.call("/payment/paypal/capture", {"token": token}, status=503)
        self.env["payment.transaction"]._cron_sunspot_paypal_sync()
        self.paypal.down = False
        self.call("/payment/paypal/capture", {"token": token})
        self.assertEqual(self.call("/order?token=" + token)["status"], "paid")

    # Monero: 1 XMR is 100 USD, so the 120 USD collar costs 1.2 XMR.

    def monero_order(self):
        """A checked out order with a Monero price on screen."""
        self.monero.state = "enabled"
        token = self.checked_out()
        self.call("/payment/crypto", {"token": token})
        return token

    def test_who_is_offered_monero(self):
        self.env["res.users"].create(
            {
                "name": "Staff",
                "login": "staff-login@example.com",
                "email": "Staff <staff@example.com>",
                "groups_id": [Command.set(self.env.ref("base.group_user").ids)],
            }
        )
        portal = self.env["res.users"].create(
            {
                "name": "Portal",
                "login": "portal@example.com",
                "groups_id": [Command.set(self.env.ref("base.group_portal").ids)],
            }
        )
        self.assertTrue(portal.share)
        self.assertEqual(self.monero.state, "disabled")
        everyone = ("ada@example.com", "portal@example.com")
        staff = ("staff@example.com", "STAFF@example.com", "staff-login@example.com")
        for state, offered in (("disabled", ()), ("test", staff), ("enabled", staff + everyone)):
            self.monero.write({"state": state, "is_published": state == "enabled"})
            for email in staff + everyone:
                with self.subTest(state=state, email=email):
                    token = self.add()["token"]
                    cart = self.call("/checkout", {"token": token, **ADDRESS, "email": email})
                    methods = ["card", "monero"] if email in offered else ["card"]
                    self.assertEqual(cart["payment_methods"], methods)
                    if email in offered:
                        self.call("/payment/crypto", {"token": token})
                    else:
                        error = self.call("/payment/crypto", {"token": token}, status=503)
                        self.assertEqual(error["error"], "Monero is not available")

    def test_crypto_needs_the_same_as_a_card(self):
        self.monero.state = "enabled"
        self.call("/payment/crypto", {"token": "nope"}, status=422)
        token = self.add()["token"]
        self.call("/payment/crypto", {"token": token}, status=422)
        self.call("/payment/crypto", {"token": token}, status=401, key="wrong")
        self.assertFalse(self.btcpay.invoices)

    def test_one_payable_invoice_per_order(self):
        self.monero.state = "enabled"
        token = self.checked_out()
        first = self.call("/payment/crypto", {"token": token})
        self.assertEqual(
            {k: first[k] for k in ("amount_due", "amount_paid", "currency", "order_total")},
            {"amount_due": "1.2", "amount_paid": "0", "currency": "XMR", "order_total": "120.00"},
        )
        self.assertTrue(first["uri"].startswith("monero:" + first["address"]))
        self.assertEqual(self.call("/payment/crypto", {"token": token}), first)
        status = self.call("/order?token=" + token)
        self.assertEqual(
            (status["status"], status["method"], status["crypto"]), ("unpaid", "monero", first)
        )
        self.assertEqual(self.btcpay.payable(), ["inv1"])
        # The price ran out, whether or not BTCPay has noticed yet.
        self.btcpay.invoices["inv1"]["expirationTime"] = 1
        self.call("/payment/crypto", {"token": token})
        self.assertEqual(self.btcpay.payable(), ["inv2"])
        self.btcpay.invoices["inv2"]["status"] = "Expired"
        status = self.call("/order?token=" + token)
        self.assertEqual(
            (status["status"], status["method"], status["crypto"]), ("unpaid", None, None)
        )
        self.call("/payment/crypto", {"token": token})
        self.assertEqual(self.btcpay.payable(), ["inv3"])

    def test_switching_between_card_and_monero(self):
        self.monero.state = "enabled"
        token = self.checked_out()
        for round_ in range(1, 3):
            self.call("/payment/intent", {"token": token})
            self.assertEqual((len(self.stripe.payable()), self.btcpay.payable()), (1, []))
            self.assertEqual(self.call("/order?token=" + token)["method"], "card")
            self.call("/payment/crypto", {"token": token})
            self.assertEqual(
                (self.stripe.payable(), self.btcpay.payable()), ([], ["inv%d" % round_])
            )
        self.call("/payment/intent", {"token": token})
        self.stripe.intents["pi_3"]["status"] = "succeeded"
        self.call("/payment/crypto", {"token": token}, status=409)
        status = self.call("/order?token=" + token)
        self.assertEqual((status["status"], status["method"]), ("paid", "card"))
        self.assertEqual(self.btcpay.payable(), [])

    def test_cart_change_and_monero(self):
        token = self.monero_order()
        self.add(qty=2, token=token)
        self.assertEqual(self.btcpay.payable(), [])
        self.assertEqual(self.call("/payment/crypto", {"token": token})["amount_due"], "2.4")
        self.btcpay.pay("inv2", "0.4")
        product = self.variant("SUN-SPOT-MESH-L")
        self.call("/cart/update", {"token": token, "product_id": product, "qty": 1}, status=409)
        self.call("/cart/clear", {"token": token}, status=409)
        self.call("/checkout", {"token": token, **ADDRESS}, status=409)
        self.call("/payment/intent", {"token": token}, status=409)
        self.assertEqual(self.order(token).amount_total, 240)
        # Still on offer: the customer can send the rest.
        crypto = self.call("/order?token=" + token)["crypto"]
        self.assertEqual((crypto["amount_due"], crypto["amount_paid"]), ("2", "0.4"))
        self.assertEqual(self.call("/payment/crypto", {"token": token}), crypto)

    @mute_logger("odoo.addons.mail.models.mail_mail")
    def test_monero_is_paid(self):
        token = self.monero_order()
        self.btcpay.pay("inv1", "1.2", "Processing")
        status = self.call("/order?token=" + token)
        self.assertEqual(
            (status["status"], status["method"], status["crypto"]), ("processing", "monero", None)
        )
        order = self.order(token)
        order.transaction_ids._post_process()
        self.assertEqual(self.call("/order?token=" + token)["status"], "processing")
        self.call("/payment/crypto", {"token": token}, status=409)
        self.btcpay.invoices["inv1"]["status"] = "Settled"
        self.env["payment.transaction"]._cron_btcpay_sync()
        order.transaction_ids._post_process()
        status = self.call("/order?token=" + token)
        self.assertEqual((status["status"], status["paid"]), ("paid", True))
        self.assertEqual((order.state, order.transaction_ids.payment_id.amount), ("sale", 120))

    def test_part_payment_that_expires(self):
        token = self.monero_order()
        self.btcpay.pay("inv1", "0.4", "Expired")
        for _again in range(2):
            status = self.call("/order?token=" + token)
            self.assertEqual((status["status"], status["method"]), ("review", "monero"))
        self.assertEqual(len(self.order(token).activity_ids), 1)
        for path in ("/payment/crypto", "/payment/intent"):
            self.call(path, {"token": token}, status=409)

    def test_late_payment(self):
        """Money sent to an address the customer had already moved on from."""
        token = self.monero_order()
        self.call("/payment/intent", {"token": token})
        self.btcpay.pay("inv1", "1.2")
        self.env["payment.transaction"]._cron_btcpay_sync()
        self.assertEqual(self.call("/order?token=" + token)["status"], "review")
        self.call("/payment/intent", {"token": token}, status=409)
        self.assertEqual(self.call("/cart?token=" + token)["lines"], [])
        # The card payment that was already open went through as well.
        self.stripe.intents["pi_1"]["status"] = "succeeded"
        status = self.call("/order?token=" + token)
        self.assertEqual((status["status"], status["method"]), ("paid", "card"))
        self.env["payment.transaction"]._cron_btcpay_sync()
        order = self.order(token)
        self.assertEqual(order.transaction_ids.sorted("id").mapped("state"), ["cancel", "done"])
        self.assertEqual(len(order.activity_ids), 1)

    def test_btcpay_is_down(self):
        self.monero.state = "enabled"
        token = self.checked_out()
        self.btcpay.down = True
        error = self.call("/payment/crypto", {"token": token}, status=503)
        self.assertEqual(error["error"], "Payment is temporarily unavailable")
        self.assertFalse(self.order(token).transaction_ids)
        self.call("/payment/intent", {"token": token})
        self.assertEqual(len(self.stripe.payable()), 1)
        self.call("/payment/crypto", {"token": token}, status=503)
        self.call("/payment/intent", {"token": token})
        self.assertEqual(len(self.stripe.payable()), 1)
        self.stripe.intents[self.stripe.payable()[0]["id"]]["status"] = "succeeded"
        self.assertEqual(self.call("/order?token=" + token)["status"], "paid")
        # A price already on screen must not look expired.
        self.btcpay.down = False
        token = self.monero_order()
        self.btcpay.down = True
        self.call("/order?token=" + token, status=503)
