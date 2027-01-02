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
from odoo.tools import email_normalize, hash_sign, verify_hash_signed

from odoo.addons.payment.controllers.portal import PaymentPortal

from ..models.sale_order import PaymentInProgress, PaymentUnavailable

_logger = logging.getLogger(__name__)

API = "/sunspot-shop/api/v1"
COUNTRIES = ("US", "GB")
CARRIER = "Standard delivery"
SITE_URL = os.environ.get("SUNSPOT_SITE_URL", "https://sunspot.pet").rstrip("/")
RETURN_URL = SITE_URL + "/checkout/return"
MAX_QTY = 99
UPDATES_LIST = "sunspot_shop.mailing_list_updates"
UPDATES_TEMPLATE = "sunspot_shop.mail_template_updates_confirm"
UPDATES_HOURLY_LIMIT = 60
UPDATES_SCOPE = "sunspot-updates"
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
            "line_total": _money(line.price_total),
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
    # UK VAT depends on the goods' value, which a cart change or checkout alters.
    order._sunspot_uk_fiscal_position()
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


def _record(env, xml_id):
    """An addon record, found without relying on the public user's access."""
    model, res_id = env["ir.model.data"].sudo()._xmlid_to_res_model_res_id(xml_id)
    return env[model].sudo().browse(res_id)


def _updates_email(body):
    value = body.get("email")
    if not isinstance(value, str):
        raise ShopError(422, "Please enter a valid email address", "email")
    email = email_normalize(value.strip())
    if not email or len(value.strip()) > 254 or len(email) > 254:
        raise ShopError(422, "Please enter a valid email address", "email")
    return email


def _updates_subscribed(env, email):
    """On the list and not opted out, and not on the blacklist."""
    contact = env["mailing.contact"].sudo().search(
        [("email_normalized", "=", email)], limit=1
    )
    if not contact:
        return False
    subscription = env["mailing.subscription"].sudo().search(
        [
            ("contact_id", "=", contact.id),
            ("list_id", "=", _record(env, UPDATES_LIST).id),
        ],
        limit=1,
    )
    if not subscription or subscription.opt_out:
        return False
    blacklisted = env["mail.blacklist"].sudo().search([("email", "=", email)], limit=1)
    return not blacklisted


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

        def create_transaction():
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
            )

        return {
            "provider": "stripe",
            "publishable_key": provider.stripe_publishable_key,
            "client_secret": order._sunspot_client_secret(create_transaction),
            "amount": _money(order.amount_total),
            "currency": order.currency_id.name,
            "test_mode": provider.state == "test",
        }

    @shop_route("/payment/crypto", "POST")
    def payment_crypto(self, body):
        website = _website()
        order = _payable_order(website, body.get("token"))
        provider = order._sunspot_monero_provider()
        if not provider:
            raise ShopError(503, "Monero is not available")
        return order._sunspot_crypto(provider)

    @shop_route("/updates/subscribe", "POST")
    def updates_subscribe(self, body):
        env = request.env
        email = _updates_email(body)
        if _updates_subscribed(env, email):
            return {"status": "sent"}
        env.cr.execute(
            """
            SELECT count(*) FROM sunspot_updates_request
            WHERE last_sent > (now() at time zone 'UTC') - interval '1 hour'
            """
        )
        if env.cr.fetchone()[0] >= UPDATES_HOURLY_LIMIT:
            raise ShopError(429, "Too many sign-ups right now. Please try again later.")
        env.cr.execute(
            """
            INSERT INTO sunspot_updates_request
                (email, last_sent, create_date, write_date, create_uid, write_uid)
            VALUES (%s, now() at time zone 'UTC', now() at time zone 'UTC',
                    now() at time zone 'UTC', %s, %s)
            ON CONFLICT (email) DO UPDATE
               SET last_sent = now() at time zone 'UTC'
             WHERE sunspot_updates_request.last_sent
                   < (now() at time zone 'UTC') - interval '10 minutes'
            RETURNING id
            """,
            (email, SUPERUSER_ID, SUPERUSER_ID),
        )
        row = env.cr.fetchone()
        if not row:
            return {"status": "sent"}
        token = hash_sign(env(su=True), UPDATES_SCOPE, email, expiration_hours=168)
        link = SITE_URL + "/updates/confirm#t=" + token
        template = _record(env, UPDATES_TEMPLATE).with_context(confirm_url=link)
        template.send_mail(row[0])
        _record(env, "mail.ir_cron_mail_scheduler_action")._trigger()
        return {"status": "sent"}

    @shop_route("/updates/confirm", "POST")
    def updates_confirm(self, body):
        env = request.env
        token = body.get("token")
        email = None
        if isinstance(token, str) and 0 < len(token) <= 512:
            try:
                email = verify_hash_signed(env(su=True), UPDATES_SCOPE, token)
            except (ValueError, TypeError):
                email = None
        if not isinstance(email, str) or not email:
            raise ShopError(422, "This link has expired. Please sign up again.")
        contacts = env["mailing.contact"].sudo()
        contact = contacts.search([("email_normalized", "=", email)], limit=1)
        if not contact:
            contact = contacts.create({"email": email, "name": email})
        subscription = env["mailing.subscription"].sudo().search(
            [
                ("contact_id", "=", contact.id),
                ("list_id", "=", _record(env, UPDATES_LIST).id),
            ],
            limit=1,
        )
        if subscription:
            subscription.write({"opt_out": False, "opt_out_reason_id": False})
        else:
            env["mailing.subscription"].sudo().create(
                {"contact_id": contact.id, "list_id": _record(env, UPDATES_LIST).id}
            )
        blacklisted = (
            env["mail.blacklist"]
            .sudo()
            .with_context(active_test=False)
            .search([("email", "=", email)])
        )
        blacklisted.filtered("active").write({"active": False})
        return {"status": "subscribed"}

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
