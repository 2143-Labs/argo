"""JSON API behind sunspot.pet.

Only the storefront's backend (sunspot-shop, in the sunspot repo) calls it, with
the key both sides read from OpenBao. The browser never sees the key or this
host. Prices, totals and order states always come from Odoo.
"""

import hmac
import json
import logging
import os

from psycopg2.errors import LockNotAvailable

from odoo import SUPERUSER_ID, http
from odoo.exceptions import UserError, ValidationError
from odoo.fields import Command
from odoo.http import request
from odoo.tools import email_normalize

from odoo.addons.payment import utils as payment_utils
from odoo.addons.payment.controllers.portal import PaymentPortal

from ..models.sale_order import PaymentInProgress, PaymentUnavailable

_logger = logging.getLogger(__name__)

API = "/sunspot-shop/api/v1"
COUNTRIES = ("US", "GB")
CARRIER = "Standard delivery"
RETURN_URL = "https://sunspot.pet/checkout/return"
MAX_QTY = 99
# field: (label, maximum length, required)
ADDRESS = {
    "email": ("email address", 254, True),
    "name": ("name", 120, True),
    "phone": ("phone number", 40, False),
    "line1": ("street address", 255, True),
    "line2": ("second address line", 255, False),
    "city": ("city", 120, True),
    "country": ("country", 2, True),
    "region": ("state or region", 120, False),
    "postal_code": ("postal code", 20, True),
    "note": ("order note", 500, False),
}


class ShopError(Exception):
    def __init__(self, status, message, field=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.field = field


def _json(payload, status=200):
    return request.make_json_response(payload, status=status)


def _authorised():
    expected = os.environ.get("SUNSPOT_SHOP_API_KEY") or ""
    given = request.httprequest.headers.get("X-Sunspot-Shop-Key") or ""
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


def shop_route(path, method):
    """A key-protected JSON route whose errors undo everything it wrote."""

    def decorate(handler):
        @http.route(
            API + path,
            type="http",
            auth="public",
            methods=[method],
            csrf=False,
            save_session=False,
            sitemap=False,
        )
        # No functools.wraps: Odoo would read the handler's signature through it
        # and drop every query argument.
        def route(self, **query):
            if not _authorised():
                return _json({"error": "not authorised"}, 401)
            try:
                with request.env.cr.savepoint():
                    return _json(handler(self, _body() if method == "POST" else query))
            except ShopError as error:
                return _json({"error": error.message, "field": error.field}, error.status)
            except (LockNotAvailable, PaymentInProgress):
                return _json(
                    {"error": "Payment is already being processed", "field": None}, 409
                )
            except PaymentUnavailable:
                return _json(
                    {"error": "Payment is temporarily unavailable", "field": None}, 503
                )
            except (UserError, ValidationError) as error:
                return _json({"error": str(error), "field": None}, 422)

        return route

    return decorate


def _body():
    try:
        body = request.get_json_data()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise ShopError(400, "Invalid request")
    return body


def _money(amount):
    return "%.2f" % amount


def _website():
    env = request.env(user=SUPERUSER_ID, su=True)
    website = env.ref("website.default_website")
    return website.with_company(website.company_id)


def _label(product):
    """ "Small", or None for a product without variants."""
    if product.product_tmpl_id.product_variant_count < 2:
        return None
    return " / ".join(product.product_template_attribute_value_ids.mapped("name"))


def _find_order(website, token):
    if not token or not isinstance(token, str):
        return website.env["sale.order"]
    return website.env["sale.order"].search(
        [
            ("access_token", "=", token),
            ("is_sunspot_shop", "=", True),
            ("website_id", "=", website.id),
        ],
        limit=1,
    )


def _find_cart(website, token):
    """The open cart behind a token, locked against a concurrent payment."""
    order = _find_order(website, token)
    if order:
        order._sunspot_lock()
        if not order._sunspot_is_open():
            order = order.browse()
    return order


def _filled_cart(website, token):
    order = _find_cart(website, token)
    if not order:
        raise ShopError(422, "Your cart has expired")
    if not _product_lines(order):
        raise ShopError(422, "Your cart is empty")
    return order


def _payable_order(website, token):
    """A cart that is ready to be paid, locked."""
    order = _find_order(website, token)
    if order:
        order._sunspot_lock()
        if order._sunspot_has_money():
            raise PaymentInProgress()
    order = _filled_cart(website, token)
    if order.partner_id == website.user_id.partner_id:
        raise ShopError(422, "Please enter your delivery address first")
    order._check_cart_is_ready_to_be_paid()
    return order


def _new_transaction(order, provider, method, **kwargs):
    return PaymentPortal()._create_transaction(
        provider_id=provider.id,
        payment_method_id=method.id,
        token_id=None,
        amount=order.amount_total,
        currency_id=order.currency_id.id,
        partner_id=order.partner_invoice_id.id,
        flow="direct",
        tokenization_requested=False,
        landing_route=RETURN_URL,
        custom_create_values={"sale_order_ids": [Command.set(order.ids)]},
        **kwargs,
    )


def _new_cart(website):
    order = website.env["sale.order"].create(
        {
            "company_id": website.company_id.id,
            "partner_id": website.user_id.partner_id.id,
            "team_id": website.salesteam_id.id,
            "website_id": website.id,
            "is_sunspot_shop": True,
        }
    )
    order._portal_ensure_token()
    return order


def _product_lines(order):
    return order.order_line.filtered(
        lambda line: not line.display_type and not line.is_delivery
    )


def _lines(order):
    return [
        {
            "product_id": line.product_id.id,
            "slug": line.product_template_id.sunspot_shop_slug,
            "sku": line.product_id.default_code or None,
            "name": line.product_template_id.name,
            "variant": _label(line.product_id),
            "qty": int(line.product_uom_qty),
            "unit_price": _money(line.price_unit),
            "line_total": _money(line.price_subtotal),
        }
        for line in _product_lines(order)
    ]


def _cart(website, order):
    return {
        "token": order.access_token if order else None,
        "currency": (order.currency_id or website.company_id.currency_id).name,
        "lines": _lines(order),
        "amount_untaxed": _money(order.amount_untaxed),
        "amount_tax": _money(order.amount_tax),
        "amount_total": _money(order.amount_total),
    }


def _reprice(order):
    order._recompute_taxes()
    order._recompute_prices()


def _address(env, body):
    """The validated address, as res.partner values, and the order note."""
    values = {}
    for field, (label, limit, required) in ADDRESS.items():
        value = body.get(field) or ""
        if not isinstance(value, str):
            raise ShopError(422, "Please check your %s" % label, field)
        value = value.strip()
        if required and not value:
            raise ShopError(422, "Please enter your %s" % label, field)
        if len(value) > limit:
            raise ShopError(422, "Your %s is too long" % label, field)
        values[field] = value
    email = email_normalize(values["email"])
    if not email:
        raise ShopError(422, "Please enter a valid email address", "email")
    if values["country"] not in COUNTRIES:
        raise ShopError(422, "We do not ship to that country yet", "country")
    country = env["res.country"].search([("code", "=", values["country"])], limit=1)
    state = env["res.country.state"].search(
        [("country_id", "=", country.id), ("code", "=", values["region"])], limit=1
    )
    if country.code == "US" and not state:
        raise ShopError(422, "Please choose a state", "region")
    street2 = values["line2"]
    if values["region"] and not state:
        # A free-text county has no Odoo field of its own: keep it on the label.
        street2 = ", ".join(filter(None, [street2, values["region"]]))
    return {
        "name": values["name"],
        "email": email,
        "phone": values["phone"] or False,
        "street": values["line1"],
        "street2": street2 or False,
        "city": values["city"],
        "state_id": state.id,
        "zip": values["postal_code"],
        "country_id": country.id,
    }, values["note"]


class SunspotShop(http.Controller):
    @shop_route("/catalog", "GET")
    def catalog(self, query):
        website = _website()
        env = website.env
        countries = []
        for code in COUNTRIES:
            country = env["res.country"].search([("code", "=", code)], limit=1)
            states = country.state_ids.sorted("code") if code == "US" else []
            countries.append(
                {
                    "code": code,
                    "name": country.name,
                    "states": [{"code": s.code, "name": s.name} for s in states],
                }
            )
        templates = env["product.template"].search(
            [
                ("sunspot_shop_slug", "!=", False),
                ("is_published", "=", True),
                ("sale_ok", "=", True),
            ],
            order="sunspot_shop_sort, id",
        )
        return {
            "currency": website.company_id.currency_id.name,
            "countries": countries,
            "products": [
                {
                    "slug": template.sunspot_shop_slug,
                    "name": template.name,
                    "variants": [
                        {
                            "product_id": variant.id,
                            "sku": variant.default_code or None,
                            "label": _label(variant),
                            "price": _money(variant.lst_price),
                        }
                        for variant in template.product_variant_ids.sorted(_variant_order)
                    ],
                }
                for template in templates
            ],
        }

    @shop_route("/cart", "GET")
    def cart(self, query):
        website = _website()
        order = _find_order(website, query.get("token"))
        if order and not order._sunspot_is_open():
            order = order.browse()
        return _cart(website, order)

    @shop_route("/cart/update", "POST")
    def cart_update(self, body):
        website = _website()
        product_id, qty = body.get("product_id"), body.get("qty")
        if type(product_id) is not int or not 0 < product_id < 2**31:
            raise ShopError(400, "Invalid product", "product_id")
        if type(qty) is not int or not 0 <= qty <= MAX_QTY:
            raise ShopError(400, "Invalid quantity", "qty")
        order = _find_cart(website, body.get("token"))
        if qty:
            # Removing needs no check: a withdrawn product must stay removable.
            product = website.env["product.product"].search(
                [
                    ("id", "=", product_id),
                    ("sale_ok", "=", True),
                    ("product_tmpl_id.is_published", "=", True),
                    ("product_tmpl_id.sunspot_shop_slug", "!=", False),
                ]
            )
            if not product:
                raise ShopError(404, "product not available")
            order = order or _new_cart(website)
        if order:
            order._sunspot_release_payment()
            # add_qty=None: with the default 0, set_qty=0 keeps the current quantity.
            result = order._cart_update(product_id=product_id, add_qty=None, set_qty=qty)
            if result["warning"]:
                raise ShopError(422, result["warning"])
            _reprice(order)
        return _cart(website, order)

    @shop_route("/cart/clear", "POST")
    def cart_clear(self, body):
        website = _website()
        order = _find_cart(website, body.get("token"))
        if order:
            order._sunspot_release_payment()
            order.unlink()
        return _cart(website, order.browse())

    @shop_route("/checkout", "POST")
    def checkout(self, body):
        website = _website()
        order = _filled_cart(website, body.get("token"))
        partner_values, note = _address(website.env, body)
        order._sunspot_release_payment()
        partner = order.partner_id
        if partner == website.user_id.partner_id:
            partner = website.env["res.partner"].create(partner_values)
        else:
            # Created here by an earlier submit of the same cart.
            partner.write(partner_values)
        order.write(
            {
                "partner_id": partner.id,
                "partner_invoice_id": partner.id,
                "partner_shipping_id": partner.id,
                "note": note or False,
            }
        )
        carrier = order._get_delivery_methods().filtered(lambda c: c.name == CARRIER)[:1]
        if not carrier:
            _logger.error("sunspot_shop: no published %r delivery method", CARRIER)
            raise ShopError(503, "Delivery is not configured yet")
        order._set_delivery_method(carrier)
        _reprice(order)
        methods = ["card"]
        if order._sunspot_paypal_provider():
            methods.append("paypal")
        if order._sunspot_monero_provider():
            methods.append("monero")
        return {**_cart(website, order), "payment_methods": methods}

    @shop_route("/payment/intent", "POST")
    def payment_intent(self, body):
        website = _website()
        order = _payable_order(website, body.get("token"))
        provider = website.env["payment.provider"].search(
            [
                ("code", "=", "stripe"),
                ("state", "in", ("test", "enabled")),
                ("is_published", "=", True),
                ("company_id", "=", website.company_id.id),
            ],
            limit=1,
        )
        method = provider.payment_method_ids.filtered(lambda m: m.code == "card")[:1]
        if not method:
            raise ShopError(503, "Payment is not configured yet")
        return {
            "provider": "stripe",
            "publishable_key": provider.stripe_publishable_key,
            "client_secret": order._sunspot_client_secret(
                lambda: _new_transaction(order, provider, method)
            ),
            "amount": _money(order.amount_total),
            "currency": order.currency_id.name,
            "test_mode": provider.state == "test",
        }

    @shop_route("/payment/paypal", "POST")
    def payment_paypal(self, body):
        website = _website()
        order = _payable_order(website, body.get("token"))
        provider = order._sunspot_paypal_provider()
        method = provider.payment_method_ids.filtered(lambda m: m.code == "paypal")[:1]
        if not method:
            raise ShopError(503, "PayPal is not available")

        def create_transaction():
            # PayPal answers a repeated reference with the order it made before, at
            # the old price: never use the reference of a rolled back request again.
            prefix = payment_utils.singularize_reference_prefix(prefix=order.name)
            return _new_transaction(order, provider, method, reference_prefix=prefix)

        return {
            "client_id": provider.paypal_client_id,
            "order_id": order._sunspot_paypal_order(create_transaction),
            "amount": _money(order.amount_total),
            "currency": order.currency_id.name,
            "test_mode": provider.state == "test",
        }

    @shop_route("/payment/paypal/capture", "POST")
    def payment_paypal_capture(self, body):
        result = _payable_order(_website(), body.get("token"))._sunspot_paypal_capture()
        if not result:
            raise ShopError(422, "Your PayPal payment has expired. Please try again.")
        return {"result": result}

    @shop_route("/payment/crypto", "POST")
    def payment_crypto(self, body):
        website = _website()
        order = _payable_order(website, body.get("token"))
        provider = order._sunspot_monero_provider()
        if not provider:
            raise ShopError(503, "Monero is not available")
        return order._sunspot_crypto(provider)

    @shop_route("/order", "GET")
    def order(self, query):
        website = _website()
        order = _find_order(website, query.get("token"))
        if not order:
            raise ShopError(404, "Order not found")
        crypto = order._sunspot_sync_payment()
        status = order._sunspot_status()
        known = order.partner_id != website.user_id.partner_id
        return {
            "reference": order.name,
            "status": status,
            "paid": status == "paid",
            "method": order._sunspot_method(),
            "crypto": crypto,
            "amount_total": _money(order.amount_total),
            "currency": order.currency_id.name,
            "email": order.partner_id.email if known else None,
            "lines": _lines(order),
        }


def _variant_order(variant):
    values = variant.product_template_attribute_value_ids
    return (
        [value.product_attribute_value_id.sequence for value in values],
        variant.id,
    )
