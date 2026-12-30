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
| The monthly limit ($10), the model, the OpenAI key | https://llm.2143.me/ui, virtual key `phone-ai` |
| How much is spent | Grafana dashboard "LiteLLM proxy"; ntfy alerts below $2 left and at the limit; AVA → Call History for each call |
| Whether callers reach the AI | FreePBX → Applications → IVR → `main`, option 1 |

LiteLLM checks the limit when a call connects, so a call in progress can finish slightly over it.
AVA's network policy allows no AI service except LiteLLM.

**Raise the limit:** https://llm.2143.me/ui → Virtual Keys → `phone-ai` → Edit → Max Budget.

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

`ari show apps` must list `asterisk-ai-voice-agent`. If it does and the pod is Ready, check the
key's budget in LiteLLM.

**Test it without a phone:** this plays a scripted caller to the AI for 45 seconds. Then look at
AVA → Call History.

```bash
kubectl -n freepbx exec deploy/freepbx -c freepbx -- asterisk -rx 'channel originate Local/s@ava-agent/n extension talk@ai-selftest'
```

**Lost the admin password:** `kubectl -n freepbx logs deploy/ava -c admin | grep Password:` shows the
first one, if it was never changed.

**Update:** read the release notes, change both `ava*Image` tags and digests in
`workloads/freepbx/values.yaml` in a PR, then run the test above. Settings are on volume `ava-data`;
`ava-seed` in git is used on first start only.

If OpenAI or LiteLLM drops out in the middle of a call, AVA hangs up and the caller has to ring back.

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
  `john2143-com/freepbx/setup` and `john2143-com/freepbx/ava` (LiteLLM key, ARI password, AVA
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
