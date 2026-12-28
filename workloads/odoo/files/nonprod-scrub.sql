-- Run once per copy by files/nonprod.sh, in one transaction, after `odoo neutralize`.
-- Columns are looked up, not listed, so a newly installed module is covered too.

-- 1. No address of a real person: anything left after removing 2143.me addresses is replaced.
-- The hash keeps one customer the same in every table, and unique columns unique.
DO $$
DECLARE c record;
BEGIN
  FOR c IN
    SELECT table_name, column_name
      FROM information_schema.columns JOIN information_schema.tables USING (table_schema, table_name)
     WHERE table_schema = 'public' AND table_type = 'BASE TABLE' AND is_generated = 'NEVER'
       AND data_type IN ('character varying', 'text') AND column_name ~ 'email'
       AND table_name NOT IN ('mail_template', 'ir_mail_server')
  LOOP
    EXECUTE format(
      $q$UPDATE %1$I SET %2$I = 'customer-' || left(md5(lower(%2$I)), 12) || '@example.invalid'
          WHERE regexp_replace(%2$I, '[^\s<>,;"]+@([a-z0-9-]+\.)*2143\.me(?![a-z0-9-]|\.[a-z0-9])', '', 'gi') ~ '@'
            AND %2$I !~ '^customer-[0-9a-f]{12}@example\.invalid$'$q$,
      c.table_name, c.column_name);
  END LOOP;
END $$;

-- 2. Nothing that production had waiting is sent from here.
DELETE FROM mail_mail WHERE state IN ('outgoing', 'exception');
UPDATE mailing_mailing SET state = 'draft' WHERE state IN ('in_queue', 'sending');

-- 3. Credentials that `odoo neutralize` leaves behind. oauth_uid stays: it links staff to Pocket ID.
DO $$
DECLARE c record;
BEGIN
  FOR c IN
    SELECT table_name, column_name, is_nullable
      FROM information_schema.columns
     WHERE table_schema = 'public' AND data_type IN ('character varying', 'text')
       AND ((table_name, column_name) IN (('auth_oauth_provider', 'client_secret'),
              ('res_users', 'oauth_access_token'), ('res_users', 'password'), ('res_users', 'totp_secret'))
            OR (table_name IN ('delivery_carrier', 'carrier_account')
                AND column_name ~ 'password|secret|token|api_key'))
  LOOP
    EXECUTE format('UPDATE %I SET %I = %L', c.table_name, c.column_name,
                   CASE c.is_nullable WHEN 'NO' THEN 'removed' END);
  END LOOP;
  -- Private links to orders, bookings and so on: the same link must not open the real one.
  -- A website_visitor token only identifies a visitor, and may be a partner id that Odoo parses.
  FOR c IN
    SELECT table_name
      FROM information_schema.columns JOIN information_schema.tables USING (table_schema, table_name)
     WHERE table_schema = 'public' AND table_type = 'BASE TABLE' AND column_name = 'access_token'
       AND data_type IN ('character varying', 'text') AND table_name <> 'website_visitor'
  LOOP
    EXECUTE format('UPDATE %I SET access_token = gen_random_uuid()::text WHERE access_token IS NOT NULL', c.table_name);
  END LOOP;
END $$;
DELETE FROM res_users_apikeys;
-- neutralize only appends "+disabled" to the real token
UPDATE iap_account SET account_token = replace(gen_random_uuid()::text, '-', '') || '+disabled'
 WHERE account_token IS NOT NULL;
DELETE FROM ir_config_parameter WHERE key ~* 'api_?key';
UPDATE ir_config_parameter SET value = gen_random_uuid()::text WHERE key IN ('database.secret', 'database.uuid');

-- 4. Only the Stripe sandbox takes payments (files/nonprod.py). Monero coins are real even in test mode.
UPDATE payment_provider SET state = 'disabled', is_published = false WHERE code <> 'stripe';

-- 5. The jobs that ran in production run here too, except those that call an outside service.
UPDATE ir_cron SET active = true
 WHERE id IN (SELECT id FROM nonprod_active_cron)
   AND id NOT IN (
     SELECT res_id FROM ir_model_data
      WHERE model = 'ir.cron' AND module || '.' || name IN (
        'payment_btcpay.ir_cron_btcpay_sync',
        'booking_public.ir_cron_caldav',
        'crm_iap_enrich.ir_cron_lead_enrichment',
        'partner_autocomplete.ir_cron_partner_autocomplete',
        'mail.ir_cron_module_update_notification',
        'delivery_state.ir_cron_delivery_state',
        'sms.ir_cron_sms_scheduler_action',
        'snailmail.snailmail_print'));

-- 6. Drop neutralize's dummy mail server, so mail goes out through odoo.conf again. Only after step 1.
DELETE FROM ir_mail_server WHERE smtp_host = 'invalid';

-- 7. Done; never again for this copy.
DROP TABLE nonprod_active_cron;
INSERT INTO ir_config_parameter (key, value) VALUES ('sunspot.nonprod_clean', '1')
  ON CONFLICT (key) DO UPDATE SET value = '1';
