#!/usr/bin/env bash
# Replaces the data of test Odoo (odoo-labs-test) with a fresh copy of production (odoo-labs).
# Everything done in test since the last refresh is lost. Production is only read.
#
#   ssh closet.local bash -s < scripts/odoo-test-refresh.sh
#
# The copy is scrubbed by nonprod.sh before Odoo starts (workloads/odoo/files). If a step fails,
# test Odoo stays stopped and this exits non-zero; run it again. docs/odoo.md.
set -euo pipefail
SRC=odoo-labs
DST=odoo-labs-test

k() { kubectl -n "$DST" "$@"; }
primary() { kubectl -n "$1" get cluster odoo-db -o jsonpath='{.status.currentPrimary}'; }
# db <namespace> <pod>: runs the SQL on stdin
db() { kubectl -n "$1" exec -i "$2" -c postgres -- psql -d odoo -tAqX -v ON_ERROR_STOP=1; }
step() { printf '%s %s\n' "$(date +%T)" "$1"; }

# md5 of every credential that must differ between the two databases (nonprod-scrub.sql step 3).
# Only the number of equal ones is ever printed.
credentials() {
  db "$1" "$2" <<'SQL'
SELECT format('SELECT %L || '' '' || md5(%I::text) FROM %I WHERE %I <> ''''', table_name || '.' || column_name, column_name, table_name, column_name)
  FROM information_schema.columns JOIN information_schema.tables USING (table_schema, table_name)
 WHERE table_schema = 'public' AND table_type = 'BASE TABLE' AND data_type IN ('character varying', 'text')
   AND ((column_name = 'access_token' AND table_name <> 'website_visitor')
        OR (table_name, column_name) IN (('auth_oauth_provider', 'client_secret'), ('res_users', 'oauth_access_token'),
             ('res_users', 'password'), ('res_users', 'totp_secret'), ('iap_account', 'account_token'))
        OR (table_name IN ('delivery_carrier', 'carrier_account') AND column_name ~ 'password|secret|token|api_key')
        OR (table_name = 'payment_provider' AND column_name ~ '^stripe_.*(key|secret)$'))
\gexec
SELECT 'ir_config_parameter.' || key || ' ' || md5(value) FROM ir_config_parameter
 WHERE key IN ('database.secret', 'database.uuid') OR key ~* 'api_?key';
SQL
}

counts() {
  db "$1" "$2" <<'SQL'
SELECT 'orders ' || (SELECT count(*) FROM sale_order) || ', products ' || (SELECT count(*) FROM product_product)
    || ', attachments ' || (SELECT count(*) FROM ir_attachment WHERE store_fname IS NOT NULL);
SQL
}

checks() {
  local src=$1 dst=$2 bad=0 state prod test same
  echo "production: $(counts "$SRC" "$src")"
  echo "test:       $(counts "$DST" "$dst")"
  state=$(db "$DST" "$dst" <<'SQL'
CREATE TEMP TABLE foreign_addresses (n bigint);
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
    EXECUTE format($q$INSERT INTO foreign_addresses SELECT count(*) FROM %1$I
      WHERE regexp_replace(%2$I, '[^\s<>,;"]+@([a-z0-9-]+\.)*2143\.me(?![a-z0-9-]|\.[a-z0-9])', '', 'gi') ~ '@'
        AND %2$I !~ '^customer-[0-9a-f]{12}@example\.invalid$'$q$, c.table_name, c.column_name);
  END LOOP;
END $$;
SELECT 'neutralized ' || coalesce((SELECT value FROM ir_config_parameter WHERE key = 'database.is_neutralized'), 'NO')
  || ', scrubbed ' || coalesce((SELECT value FROM ir_config_parameter WHERE key = 'sunspot.nonprod_clean'), 'NO')
  || ', foreign addresses ' || (SELECT sum(n) FROM foreign_addresses)
  || ', other payment providers on ' || (SELECT count(*) FROM payment_provider WHERE code <> 'stripe' AND (state <> 'disabled' OR is_published));
SQL
  )
  echo "$state"
  [[ $state == "neutralized true, scrubbed 1, foreign addresses 0, other payment providers on 0" ]] || bad=1
  db "$DST" "$dst" <<<"SELECT 'Stripe: ' || state FROM payment_provider WHERE code = 'stripe' AND company_id = 1;"
  # Assigned first, so a failing query stops the check instead of counting as nothing shared.
  prod=$(credentials "$SRC" "$src") || return 1
  test=$(credentials "$DST" "$dst") || return 1
  same=$(comm -12 <(sort -u <<<"$prod") <(sort -u <<<"$test") | wc -l)
  echo "credentials shared with production: $same (compared $(wc -l <<<"$prod") with $(wc -l <<<"$test"))"
  [[ $same == 0 ]] || bad=1
  return "$bad"
}

main() {
  local src dst started=$SECONDS
  src=$(primary "$SRC")
  dst=$(primary "$DST")
  [[ -n $src && -n $dst ]] || { echo "no database primary found" >&2; exit 1; }

  step "stopping test Odoo"
  k scale deploy/odoo --replicas=0
  k wait --for=delete pod -l app=odoo --timeout=5m

  step "copying the database"
  k exec "$dst" -c postgres -- psql -d postgres -qX -v ON_ERROR_STOP=1 \
    -c 'DROP DATABASE IF EXISTS odoo WITH (FORCE)' -c 'CREATE DATABASE odoo OWNER odoo' </dev/null
  kubectl -n "$SRC" exec "$src" -c postgres -- pg_dump -Fc --no-owner --no-acl -d odoo </dev/null |
    k exec -i "$dst" -c postgres -- pg_restore --no-owner --no-comments --role=odoo --exit-on-error -d odoo

  step "copying the files"
  k delete pod odoo-test-copy --ignore-not-found
  trap 'k delete pod odoo-test-copy --ignore-not-found --wait=false' EXIT
  k get deploy odoo -o json | jq '.spec.template.spec | {apiVersion: "v1", kind: "Pod", metadata: {name: "odoo-test-copy"},
    spec: {affinity, imagePullSecrets, restartPolicy: "Never", enableServiceLinks: false,
      volumes: [.volumes[] | select(.name == "filestore")],
      containers: [.containers[0] | {name: "copy", image, securityContext, command: ["sleep", "1800"],
        resources: {requests: {cpu: "20m", memory: "64Mi"}, limits: {memory: "512Mi"}},
        volumeMounts: [.volumeMounts[] | select(.name == "filestore")]}]}}' | k create -f -
  k wait --for=condition=Ready pod/odoo-test-copy --timeout=10m
  # Without its markers odoo-init runs again. Production's sessions are never copied.
  k exec odoo-test-copy -- sh -c 'cd /var/lib/odoo && rm -rf filestore sessions .odoo-init-* .odoo-image-* && mkdir filestore' </dev/null
  kubectl -n "$SRC" exec deploy/odoo -c odoo -- tar -C /var/lib/odoo/filestore -cf - odoo </dev/null |
    k exec -i odoo-test-copy -- tar -C /var/lib/odoo/filestore -xf -
  k delete pod odoo-test-copy
  trap - EXIT

  step "starting test Odoo: scrubs the copy, then updates every module"
  k scale deploy/odoo --replicas=1
  k rollout status deploy/odoo --timeout=45m

  step "checking"
  if ! checks "$src" "$dst"; then
    k scale deploy/odoo --replicas=0
    echo "FAILED: test Odoo is stopped" >&2
    exit 1
  fi
  step "done in $(((SECONDS - started) / 60)) minutes"
}

main "$@"
