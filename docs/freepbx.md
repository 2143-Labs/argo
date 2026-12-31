# FreePBX: the business phone line

FreePBX 17 on Asterisk 22, in namespace `freepbx`. Chart: `workloads/freepbx`. Admin UI:
https://pbx.ts.2143.me/admin (LAN and tailnet only). The carrier is VoIP.ms. The build record,
with the settings entered by hand that day, is [2026-12-28-freepbx.md](2026-12-28-freepbx.md). The
menu, recording and home IP settings below replaced some of them on 2026-12-30.

Commands are for fish and bash alike.

## Phone is broken

In the VoIP.ms portal: DID Numbers → Manage DID → edit the number → Routing → **Call Forwarding**
to the cell. That takes the PBX out of the path. Fix the PBX, then set Routing back to the
`freepbx` sub-account.

## Calls stop entirely

Check the VoIP.ms prepaid balance first. Automatic recharge is off on purpose. VoIP.ms emails
`john2143@m.2143.me` when the balance falls below $10 (portal: Account Settings → Notifications →
Balance Threshold).

## Home IP changed

Automatic, within about 80 minutes. External Address (Settings → Asterisk SIP Settings) is the
name `ts.john2143.com`, which CronJob `ddns/desec-ddns` keeps current and Asterisk looks up again
every 5 minutes. Calls may have one-way audio until then. To force it:

```bash
kubectl -n freepbx exec deploy/freepbx -- fwconsole restart
```

Do not use `m.2143.me` or `john2143.com` there: inside the cluster they resolve to a LAN address.

## What a caller hears

```
"This call is being recorded" (not recorded) → recording starts → menu
  1 → AI agent → may transfer to John's cell or voicemail
      AI unavailable or over its monthly limit → voicemail
  2 → voicemail
  3 → John's cell (he presses 1 to accept) → no answer → voicemail
  nothing pressed → menu once more → voicemail
```

These are FreePBX settings, not git:

| Where | Setting |
|---|---|
| Connectivity → Inbound Routes → `main-line` | Destination: Announcement `recording-notice` |
| Applications → Announcements → `recording-notice` | Recording `notice-recorded`, no skipping, then Call Recording `record-after-notice` |
| Applications → Call Recording → `record-after-notice` | Force, then IVR `main` |
| Applications → IVR → `main` | Recording `menu-ai` (or `menu-basic` with the AI off); options 1, 2, 3; timeout and invalid go to Voicemail 101 |
| Settings → Advanced Settings → Call Record Option | **No**. With Yes, FreePBX records only while two people are connected, and the menu and voicemail parts are empty |
| Admin → Custom Destinations → `AI agent` | `ava-agent,s,1` |

Maryland requires everyone on a call to consent to recording, so keep the notice first. Calls made
from the softphone play no notice and are not recorded.

Recordings are under Reports → CDR Reports. They are deleted after 90 days
(`recordingRetentionDays` in `workloads/freepbx/values.yaml`), and so are the AI's transcripts.

To replace a computer voice, upload your own file under the same name in Admin → System Recordings.

## AI agent

[AVA](https://github.com/hkjarral/AVA-AI-Voice-Agent-for-Asterisk), Deployment `ava` in namespace
`freepbx`. Admin UI: https://ava.ts.2143.me (LAN and tailnet only), user `admin`.

| To change | Go to |
|---|---|
| What the AI says and may do | AVA → Agents → receptionist → Prompt → Save. It applies to the next call |
| The monthly limit ($10) | https://aistudio.google.com/spend, the phone project → Monthly spend cap |
| How much is spent | The same page. It can lag by up to a day. AVA does not record cost |
| What was said on a call | AVA → Call History (transcript, transfers, errors). The audio is in FreePBX → CDR Reports |
| The model or voice | AVA → Providers → google_live, then restart `ava` |
| Whether callers reach the AI | FreePBX → Applications → IVR → `main`, option 1 |

AVA talks straight to Google (Gemini 4 Live) with a key from an AI Studio project used for nothing
else. Google applies the spend cap about 10 minutes late, so spend can pass it slightly. Keep
auto-reload off if the account is prepaid.

If Google refuses or drops a call, the caller goes to voicemail. AVA 8.0.4 would hang up instead;
initContainer `prepare` in `workloads/freepbx/templates/ava.yaml` patches that one line.

**Replace the Google key:** this keeps the other two values. Both pods restart by themselves
within about 10 minutes.

```fish
read -x -s -P 'Google key: ' GOOGLE_API_KEY
jq -n '{GOOGLE_API_KEY:env.GOOGLE_API_KEY}' | bao kv patch -mount=consumers john2143-com/freepbx/ava -
set -e GOOGLE_API_KEY
```

**Turn the AI off:** FreePBX → Applications → IVR → `main`: option 1 → Extension 101, Announcement →
`menu-basic`, Submit, Apply Config. To turn it back on: option 1 → Custom Destinations → `AI agent`,
Announcement → `menu-ai`.

**It is down, or option 1 always goes to voicemail:**

```bash
kubectl -n freepbx get pods -l app=ava
kubectl -n freepbx logs deploy/ava -c engine --tail=50
kubectl -n freepbx exec deploy/freepbx -c freepbx -- asterisk -rx 'ari show apps'
kubectl -n freepbx rollout restart deploy/ava
```

`ari show apps` must list `asterisk-ai-voice-agent`. If it does and the pod is Ready, look for
`Google Live WebSocket closed` in the log: its `reason` is Google's own message (over the cap, bad
key, unknown model). If the pod is stuck in `Init`, read `kubectl -n freepbx logs deploy/ava -c prepare`.

**Test it without a phone:** the PBX calls its own number, presses 8 (an unannounced option that
always reaches the AI) and asks a question. It takes about a minute. Then look at AVA → Call History.

```bash
kubectl -n freepbx exec deploy/freepbx -c freepbx -- bash -c 'asterisk -rx "channel originate Local/$(cat /run/setup/DID)@from-internal extension press8@ai-selftest"'
```

**First admin password:** it is printed once, on the very first start. In Grafana -> Explore -> Loki,
run `{namespace="freepbx", container="admin"} |= "Password:"` over the day of the install
(2026-12-31). Change it after the first login: logs are kept centrally.

**Update:** read the release notes, change both `ava*Image` tags and digests in
`workloads/freepbx/values.yaml` in a PR, then run the test above. Settings are on volume `ava-data`;
`ava-seed` in git is used on first start only.

## Health

```bash
kubectl -n freepbx get pods
kubectl -n freepbx exec deploy/freepbx -- asterisk -rx 'pjsip show registrations'
```

`db-0`, `freepbx-*` and `ava-*` are Running and Ready, and the trunk shows `Registered`.

After FreePBX restarts, calls out fail with "all circuits busy" for about a minute.

## Where things live

- Call settings are in MariaDB and the two volumes `freepbx-etc` and `freepbx-var`, **not in git**.
  Exceptions: `extensions_custom.conf`, `ari.conf` and the recording clean-up job are written from
  `workloads/freepbx/templates/freepbx.yaml` at every pod start.
- Secrets are in OpenBao, mount `consumers`: `john2143-com/freepbx/freepbx-db`,
  `john2143-com/freepbx/setup` and `john2143-com/freepbx/ava` (Google key, ARI password, AVA
  session secret). Editing `setup` does not change FreePBX; change the value in the GUI as well.
  After changing `ARI_PASSWORD`, both pods restart by themselves.
- Texts never reach the PBX. They are at https://sms.voip.ms and in email.

## Monthly update

```bash
kubectl -n freepbx exec deploy/freepbx -- bash -c 'fwconsole ma upgradeall && fwconsole reload && fwconsole restart'
```

Then make one test call. Subscribe to
https://github.com/FreePBX/security-reporting/security/advisories for security fixes.

## Image update

1. Verify the new image, with its digest in place of `<digest>`. Exit status 0 means it is signed:
   ```bash
   gh attestation verify oci://ghcr.io/escomputers/freepbx@<digest> --repo escomputers/freepbx-docker --signer-workflow escomputers/freepbx-docker/.github/workflows/publish-image.yml
   ```
2. Take a [Longhorn snapshot](longhorn-volume-snapshots.md) of `freepbx-etc`, `freepbx-var` and
   `data-db-0`.
3. Change the tag and digest together in `workloads/freepbx/values.yaml`, in a PR.

To go back, revert the PR and restore all three snapshots together.

`/etc` and `/var` are volumes, filled from the image only on first start. A new image does not
update the files in them.

## Restore from backup

1. In a PR, set `replicas: 0` on Deployment `freepbx` and StatefulSet `db`.
2. Restore the **same night's** Longhorn backup of `freepbx-etc`, `freepbx-var` and `data-db-0`.
3. In a PR, set both back to `replicas: 1`.

## Hand a line to someone

Create extension `102` with their cell in Follow Me, and point that line's inbound route (or IVR
option 1) at it. For its texts, add their address to the number's SMS/MMS Email Address in
VoIP.ms, separated by a comma.
