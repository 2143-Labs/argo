import json
import os
from unittest.mock import patch

import requests

from odoo.exceptions import ValidationError
from odoo.fields import Command
from odoo.tests import tagged
from odoo.tests.common import HttpCase
from odoo.tools import mute_logger

from odoo.addons.payment_btcpay.tests.common import patch_btcpay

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
        self.next_id = 1
        self.down = False

    def request(self, provider, endpoint, payload=None, method="POST", **kwargs):
        if self.down:
            raise ValidationError("Stripe: down")
        if endpoint == "customers":
            return {"id": "cus_1"}
        if endpoint == "payment_intents":
            intent_id = "pi_%d" % self.next_id
            self.next_id += 1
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
        intent = self.intents.get(intent_id)
        if not intent:
            self._raise_missing_intent(intent_id)
        if action == ["cancel"]:
            if intent["status"] in ("succeeded", "canceled"):
                raise ValidationError("Stripe: cannot cancel")
            intent["status"] = "canceled"
        return intent

    @staticmethod
    def _raise_missing_intent(intent_id):
        """What Odoo's Stripe provider raises for a 404 resource_missing."""
        response = requests.Response()
        response.status_code = 404
        response.encoding = "utf-8"
        response._content = json.dumps(
            {
                "error": {
                    "type": "invalid_request_error",
                    "code": "resource_missing",
                    "message": "No such payment_intent: '%s'" % intent_id,
                }
            }
        ).encode()
        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError:
            raise ValidationError("Stripe: No such payment_intent: '%s'" % intent_id)

    def payable(self):
        return [i for i in self.intents.values() if i["status"].startswith("requires_")]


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

    def test_edits_show_in_the_product_log(self):
        beacon = self.env["product.template"].search([("sunspot_shop_slug", "=", "spot-beacon")])
        self.env.cr.precommit.run()
        before = beacon.message_ids
        beacon.write({"name": "Beacon", "list_price": 61, "is_published": False})
        self.env.cr.precommit.run()
        logged = (beacon.message_ids - before).sudo().tracking_value_ids.field_id.mapped("name")
        self.assertEqual(sorted(logged), ["is_published", "list_price", "name"])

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

    def test_repeated_notification_writes_nothing(self):
        """A second write would make the running confirmation job fail."""
        token = self.checked_out()
        self.call("/payment/intent", {"token": token})
        intent = self.stripe.intents["pi_1"]
        intent["status"] = "succeeded"
        self.call("/order?token=" + token)
        tx = self.order(token).transaction_ids
        self.assertEqual(tx.state, "done")
        self.env.flush_all()
        tx._handle_notification_data(
            "stripe", {"reference": tx.reference, "payment_intent": intent}
        )
        self.assertFalse(self.env.cache.has_dirty_fields(tx))

    def tax_setup(self):
        """The taxes and fiscal positions the shop's Odoo holds, Maryland and UK."""
        us, gb = self.env.ref("base.us"), self.env.ref("base.uk")
        md = self.env.ref("base.state_us_33")
        company = self.env.company
        group = self.env["account.tax.group"].create(
            {"name": "Sales tax", "company_id": company.id, "country_id": us.id}
        )
        # A tax group must share the country of the taxes that use it.
        gb_group = self.env["account.tax.group"].create(
            {"name": "UK VAT", "company_id": company.id, "country_id": gb.id}
        )
        included, zero, uk_vat = self.env["account.tax"].create(
            [
                {
                    "name": name,
                    "amount": amount,
                    "type_tax_use": "sale",
                    "company_id": company.id,
                    "country_id": country.id,
                    "tax_group_id": (gb_group if country == gb else group).id,
                    "price_include_override": override,
                }
                for name, amount, override, country in (
                    ("Maryland 6%", 6, "tax_included", us),
                    ("No tax", 0, "tax_excluded", us),
                    ("UK VAT 20%", 20, "tax_excluded", gb),
                )
            ]
        )
        mapping = [Command.create({"tax_src_id": included.id, "tax_dest_id": zero.id})]
        other_states = us.state_ids - md
        self.env["account.fiscal.position"].create(
            [
                {
                    "name": "US outside Maryland",
                    "auto_apply": True,
                    "country_id": us.id,
                    "state_ids": [Command.set(other_states.ids)],
                    "tax_ids": mapping,
                },
                {
                    "name": "United Kingdom",
                    "auto_apply": True,
                    "country_id": gb.id,
                    "tax_ids": [
                        Command.create({"tax_src_id": included.id, "tax_dest_id": uk_vat.id})
                    ],
                },
                {
                    "name": "United Kingdom over GBP 135",
                    "auto_apply": False,
                    "country_id": gb.id,
                    "tax_ids": mapping,
                },
            ]
        )
        return included

    def test_same_price_with_and_without_maryland_tax(self):
        included = self.tax_setup()
        mesh = self.env["product.template"].search([("sunspot_shop_slug", "=", "spot-mesh")])
        mesh.write({"list_price": 139, "taxes_id": [Command.set(included.ids)]})
        token = self.add(qty=1)["token"]
        new_york = {"region": "NY", "city": "New York", "postal_code": "10001"}
        for place, untaxed, tax, total in (
            ({}, "131.13", "7.87", "139.00"),
            (new_york, "139.00", "0.00", "139.00"),
            ({"country": "GB", "region": "Kent"}, "139.00", "27.80", "166.80"),
            ({}, "131.13", "7.87", "139.00"),
        ):
            cart = self.call("/checkout", {"token": token, **ADDRESS, **place})
            line = cart["lines"][0]
            self.assertEqual(
                (cart["amount_untaxed"], cart["amount_tax"], cart["amount_total"]),
                (untaxed, tax, total),
            )
            self.assertEqual((line["unit_price"], line["line_total"]), ("139.00", total))

    def test_uk_vat_only_on_consignments_up_to_gbp_135(self):
        included = self.tax_setup()
        mesh = self.env["product.template"].search([("sunspot_shop_slug", "=", "spot-mesh")])
        globe = self.env["product.template"].search([("sunspot_shop_slug", "=", "spot-global")])
        mesh.write({"list_price": 139, "taxes_id": [Command.set(included.ids)]})
        globe.write({"list_price": 229, "taxes_id": [Command.set(included.ids)]})
        uk = {"country": "GB", "region": "Kent"}

        def totals(cart):
            return (cart["amount_untaxed"], cart["amount_tax"], cart["amount_total"])

        # One Spot Mesh ($139) is under the limit: 20% UK VAT is added on top.
        token = self.add(qty=1)["token"]
        self.assertEqual(
            totals(self.call("/checkout", {"token": token, **ADDRESS, **uk})),
            ("139.00", "27.80", "166.80"),
        )
        # Two of them ($278) pass the limit: no UK VAT at checkout.
        self.assertEqual(totals(self.add(qty=2, token=token)), ("278.00", "0.00", "278.00"))
        # And back under it, re-evaluated on each cart update.
        self.assertEqual(totals(self.add(qty=1, token=token)), ("139.00", "27.80", "166.80"))
        # One Spot Global ($229) is over the limit.
        token = self.add("SUN-SPOT-GLOBAL-L")["token"]
        self.assertEqual(
            totals(self.call("/checkout", {"token": token, **ADDRESS, **uk})),
            ("229.00", "0.00", "229.00"),
        )
        # Adding a Spot Mesh goes over it; removing the Global comes back under.
        self.assertEqual(
            totals(self.add("SUN-SPOT-MESH-L", token=token)), ("368.00", "0.00", "368.00")
        )
        self.assertEqual(
            totals(self.add("SUN-SPOT-GLOBAL-L", qty=0, token=token)),
            ("139.00", "27.80", "166.80"),
        )
        # A US order is unaffected: Maryland's 6% stays inside the listed price.
        self.assertEqual(
            totals(self.call("/checkout", {"token": token, **ADDRESS})),
            ("131.13", "7.87", "139.00"),
        )
        # The dollar limit is overridable without a deploy.
        self.env["ir.config_parameter"].sudo().set_param("sunspot_shop.uk_vat_limit_usd", "100")
        self.assertEqual(
            totals(self.call("/checkout", {"token": token, **ADDRESS, **uk})),
            ("139.00", "0.00", "139.00"),
        )

    @mute_logger("odoo.addons.sunspot_shop.models.sale_order")
    def test_missing_uk_over_limit_fiscal_position_keeps_uk_vat(self):
        included = self.tax_setup()
        globe = self.env["product.template"].search([("sunspot_shop_slug", "=", "spot-global")])
        globe.write({"list_price": 229, "taxes_id": [Command.set(included.ids)]})
        self.env["account.fiscal.position"].search(
            [("name", "=", "United Kingdom over GBP 135")]
        ).unlink()
        token = self.add("SUN-SPOT-GLOBAL-L")["token"]
        cart = self.call(
            "/checkout", {"token": token, **ADDRESS, "country": "GB", "region": "Kent"}
        )
        self.assertEqual(
            (cart["amount_untaxed"], cart["amount_tax"], cart["amount_total"]),
            ("229.00", "45.80", "274.80"),
        )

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

    def test_missing_payment_intent_is_cancelled(self):
        """A test-mode PaymentIntent is gone once the shop uses live keys."""
        token = self.checked_out()
        self.call("/payment/intent", {"token": token})
        order = self.order(token)
        tx = order.transaction_ids
        self.assertEqual(tx.provider_reference, "pi_1")
        del self.stripe.intents["pi_1"]

        # A new PaymentIntent is made instead of answering 503.
        self.call("/payment/intent", {"token": token})
        tx.invalidate_recordset()
        self.assertEqual((tx.state, tx.provider_reference), ("cancel", False))
        self.assertEqual([i["id"] for i in self.stripe.payable()], ["pi_2"])

        # Changing the cart, checking out, reading the order, or clearing it
        # all forget the stale transaction rather than failing.
        for path, body in (
            (
                "/cart/update",
                {"token": token, "product_id": self.variant("SUN-SPOT-MESH-L"), "qty": 2},
            ),
            ("/checkout", {"token": token, **ADDRESS}),
            ("/order?token=" + token, None),
            ("/cart/clear", {"token": token}),
        ):
            self.call("/payment/intent", {"token": token})
            stale = self.order(token).transaction_ids.sorted("id")[-1]
            self.assertTrue(stale.provider_reference)
            del self.stripe.intents[stale.provider_reference]
            self.call(path, body)
            stale.invalidate_recordset()
            self.assertEqual((stale.state, stale.provider_reference), ("cancel", False))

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
