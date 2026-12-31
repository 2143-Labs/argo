import json
import os
import re
from datetime import datetime, timedelta
from unittest.mock import patch

from freezegun import freeze_time

from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import HttpCase
from odoo.tools import hash_sign

API = "/sunspot-shop/api/v1"
KEY = "test-key"
SCOPE = "sunspot-updates"
LIST_XMLID = "sunspot_shop.mailing_list_updates"


@tagged("post_install", "-at_install")
class TestUpdates(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(
            patch.dict(os.environ, {"SUNSPOT_SHOP_API_KEY": KEY})
        )
        cls.mailing_list = cls.env.ref(LIST_XMLID)

    def call(self, path, body=None, status=200, key=KEY):
        headers = {"X-Sunspot-Shop-Key": key} if key is not None else {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = body if isinstance(body, str) else json.dumps(body)
        response = self.url_open(API + path, data=data, headers=headers)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def subscribe(self, email, status=200):
        return self.call("/updates/subscribe", {"email": email}, status=status)

    def subscribe_token(self, email="ada@example.com"):
        self.subscribe(email)
        self.env.invalidate_all()
        mail = self.env["mail.mail"].search([("email_to", "=", email)], limit=1)
        self.assertTrue(mail)
        found = re.search(
            r"https://sunspot\.pet/updates/confirm#t=([A-Za-z0-9_-]+)", mail.body_html
        )
        self.assertTrue(found, mail.body_html)
        return found.group(1)

    def test_key_is_required(self):
        self.call("/updates/subscribe", {"email": "ada@example.com"}, status=401, key=None)
        self.call("/updates/subscribe", {"email": "ada@example.com"}, status=401, key="wrong")
        self.call("/updates/confirm", {"token": "x"}, status=401, key=None)
        self.call("/updates/confirm", {"token": "x"}, status=401, key="wrong")
        self.assertFalse(self.env["mail.mail"].search([]))

    def test_bad_email(self):
        for value in (
            "",
            "nope",
            "a@example.com, b@example.com",
            1,
            None,
            ["ada@example.com"],
            "a" * 250 + "@example.com",
        ):
            with self.subTest(value=value):
                error = self.subscribe(value, status=422)
                self.assertEqual(error["field"], "email")
                self.assertEqual(error["error"], "Please enter a valid email address")
        self.assertFalse(self.env["mail.mail"].search([]))

    def test_sign_up_and_confirm(self):
        result = self.subscribe("Ada <ADA@Example.COM>")
        self.assertEqual(result, {"status": "sent"})
        self.env.invalidate_all()
        self.assertFalse(
            self.env["mailing.subscription"].search([("list_id", "=", self.mailing_list.id)])
        )
        mails = self.env["mail.mail"].search([])
        self.assertEqual(len(mails), 1)
        mail = mails
        self.assertEqual(mail.state, "outgoing")
        self.assertEqual(mail.email_to, "ada@example.com")
        self.assertEqual(mail.email_from, '"Sunspot" <labs@2143.me>')
        self.assertEqual(mail.subject, "Confirm your Sunspot launch updates")
        found = re.search(
            r'href="https://sunspot\.pet/updates/confirm#t=([A-Za-z0-9_-]+)"',
            mail.body_html,
        )
        self.assertTrue(found, mail.body_html)
        self.assertIn(
            "If you didn't ask for this, ignore this email and you won't hear from us.",
            mail.body_html,
        )
        self.assertIn("Confirm my email", mail.body_html)
        self.assertTrue(
            self.env["ir.cron.trigger"].search(
                [("cron_id", "=", self.env.ref("mail.ir_cron_mail_scheduler_action").id)]
            )
        )
        token = found.group(1)
        self.assertEqual(self.call("/updates/confirm", {"token": token}), {"status": "subscribed"})
        self.env.invalidate_all()
        contacts = self.env["mailing.contact"].search(
            [("email_normalized", "=", "ada@example.com")]
        )
        self.assertEqual(len(contacts), 1)
        subscription = self.env["mailing.subscription"].search(
            [("contact_id", "=", contacts.id), ("list_id", "=", self.mailing_list.id)]
        )
        self.assertEqual(len(subscription), 1)
        self.assertFalse(subscription.opt_out)
        # A second click gives the same answer and adds nothing.
        self.assertEqual(self.call("/updates/confirm", {"token": token}), {"status": "subscribed"})
        self.env.invalidate_all()
        self.assertEqual(
            len(contacts.search([("email_normalized", "=", "ada@example.com")])), 1
        )
        self.assertEqual(
            len(
                self.env["mailing.subscription"].search(
                    [("contact_id", "=", contacts.id), ("list_id", "=", self.mailing_list.id)]
                )
            ),
            1,
        )
        self.assertEqual(len(self.env["mail.mail"].search([])), 1)

    def test_no_second_email_within_ten_minutes(self):
        self.subscribe("ada@example.com")
        self.assertEqual(self.subscribe("ada@example.com"), {"status": "sent"})
        self.env.invalidate_all()
        self.assertEqual(len(self.env["mail.mail"].search([])), 1)
        # Already on the list: nothing is sent even later.
        token = self.subscribe_token("ada@example.com")
        self.call("/updates/confirm", {"token": token})
        self.env.invalidate_all()
        self.assertEqual(len(self.env["mail.mail"].search([])), 1)
        self.assertEqual(self.subscribe("ada@example.com"), {"status": "sent"})
        self.env.invalidate_all()
        self.assertEqual(len(self.env["mail.mail"].search([])), 1)

    def test_opted_out_address_returns(self):
        contact = self.env["mailing.contact"].create(
            {"email": "ada@example.com", "name": "Ada"}
        )
        subscription = self.env["mailing.subscription"].create(
            {"contact_id": contact.id, "list_id": self.mailing_list.id, "opt_out": True}
        )
        self.subscribe("ada@example.com")
        self.env.invalidate_all()
        self.assertEqual(len(self.env["mail.mail"].search([])), 1)
        token = self.subscribe_token("ada@example.com")
        self.assertEqual(self.call("/updates/confirm", {"token": token}), {"status": "subscribed"})
        self.env.invalidate_all()
        self.assertFalse(subscription.opt_out)
        self.assertEqual(len(contact.search([("email_normalized", "=", "ada@example.com")])), 1)

    def test_blacklisted_address_returns(self):
        token = self.subscribe_token("ada@example.com")
        self.env["mail.blacklist"]._add("ada@example.com")
        self.call("/updates/confirm", {"token": token})
        self.env.invalidate_all()
        self.assertFalse(
            self.env["mail.blacklist"].search([("email", "=", "ada@example.com")])
        )
        self.subscribe("ada@example.com")
        self.env.invalidate_all()
        self.assertEqual(len(self.env["mail.mail"].search([])), 1)

    def test_expired_and_garbage_tokens(self):
        expired = hash_sign(
            self.env(su=True),
            SCOPE,
            "ada@example.com",
            expiration=datetime.now() - timedelta(hours=1),
        )
        wrong_scope = hash_sign(self.env(su=True), "something-else", "ada@example.com")
        not_a_string = hash_sign(self.env(su=True), SCOPE, 123)
        for token in (
            expired,
            "",
            "garbage",
            "!!!!",
            "A" * 600,
            None,
            1,
            ["token"],
            wrong_scope,
            not_a_string,
        ):
            with self.subTest(token=token):
                error = self.call("/updates/confirm", {"token": token}, status=422)
                self.assertEqual(
                    error["error"], "This link has expired. Please sign up again."
                )
        self.assertFalse(
            self.env["mailing.contact"].search([("email_normalized", "=", "ada@example.com")])
        )

    def test_hourly_limit(self):
        self.env["sunspot.updates.request"].create(
            [
                {"email": "r%d@example.com" % i, "last_sent": fields.Datetime.now()}
                for i in range(60)
            ]
        )
        self.env.flush_all()
        error = self.subscribe("ada@example.com", status=429)
        self.assertEqual(error["error"], "Too many sign-ups right now. Please try again later.")
        self.env.invalidate_all()
        self.assertEqual(len(self.env["mail.mail"].search([])), 0)
        # Someone already subscribed is not turned away.
        contact = self.env["mailing.contact"].create(
            {"email": "old@example.com", "name": "Old"}
        )
        self.env["mailing.subscription"].create(
            {"contact_id": contact.id, "list_id": self.mailing_list.id}
        )
        self.env.flush_all()
        self.assertEqual(self.subscribe("old@example.com"), {"status": "sent"})

    def test_token_last_seven_days(self):
        with freeze_time("2026-12-01 12:00:00"):
            token = self.subscribe_token("ada@example.com")
        with freeze_time("2026-12-08 11:00:00"):
            self.assertEqual(
                self.call("/updates/confirm", {"token": token}), {"status": "subscribed"}
            )
        with freeze_time("2026-12-08 13:00:00"):
            error = self.call("/updates/confirm", {"token": token}, status=422)
            self.assertEqual(error["error"], "This link has expired. Please sign up again.")

    def test_site_url_default(self):
        from odoo.addons.sunspot_shop.controllers import main as shop

        self.assertEqual(shop.SITE_URL, "https://sunspot.pet")
        self.assertEqual(shop.RETURN_URL, "https://sunspot.pet/checkout/return")

    def test_autovacuum_removes_only_old_rows(self):
        old = self.env["sunspot.updates.request"].create(
            {
                "email": "old@example.com",
                "last_sent": fields.Datetime.now() - timedelta(days=8),
            }
        )
        new = self.env["sunspot.updates.request"].create(
            {"email": "new@example.com", "last_sent": fields.Datetime.now()}
        )
        self.env["sunspot.updates.request"]._autovacuum_sunspot_updates_request()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
