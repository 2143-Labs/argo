# Odoo (o.aross.studio, o.2143.me)

One Odoo Community 18.0 + OCA instance per company: `https://o.aross.studio` (aross.studio, namespace `odoo-aross`, also `https://book.aross.studio` for the public booking page) and `https://o.2143.me` (2143 Labs LLC, namespace `odoo-labs`, also `https://book.2143.me` for its public booking page). Each is one always-on pod, `strategy: Recreate`, with its own CNPG Postgres (`odoo-db`), its own filestore PVC (`odoo-filestore`), its own admin and users. Both start on OCA's US GAAP chart of accounts (`l10n_us_gaap`, template `us_gaap`).

**Offsite database backups exist** — see `docs/db-backups.md`. `odoo-db` archives WAL continuously and takes a daily base backup to the business bucket, under a 30-day Object Lock. Those objects contain the database only: the filestore PVC is in the nightly Longhorn backup to the NAS, so a full restore needs both. The manual dump below is still the quickest snapshot before a risky change.

## What runs where

- Chart `workloads/odoo`, one Application per company: `apps/odoo-aross.yaml`, `apps/odoo-labs.yaml`. Per-company values are the `helm.parameters` there; shared ones (image, module list, DB size) are in `workloads/odoo/values.yaml`.
- Image `registry.ts.2143.me/2143-labs/odoo:sha-<commit>` (zot; pods pull it with Secret `registry-pull`), built on the Forgejo runners by `.github/workflows/odoo-image.yml` from `workloads/odoo/image/` (the `Dockerfile` pins the Odoo base image by digest; `oca-repos.txt` pins every OCA repo by commit).
- OpenBao, mount `consumers`: `john2143-com/<namespace>/odoo-admin` (first-init admin password), `john2143-com/<namespace>/oidc` (Pocket ID client), `john2143-com/<namespace>/caldav` (iCloud app-specific passwords, optional), `shared/mail/scaleway-tem-smtp` (outgoing mail, shared).
- Pocket ID (`https://au.2143.me`): one OIDC client per Odoo, allowed groups `aross`, `labs` and `odoo-labs-test`.
- Mail goes out through Scaleway TEM as `aross_odoo@m.2143.me` / `labs_odoo@m.2143.me` (`m.2143.me` is the only TEM-verified domain).

## Rotating the TEM credential

Odoo, Stalwart, asciinema, FreePBX (Postfix and AVA) and Pocket ID all send through one Scaleway TEM API key stored in OpenBao `consumers/shared/mail/scaleway-tem-smtp` (`TEM_SMTP_SERVER`, `TEM_USERNAME`, `API_ACCESS_KEY_ID`, `API_SECRET_KEY`). `TEM_USERNAME` is the Scaleway Project ID (the SMTP username) and `API_SECRET_KEY` is the API key's secret key (the SMTP password); a `535` at AUTH means the key lacks `TransactionalEmailEmailSmtpCreate`, not a wrong password. `scripts/tem-rotate.py` does the rotation; `docs/2026-09-20-stalwart-tem-outbound.md` and `docs/2026-09-21-pocket-id-smtp.md` have the details.

**Automated by the script:** `audit` and `status` (OpenBao and Scaleway key metadata, cluster Secret/ConfigMap scan by value, per-namespace comparison, last verification); `issue` creates a new Scaleway API key via `POST /iam/v1alpha1/api-keys` for the same IAM principal when that key has `IAMAPIKeyCreate`, or accepts a supplied key (`--access-key` with `--prompt` or `--secret-key-file`); `propagate` writes the staged credential into OpenBao through a 0600 temp file, force-syncs and waits for every `ExternalSecret` (`default`, `stalwart`, the Odoo namespaces, `book-2143`/`book-aross` if deployed, `freepbx` `postfix-sasl` and `ava-smtp`), and restarts the consumers; `verify` sends one test message over `smtp.tem.scaleway.com:587` (STARTTLS + AUTH) and compares each namespace's Secret; `retire` deletes the old key via `DELETE /iam/v1alpha1/api-keys/{access_key}` and checks the old credential is rejected.

**Manual:** Pocket ID stores its own copy in its SQLite database (Settings > Admin > Application configuration at `https://au.2143.me`: `SMTP Password`; `SMTP User` is the Project ID and does not change on a key rotation) — update it after `propagate` and before `retire`. If Scaleway refuses key creation or deletion (the TEM key has no IAM permission for it), create/delete the key in the console at `https://console.scaleway.com/iam/api-keys` and run the command the script prints. Changing `TEM_USERNAME` (Project ID) would also need Stalwart's `tem` MtaRoute `authUsername` updated via JMAP; a secret-key rotation leaves it alone.

`propagate` restarts Stalwart (`stalwart/stalwart-stalwart`), costing about two minutes of mail, and restarts each Odoo once (`Recreate`, brief downtime). Everything else is a quick rollout:

```bash
bao login -method=oidc
scripts/tem-rotate.py audit
scripts/tem-rotate.py issue --apply        # or: issue --access-key <id> --prompt --apply
scripts/tem-rotate.py propagate --apply
scripts/tem-rotate.py verify               # sends one test message via smtp.tem.scaleway.com
# change the SMTP Password in Pocket ID by hand
scripts/tem-rotate.py retire --apply --pocket-id-updated
scripts/tem-rotate.py status
```

## How start-up works

Every pod start runs the `odoo-init` initContainer (`workloads/odoo/files/init.sh`). It does nothing unless `INIT_HASH` changed: the image, the module list, the init scripts, the host or the `oidc` flag. The last applied hash is a marker file on the filestore.

When it does run, the database decides what to do, never the markers:

1. Empty database: install `base`, set the company's name, state and admin password (`files/company.py`), install `l10n_us_gaap` before any other accounting module, and pin the `us_gaap` chart (`files/chart.py`).
2. Image changed since the last run: `-u all` (update mode keeps in-app edits to Odoo's `noupdate` data).
3. Install only the listed modules that are not installed yet. Never pass an installed module to `-i`: install mode rewrites its `noupdate` data (stages, mail templates, ...), and `-i base` resets the company.
4. Set `web.base.url` and the Pocket ID login button (`files/setup.py`).

Because of `Recreate`, an image or module change takes the site down until `odoo-init` finishes: seconds for a new module, minutes for `-u all`. Push those outside business hours and watch:

```bash
kubectl -n <namespace> logs deploy/odoo -c odoo-init -f
```

The last line reads `odoo-init: applied <hash> (first=<0|1>, installed: <modules or "nothing new">)`.

## Take a dump before any image or module change

```bash
P=$(kubectl -n <namespace> get cluster odoo-db -o jsonpath='{.status.currentPrimary}')
kubectl -n <namespace> exec "$P" -c postgres -- pg_dump -Fc -d odoo > <namespace>-$(date +%F).dump
```

Keep the file off the cluster. The restore procedure is in `docs/db-backups.md`: recover the cluster beside production from the offsite objects, verify it, then `pg_restore --clean --if-exists` into the live database. A `-Fc` dump still restores with `pg_restore` into an empty `odoo` database, and the filestore comes from the Longhorn backup of the same night. If an update leaves the database broken, prefer the offsite restore over improvising on the live cluster.

## Add a module

1. Append it to `modules` in `workloads/odoo/values.yaml`.
2. If it comes from an OCA repo that is not in `workloads/odoo/image/oca-repos.txt`, first add the repo with a full commit SHA from its `18.0` branch, push, wait for the `Build and push odoo` workflow, then set `image` to the new `sha-<commit>` tag. If the module's manifest lists `external_dependencies`, add those to the `pip3 install` line in the `Dockerfile`.
3. Push. The next start installs only that module.

Removing a name from the list uninstalls nothing. Uninstall it in Odoo (Apps) first, then remove it from the list.

## Update Odoo or OCA

1. Take the dump (above).
2. Bump the `FROM` digest in the `Dockerfile` (Docker Hub `odoo:18.0-<date>` tags) and/or SHAs in `oca-repos.txt`; push; wait for the workflow; set `image` in `values.yaml` to the new tag; push again, outside business hours.
3. Watch `odoo-init` (above): it runs `-u all`.

If `odoo-init` crash-loops during `-u all`, revert the `image` bump. If the old image then fails too, the database is half-migrated and only the dump can recover it.

Odoo supports 18.0 until about late 2027. A major upgrade goes through OpenUpgrade, one version at a time, and is its own project. Checked on 2026-12-25 against the 54 OCA modules installed on `odoo-labs`: 10 are missing on 19.0 and 35 on 20.0 (including `auth_oidc`, the Pocket ID login), the US modules (`OCA/l10n-usa`) exist only on 18.0, and OpenUpgrade 20.0 has no migration scripts yet. An OCA branch existing says nothing about its modules: look inside it.

## Test an addon change locally

The in-repo addons (`workloads/odoo/image/addons`: `booking_public`, `payment_btcpay`, `sunspot_shop`) have Odoo tests that run against a throwaway database in two Docker containers on the workstation — no cluster, no test copy, no live payments. Most are `HttpCase` tests: they start Odoo's HTTP server, call the addon's endpoints against a fresh database, and stub the outside services (`FakeStripe` in `sunspot_shop/tests/test_shop_api.py`, `patch_btcpay` in `payment_btcpay/tests/common.py`).

What it needs:

- Docker.
- An Odoo image built from `workloads/odoo/image/Dockerfile`. The plain `odoo:18.0-*` base tag from Docker Hub is not enough: the Dockerfile adds the pinned OCA addons under `/opt/oca/addons` and the in-repo addons under `/opt/aross/addons`. Use an image already on the machine (`docker images | grep odoo`), pull the tag in `apps/odoo-labs.yaml` from `registry.ts.2143.me` (needs a registry login), or build one (the build downloads the pinned OCA commits from GitHub and the pip packages):
  `docker build --platform linux/amd64 -f workloads/odoo/image/Dockerfile -t odoo-dev workloads/odoo/image`
- A throwaway PostgreSQL: the examples use `postgres:16-trixie`.

The image runs as user `odoo`, which cannot read `~/repos` (the home directory is private). Copy the addon tree to a world-readable directory and mount that. Put the mount **first** in `--addons-path`: Odoo searches the addons paths in order, so the image's own `/opt/aross/addons` copy would shadow your edit if listed before it.

```bash
cd ~/repos/worktrees/<argo-worktree>           # or ~/repos/argo
IMAGE=odoo-dev                                   # the image from above

rm -rf /tmp/odoo-test-addons && mkdir -p /tmp/odoo-test-addons
cp -r workloads/odoo/image/addons/. /tmp/odoo-test-addons/ && chmod -R a+rX /tmp/odoo-test-addons

docker network create odoo-test 2>/dev/null || true
docker run -d --name odoo-test-pg --network odoo-test \
  -e POSTGRES_USER=odoo -e POSTGRES_PASSWORD=odoo -e POSTGRES_DB=postgres postgres:16-trixie
until docker exec odoo-test-pg pg_isready -U odoo -q; do sleep 1; done

docker run --rm --name odoo-test --network odoo-test \
  -e HOST=odoo-test-pg -e USER=odoo -e PASSWORD=odoo \
  -v /tmp/odoo-test-addons:/mnt/test-addons:ro \
  "$IMAGE" odoo -d test -i sunspot_shop --without-demo=all \
    --test-tags /sunspot_shop,/payment_btcpay --stop-after-init \
    --addons-path=/mnt/test-addons,/opt/oca/addons,/opt/aross/addons \
  > /tmp/odoo-test.log 2>&1; echo "exit $?"
```

- `-e HOST…`: the image entrypoint forwards the database host, user and password from `HOST`, `USER` and `PASSWORD`. Its default host is `db`, and it appends its own `--db_host` after your arguments, so a `--db_host=...` flag alone does not change where it connects.
- `-d test`: the throwaway database, created inside the `odoo-test-pg` container.
- `-i sunspot_shop`: the module to install; its dependencies (including `payment_btcpay`) are installed with it.
- `--test-tags /sunspot_shop,/payment_btcpay`: run only the tests of those modules. `/name` means every test of a module; narrow it with the module, class and method, e.g. `/sunspot_shop:TestSunspotShop.test_key_is_required`.
- `--without-demo=all`: no demo data (the tests expect a clean install).
- `--stop-after-init`: exit when the tests are done instead of starting the server.

Read the result: exit status 0 and, at the end of the log, one stats line per module and the summary:

```console
$ grep -E "tests.stats|tests.result|FAIL:|ERROR:" /tmp/odoo-test.log | tail -3
... INFO test odoo.tests.stats: payment_btcpay: 14 tests 1.43s 2743 queries
... INFO test odoo.tests.stats: sunspot_shop: 44 tests 9.32s 13229 queries
... INFO test odoo.tests.result: 0 failed, 0 error(s) of 52 tests when loading database 'test'
```

A fresh run of the shop's tests took 73 s on the workstation, most of it installing modules. A failure prints the failing test and its traceback ahead of the summary, and the run exits non-zero.

Iterating. The database `test` stays in `odoo-test-pg` between runs.

- After an edit, update the module and re-run its tests without reinstalling (about 6 s): the same `docker run` with `-u sunspot_shop` instead of `-i sunspot_shop`; `--test-tags` can be narrowed as above. A `post_init_hook` and data records loaded as `noupdate` do not run again on update.
- For a clean install (install hooks, data files), drop the database and rerun the `-i` command: `docker exec odoo-test-pg dropdb -U odoo test` (or use another `-d` name).
- Another addon works the same way: `-i booking_public --test-tags /booking_public` (about 70 s) or `-i payment_btcpay --test-tags /payment_btcpay`.

Clean up:

```bash
docker rm -f odoo-test odoo-test-pg
docker network rm odoo-test
rm -rf /tmp/odoo-test-addons /tmp/odoo-test.log
```

These tests do not touch the cluster. The end-to-end check through the storefront (a test-card payment, the webhook, the confirmation email) is the test copy, `shop-sunspot.john2143.com`, described in **Test copy** below and in **sunspot.pet shop**.

## Public booking page

`https://book.aross.studio/book` is the in-repo addon `booking_public` (`workloads/odoo/image/addons/booking_public`, copied to `/opt/aross/addons` by the image and listed in `modules`). It is the public front door on top of OCA `resource_booking`. Both instances have a booking host (`book.aross.studio`, `book.2143.me`, the `bookingHost` value in their Application); each company publishes its own booking types. On those hosts `/` answers 302 to `/book`, because the root would otherwise render the empty default website.

Publishing a service is done in the booking type (Resource bookings → Booking types → *Public page* tab):

- **Show on the public booking page** publishes it at `/book`; *Public description* is rendered above the time picker.
- **Days shown ahead** (default 60) bounds the horizon. `modifications_deadline` also applies, so with the usual 24 hours nobody can book for today.
- **Service product** is invoiced when a customer books and is the base of a percentage deposit.
- **Deposit**: none, a fixed amount, or a percentage. It becomes a confirmed sale order and a posted invoice for the deposit; the slot is held before payment, so an unpaid deposit does not free the time.
- The type needs at least one **resource combination** holding the person doing the work, and that person's resource needs their working calendar. The type's availability calendar bounds the hours offered.

A customer gives a name and a valid email and nothing else. The booking is created in state Confirmed with a `calendar.event` at the chosen time, the employee is the event organizer, and the calendar invitation goes out. With a deposit and an enabled payment provider the customer is sent to the invoice's payment page; otherwise to `/my/bookings/<id>?access_token=…`. Times are shown in the type's availability-calendar timezone and submitted as UTC, so the visitor's clock is irrelevant.

The page is anonymous, so abuse control is the edge's: the booking host is an ordinary public host with `public-rate-limit`, `public-inflight-limit` and the three CrowdSec rules described under Edge. There is no captcha. If spam bookings appear, add a honeypot field before adding one.

**One page, one booking.** Each rendered page carries a `booking_key`; a second submission of the same page — a double click, a reload, a retry after a dropped connection — is answered with the booking it already made instead of making another. A unique index on `resource_booking (booking_key)` for active rows holds the rule in the database: when two clicks arrive in the same millisecond, one insert wins and the other is answered with the booking that won. An advisory lock was tried first and does not hold — measured in production, two simultaneous submissions of one form made two bookings six milliseconds apart. A submission whose time is refused creates nothing and does not consume the key, so the visitor can simply try again, and a cancelled booking is not replayed.

**One address, one contact.** The visitor's `res.partner` is found or created through `booking.contact`, a table with one row per address (unique `email`) that records which contact owns it. Two forms submitted at the same moment from one address make two bookings but a single contact: the insert is atomic, and whoever fills the empty `partner_id` slot first owns the address — the other drops the contact it just created. Before that, both requests searched, both found nothing, and both created (partners 44/45 on `odoo-aross` were the result).

**Why a booking takes a second or two.** The visitor's invitation is sent inside the request; the staff invitation, the portal notifications and the addon's own comment are queued and go out on the next run of `Mail: Email Queue Manager`, which this addon retimes to every minute (core ships it hourly). Sending all of them inline made every booking POST wait for one SMTP round trip each — roughly ten seconds against the relay, which is what made visitors click again.

Easy!Appointments is retired: its two Applications (`book-aross` and `book-2143`) and their namespaces are deleted. It had never been installed (no `ea_appointments` table in either MariaDB), so no booking, service or customer data was lost. The chart stays in `workloads/booking` for a restore if it is ever wanted again.

### iCloud calendar sync

A booking only avoids an appointment that Odoo can see, and staff keep their real calendar in iCloud. With `caldav` set for the instance (only `odoo-aross`), the cron `Public booking: iCloud CalDAV sync` runs every 15 minutes and bridges one person at a time:

- **In:** each iCloud event in the next 90 days becomes a busy event owned by that person in Odoo, so the availability engine stops offering the time. Recurrences are expanded; events that disappear from iCloud are archived in Odoo.
- **Out:** a confirmed booking is written into that person's calendar once, so it appears on their phone.
- **Cancel:** cancelling the booking in Odoo deletes the iCloud event.

To bridge a person:

1. Create an app-specific password at `account.apple.com` → *Sign-In and Security* → **App-Specific Passwords**. It needs two-factor authentication on the Apple Account, it is not in the iPhone's iCloud settings, and the Apple Account password itself does not work.
2. Put every bridged employee of one company in one JSON document:

   ```json
   {"employees": [
     {"email": "amanda@aross.studio", "username": "amanda@aross.studio",
      "app_password": "abcd-efgh-ijkl-mnop", "calendar": "Work"}
   ]}
   ```

   `calendar` is the calendar's display name in Apple Calendar, not a URL; the collection is discovered.
3. Store it without the value appearing on screen or in argv:

   ```bash
   read -rsp 'json: ' j; echo
   f=$(mktemp /dev/shm/cd-XXXXXX); printf '%s' "$j" > "$f"
   bao kv put -mount=consumers john2143-com/<namespace>/caldav CALDAV_CREDENTIALS=@"$f"
   shred -u "$f"; unset j
   ```

4. Tick **Sync iCloud calendar** on that person's resource (Settings → Technical → Resources, if you are an administrator). A credential entry alone does nothing; the flag is the opt-in. Rotating a password needs only a new OpenBao value and `kubectl -n <namespace> rollout restart deploy/odoo`.

Odoo is authoritative for bookings: editing or deleting the booking's copy in Apple Calendar changes nothing in Odoo, and the next pull puts it back. iCloud is authoritative for everything else. To stop the bridge, blank the OpenBao value and restart the pod: the cron logs `no CALDAV_CREDENTIALS, nothing to sync` and touches no booking. A wrong password or a renamed calendar is logged for that employee and skipped, so it costs one person's sync rather than the booking page.

### Video calls

Tick **Create a video room per booking** on a booking type (the field sits under *Meeting URL*; leave *Meeting URL* empty). Each new booking of that type gets its own Odoo Discuss link, `https://<o. host>/calendar/join_videocall/<token>`, in the invitation email (*How to Join*), on the booking's portal page as **Join the video call**, and as the URL of its iCloud copy. The first visit creates a private group channel and opens the call; the customer joins as a guest, without an account. A two-person call goes browser to browser, with no media server. Cancelling, unscheduling or deleting the booking deletes the room; rescheduling it through Odoo sends a new invitation with a new link. Bookings made before the box was ticked get no link.

The call rings the employee only while they have an Odoo tab open, so staff open the link at the start time.

With `turn` set for the instance, each call gets 6-hour TURN credentials for the shared edge relay, minted from `TURN_AUTH_SECRET` by `models/mail_ice_server.py`. s2 was dropped on 2026-12-03. The relay runs on edge-tofu s1 (Newark) as `turn:s1.edge.2143.me:3478`; the URL list is `TURN_URLS` in `workloads/odoo/values.yaml` (UDP and TCP), and the username carries `TURN_USER_LABEL` = `odoo-<id>` so the relay's log names the company. It refuses to peer to private, CGNAT and link-local addresses, and each company has its own secret, OpenBao `consumers/edge/turn/odoo-<id>`, one of the relay's `static-auth-secret` values. Without both variables Odoo falls back to Google STUN, and two people on networks that block direct connections see a call that connects but shows nothing. To check it, in `odoo shell`: `env["mail.ice.server"]._get_ice_servers()` returns one entry per configured URL. Rotating a secret means updating OpenBao, re-rendering and recreating the slot (the relay's config is cloud-config, so there is no in-place path), then letting Reloader restart the Odoo pod; until both sides agree, calls fall back to STUN.

## sunspot.pet shop

`o.2143.me` runs the store behind <https://sunspot.pet>: products, prices, carts, orders and Stripe payments all live in Odoo. The pages and `/shop-api` come from the cloud cluster (`2143-Labs/tenant-sunspot`, code in `2143-Labs/sunspot`), which calls the in-repo addon `sunspot_shop` at `/sunspot-shop/api/v1`. `shop: "true"` in `apps/odoo-labs.yaml` turns it on; `odoo-aross` does not have it.

- **Key.** Both sides send and check `SUNSPOT_SHOP_API_KEY`: here OpenBao `john2143-com/odoo-labs/shop-api`, in the cloud `t-sunspot` key `shop-api`. Rotate both together. Without it the API answers 401 and the store shows an error; the rest of Odoo is unaffected.
- **Products.** The addon creates the five products once, at install. After that, names, prices, order and publishing are declared in the sunspot repo, `manufacturing/odoo/products.toml` (`[[store]]`), and `just odoo-parts prod --apply` there writes them to Odoo. Without `--apply` it lists every difference, and a change made by hand in Odoo shows in the product's log with who made it. The store sells every published product that has a `sunspot_shop_slug`, but only knows how to describe the slugs in the sunspot repo's `web/site/src/catalog.ts`.
- **Sales tax.** Listed prices include Maryland's 6% for all five products. The tax `Maryland sales tax 6%` is price-included and books to `214000 Taxes Payable`. The fiscal positions `US outside Maryland` and `United Kingdom` map it to `No sales tax 0%`. The price stays the same everywhere: $139.00 holds $7.87 of tax in Maryland and none elsewhere. Odoo itself would take the tax off the price outside Maryland; `sunspot_shop` (`models/sale_order_line.py`) keeps the listed price. A new store product needs the Maryland tax set by hand.
  - *Other states.* Nothing is collected until a state's economic-nexus threshold is passed: $100,000 of sales in most states, and in some also 200 orders. Check sales and order count by shipping state every month.
- **Invoices and refunds.** Both are made by hand, in this order:
  1. *Invoice.* Sales > Orders > the order > **Create Invoice** > Regular invoice > Create Draft > **Confirm**.
  2. *Refund the money.* Invoicing > Customers > Payments > the order's payment > **Refund**. This refunds the card through Stripe. Send Monero refunds from your own wallet, as XMR worth the USD amount on the day of the refund.
  3. *Credit note.* On the invoice, **Credit Note** > Reverse > **Confirm**. Without it the tax stays in Taxes Payable, and you would pay Maryland tax on a refunded sale.
- **Delivery.** Checkout uses the published delivery method named `Standard delivery`. Renaming or unpublishing it stops checkout.
- **Payments.** Invoicing > Configuration > Payment Providers > Stripe. State `Test Mode` makes the store say that nothing is charged. An order has at most one payable PaymentIntent: changing the cart or address cancels it at Stripe too. Before switching to live keys, delete the draft orders made in test mode (their intents do not exist in live mode).
  - *Going live.* In the Stripe provider, enter the live publishable and secret keys, click **Generate your webhook**, set State to **Enabled** and save. Only John handles the live keys.
  - *Stop taking cards.* Set State to **Disabled**: the store refuses new card payments at once, without a deploy, and Monero goes on. `Test Mode` needs the test keys entered again. `shop-sunspot.john2143.com` always stays on test keys.
  - *Confirmation.* A paid order is confirmed by the job `Payment: Post-process transactions`, seconds after payment. Stripe reports each payment twice, through the webhook and the return page; the addon ignores the second report, because writing it again made that job fail and wait up to ten minutes for its next run. One `could not serialize access` line followed by a retry is normal.
  - *Which methods.* "Card and other methods" shows whatever is switched on under Payment methods in Stripe's dashboard, at once and without a deploy; test mode and live mode have separate switches. Apple Pay also needs `sunspot.pet` under Payment method domains there (free; "Custom domains" is a different, paid feature). Odoo may label such a payment as "Card": Stripe's dashboard shows the real method.
  - *Leave off until products ship from stock:* Affirm and Afterpay, which do not allow pre-orders.
  - *Not offered, on purpose:* PayPal (John does not use it; the module stays installed because the module list is shared, so keep its provider Disabled), Authorize.Net (a monthly fee for the same cards) and ACH Direct Debit (takes days and can bounce). USDC waits for Stripe to approve the account; after that it is a switch in Stripe's dashboard.
- **Monero.** `workloads/btcpay` (BTCPay Server at <https://btcpay.ts.2143.me>, LAN and tailnet only) makes the addresses and watches for payments, using `monerod` on `arch` (`nixos/modules/monerod.nix` in the dotfiles repo). No server holds a key that can spend: the wallet's 25 words exist only on paper.
  - *Switch.* Payment Providers > Monero (BTCPay). `Test Mode` offers it only to email addresses of internal users, and the coins are still real. `Enabled` offers it to everyone, `Disabled` to nobody, at once and without a deploy.
  - *Payment.* A price holds for 15 minutes and an order is paid after 10 confirmations, about 20 minutes. `arch` off: Monero is unavailable, cards go on, and payments already sent are found when it returns.
  - *"Check a Monero payment" activity.* Money arrived that does not match the order (too little, or too late). Look up the invoice in BTCPay, then either mark it Settled there, which completes the order within a minute unless that payment attempt was already cancelled, or send the coins back from your own wallet and cancel the order.
  - *Key.* `BTCPAY_API_KEY` and `BTCPAY_STORE_ID` in OpenBao `john2143-com/odoo-labs/btcpay`.
  - *Lost wallet volume.* Before making the wallet again in BTCPay, set the provider to Disabled. Afterwards call `create_address` with a `count` above the highest address index ever used, or two customers can get the same address. Then enable the provider.
- **Launch updates.** The sign-up form on the site posts to `/sunspot-shop/api/v1/updates/subscribe` (through the store's `/shop-api/updates`), which queues one confirmation email from `labs@2143.me` with a link to `<SITE_URL>/updates/confirm#t=<token>`; `SITE_URL` is `SUNSPOT_SITE_URL` and defaults to `https://sunspot.pet`. The link lasts seven days and confirming adds the address to the Emails > Mailing Lists list `Sunspot launch updates` and removes it from `mail.blacklist`; only then is the address on the list. A repeat sign-up for someone already on the list sends nothing, one address gets at most one email per ten minutes, and the API allows 60 sign-ups an hour. Sign-up requests are kept for seven days.
- **Bans.** `/sunspot-shop` and `/payment/stripe/webhook` never IP-ban: all customers arrive from one cloud address, and a blocked webhook leaves paid orders unpaid.

Tests: **Test an addon change locally** above; the shop's own tests are `--test-tags /sunspot_shop,/payment_btcpay`.

## Test copy

<https://odoo-test.john2143.com> (`apps/odoo-labs-test.yaml`, namespace `odoo-labs-test`) is a second Odoo with the setup of `odoo-labs`, for trying changes first. It opens from the home LAN and John's tailnet only; Stripe's webhook path is the one public path. It has its own Pocket ID client, Stripe sandbox and shop API key. A banner on every page marks it as a test copy.

- **It started empty, and production's data is never copied in.** Its setup comes from git: the chart, the image and the modules.
- **What makes it safe.** `nonprod: "true"` adds two initContainers around `odoo-init` (`files/nonprod.sh`). On a new database they run `odoo neutralize` and `files/nonprod-scrub.sql`, which switch off every payment provider except Stripe. If a production database is ever restored here, they also replace its customers' email addresses and remove its credentials. If that fails, Odoo does not start.
- **Email is real.** It goes out as `labs_odoo_test@m.2143.me` to whatever address is typed into test.
- **Off here:** Monero (its coins are real even in test mode), PayPal, the iCloud bridge, SMS, postal mail, and jobs that call paid or outside services.
- **Try an image change:** pin the new image in `apps/odoo-labs-test.yaml` only.
- **Secrets:** `scripts/odoo-test-secrets.sh` stores them in OpenBao `john2143-com/odoo-labs-test/{oidc,stripe,odoo-admin,shop-api}`. `--replace oidc` or `--replace stripe` changes one.
- **Not backed up offsite.** The nightly Longhorn backup to the NAS does include it.

## Staff

Two gates decide access:

1. **The Pocket ID group** (`aross`, `labs` or `odoo-labs-test`) decides who may authenticate at all. Pocket ID shows its own refusal to anyone outside the group.
2. **The Odoo user** decides what they can do: user type (Internal User, or Portal for customers) and app groups.

Sign-up is invitation-only (`auth_signup.invitation_scope = b2b`, set in `files/setup.py`; the Website app would otherwise default it to free sign-up, which turns every Pocket ID user into a portal account on first sign-in). A Pocket ID user with no Odoo account and no invitation is refused.

- **Onboarding:** add the person to the Pocket ID group; in Odoo (Settings → Users & Companies → Users → New) create them with their email, set the user type and app groups, then use *Invite*. They click the invitation link, choose "Log in with Pocket ID", and Odoo binds that Pocket ID identity to the account. Later logins are matched by Pocket ID's `sub`.
- **Admin:** set the user type to Internal User and add *Administration → Settings*. An administrator still only sees the apps whose groups they hold, so tick the app groups too; to give someone exactly what the `admin` account has, mirror its groups: `env['res.users'].search([('login', '=', '<login>')], limit=1).write({'groups_id': [(6, 0, env.ref('base.user_admin').groups_id.ids)]})`. The password account `admin` is the break-glass login; see Admin password below.
- **Offboarding:** archive the user in Odoo, then remove them from the Pocket ID group.
- **Unblocking someone** who cannot get in: `kubectl -n <namespace> exec deploy/odoo -c odoo -- bash -c 'odoo shell -d odoo --db_host="$HOST" --db_port="$PORT" --db_user="$USER" --db_password="$PASSWORD"'` and inspect `env['res.users'].search([('login','=',...)]).groups_id`, or the `auth_oauth_provider` record.

## Admin password

The OpenBao value is used once, on first init. After changing the password in Odoo, store the new one without it appearing on screen or in argv:

```bash
read -rsp 'new admin password: ' pw; echo
f=$(mktemp /dev/shm/seed-XXXXXX); printf '{"ODOO_ADMIN_PASSWORD":"%s"}' "$pw" > "$f"
bao kv put -mount=consumers john2143-com/<namespace>/odoo-admin @"$f"; shred -u "$f"; unset pw
```

## Edge

`workloads/odoo/templates/httproute.yaml` has three rules on each host (`odoo.routeRules` in `templates/_helpers.tpl`):

- `/web/database`, `/xmlrpc`, `/jsonrpc`: `lan-only` (home LAN and John's tailnet), on every host.
- Paths that carry arbitrary request bodies (back-office writes, chatter, live chat, uploads, website editor, websocket): rate limits plus the host's CrowdSec bouncer.
- Everything else: rate limits plus the host's CrowdSec bouncer.

The bouncer differs by host, which is why each booking host has its own HTTPRoute (`odoo-<id>-booking`): on `o.*` it is `crowdsec-bouncer` (or `crowdsec-bouncer-noappsec` for bodies), which enforces IP bans; on the booking host it is `crowdsec-bouncer-appsec-only`, which 403s the single request that trips an AppSec rule and never consults the ban list, the community blocklist or bans earned on other hosts. A customer filling in the booking form must never be locked out of everything else (`scripts/validations/booking-never-ban.sh`). Both hostnames serve the same Odoo, so the back office is reachable on the booking host too — behind the same login, with `/web/database` and the XML-RPC APIs still LAN-only.

No CrowdSec scenario bans on request volume or response code (docs/public-edge.md), so normal shop and back-office use cannot trip one; exploit signatures and AppSec still apply.

When a customer or staff member reports a 403, check for a CrowdSec decision on their address and remove it if the address is not malicious:

```bash
kubectl -n crowdsec exec deploy/crowdsec-lapi -- cscli decisions list --ip <addr>
kubectl -n crowdsec exec deploy/crowdsec-lapi -- cscli decisions delete --ip <addr>
```
