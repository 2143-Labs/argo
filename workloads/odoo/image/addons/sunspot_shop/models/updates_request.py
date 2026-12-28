from datetime import timedelta

from odoo import api, fields, models


class SunspotUpdatesRequest(models.Model):
    _name = "sunspot.updates.request"
    _description = "Sunspot launch updates sign-up"

    email = fields.Char(required=True)
    last_sent = fields.Datetime()

    _sql_constraints = [
        ("email_unique", "unique(email)", "This email address has already signed up."),
    ]

    @api.autovacuum
    def _autovacuum_sunspot_updates_request(self):
        cutoff = fields.Datetime.now() - timedelta(days=7)
        self.sudo().search([("last_sent", "<", cutoff)]).unlink()
