#!/bin/bash
# initContainers nonprod-pre and nonprod-post of a test copy (values.yaml nonprod: true), before
# and after odoo-init. Makes the database safe to test with, even a restored production one:
# no real customer can be emailed, and no credential of production is left in it.
# Any failure stops the pod before Odoo starts.
set -euo pipefail
sql() { PGPASSWORD="$PASSWORD" psql -h "$HOST" -p "$PORT" -U "$USER" -d odoo -tAqX -v ON_ERROR_STOP=1 "$@"; }
shell() { /entrypoint.sh odoo shell -d odoo --no-http < "/opt/odoo-scripts/$1"; }
cleaned=0
clean() {
  if [[ $(sql -c "select to_regclass('public.ir_module_module') is null") == t ]]; then echo "nonprod: empty database"; return; fi
  if [[ $(sql -c "select count(*) from ir_config_parameter where key = 'sunspot.nonprod_clean' and value = '1'") == 1 ]]; then echo "nonprod: already clean"; return; fi
  # neutralize stops every job; the scrub starts the harmless ones again from this list
  sql -c "create table if not exists nonprod_active_cron as select id from ir_cron where active"
  /entrypoint.sh odoo neutralize -d odoo
  sql --single-transaction -f /opt/odoo-scripts/nonprod-scrub.sql
  cleaned=1
  echo "nonprod: scrubbed"
}
/usr/local/bin/wait-for-psql.py --db_host "$HOST" --db_port "$PORT" --db_user "$USER" --db_password "$PASSWORD" --timeout=60
case ${1:-} in
  pre) clean ;;
  post)
    clean
    # The scrub switched off the login that odoo-init had just set up in a new database.
    if [[ $cleaned == 1 ]]; then shell setup.py; fi
    shell nonprod.py
    ;;
  *) echo "usage: nonprod.sh pre|post" >&2; exit 2 ;;
esac
