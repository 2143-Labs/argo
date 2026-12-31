# FreePBX: the business phone line

FreePBX 17 on Asterisk 22, in namespace `freepbx`. Chart: `workloads/freepbx`. Admin UI:
https://pbx.ts.2143.me/admin (LAN and tailnet only). The carrier is VoIP.ms. The build record,
with every setting that was entered by hand, is [2026-12-28-freepbx.md](2026-12-28-freepbx.md).

Commands are for fish and bash alike.

## Phone is broken

In the VoIP.ms portal: DID Numbers → Manage DID → edit the number → Routing → **Call Forwarding**
to the cell. That takes the PBX out of the path. Fix the PBX, then set Routing back to the
`freepbx` sub-account.

## Calls stop entirely

Check the VoIP.ms prepaid balance first. Automatic recharge is off on purpose.

## Home IP changed

Until this is updated, calls may have one-way audio. In FreePBX: Settings → Asterisk SIP
Settings → External Address, then:

```bash
kubectl -n freepbx exec deploy/freepbx -- fwconsole restart
```

## Health

```bash
kubectl -n freepbx get pods
kubectl -n freepbx exec deploy/freepbx -- asterisk -rx 'pjsip show registrations'
```

`db-0` and `freepbx-*` are Running and Ready, and the trunk shows `Registered`.

## Where things live

- Call settings are in MariaDB and the two volumes `freepbx-etc` and `freepbx-var`, **not in git**.
- Secrets are in OpenBao, mount `consumers`: `john2143-com/freepbx/freepbx-db` and
  `john2143-com/freepbx/setup`. Editing `setup` does not change FreePBX; change the value in the
  GUI as well.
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
