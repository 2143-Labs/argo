import json
import os
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import HttpCase
from odoo.tools import mute_logger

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


@tagged("post_install", "-at_install")
class TestSunspotShop(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        key = patch.dict(os.environ, {"SUNSPOT_SHOP_API_KEY": KEY})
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

    def setUp(self):
        super().setUp()
        self.stripe = FakeStripe()
        fake = self.stripe
        self.patch(
            type(self.env["payment.provider"]),
            "_stripe_make_request",
            lambda provider, *args, **kwargs: fake.request(provider, *args, **kwargs),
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
