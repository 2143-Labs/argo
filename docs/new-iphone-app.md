# iPhone apps: from a new app to TestFlight

How our iPhone apps (Tauri, bundle built by Xcode) get to testers, and how to add one. One
command per app builds, signs, uploads and waits until Apple has accepted the build:

```fish
fj actions dispatch testflight.yml master -r 2143-Labs/Slapp
fj actions dispatch testflight.yml main -r 2143-Labs/sunspot
fj actions dispatch testflight.yml main -r 2143-Labs/photo-streams
```

| App | Repository | Bundle ID |
|---|---|---|
| Sunspot Pets | `2143-Labs/sunspot` | `pet.sunspot.app` |
| Slapp ("Slapp Chat" at Apple) | `2143-Labs/Slapp` | `dev.slapp.client` |
| Photo Streams | `2143-Labs/photo-streams` | `cloud.john2143.photostreams` |

## How it works

1. Someone dispatches `testflight.yml` on the default branch. It never runs on a push or a pull request.
2. The MacBook runner `forgejo-mac` takes the job (labels `self-hosted`, `macos`; set up in dotfiles, guide "darwin-hosts"). With the lid closed the job waits.
3. `scripts/ios-signing.sh` from this repository reads `consumers/john2143-com/default/appstore` with the job's own OIDC token (role `ios-release`, `scripts/bao-forgejo-ci.sh`). No secret is stored in Forgejo.
4. It finds or makes the store profile `CI <bundle-id>`, runs the app's own build command, and polls App Store Connect until the build is `VALID`.

The distribution certificate goes into a keychain that Tauri makes for the build and deletes. **The Apple account in Xcode is not used**: its sign-in ran out without notice on 2026-12-27, and exports then failed with `No Accounts`. The API key has the role App Manager, which may make profiles but not use Apple's cloud signing. That needs Admin, and an Admin key in CI could manage the whole team.

## Add an app

**By hand, once** (Apple offers no API for steps 1 and 3 that our key may use):

1. [Identifiers](https://developer.apple.com/account/resources/identifiers/list): register the App ID.
   - Every part of the bundle ID must start with a letter. Tauri refuses `me.2143.…`.
   - It can never change after the first upload.
   - Tick only the capabilities the app's `.entitlements` file asks for, such as Push Notifications or NFC. Camera, microphone, location, Bluetooth and local network are texts in `Info.ios.plist`, not capabilities.
2. Accept any new agreement that App Store Connect shows. Uploads fail until then.
3. [App Store Connect](https://appstoreconnect.apple.com/apps) > **+** > **New App**: iOS, a name nobody else uses, the bundle ID, any SKU.

**In the app's repository:**

4. It must belong to `2143-Labs`: the MacBook runner is registered for that organisation only. Jobs of a `John2143/…` repository would wait for ever.
5. Actions must be on. Repositories that came from GitHub have it off: Settings > Units, or `edit_repo` with `has_actions`.
6. `tauri.conf.json` has the bundle ID; `Info.ios.plist` has a text for each permission the app asks for. The app icon must have no alpha channel, and `tauri icon` always writes one: Slapp's `release` command shows how to fill the corners and drop it.
7. `flake.nix` has a dev shell `ios` for `aarch64-darwin`: Rust with the iOS targets and `llvm-tools`, Node, CocoaPods. Copy it from Slapp.
8. A build command that takes the build number and uploads. Copy the `release` command of Slapp's dev script. The build number is the minutes since 1970.
9. `testflight.yml`. Copy Slapp's `.forgejo/workflows/testflight.yml` and change the bundle ID and the command.

**In this repository:**

10. Add the repository to the role `ios-release` in `scripts/bao-forgejo-ci.sh`, merge, and run the script (an admin sign-in to OpenBao is needed).
11. Add the app to the table above.

Then dispatch the workflow. Green means Apple has accepted the build. If the log also warns about the encryption question, nobody can install the build until John has answered it (see Testers).

## Testers

- **Internal:** up to 100 people who are users of our App Store Connect team. No review. A group with automatic distribution gets every build at once.
- **External:** anyone, by email or link. The first build of a version needs Apple's Beta App Review by a person. The app must have a way in for the reviewer: a demo account under Test Information, and a note on what works without our hardware.
- **Encryption question:** an app that uses only HTTPS and the system's encryption sets `ITSAppUsesNonExemptEncryption` to `false` in `Info.ios.plist`. An app with its own end-to-end encryption (Slapp, photo-streams) must not copy that line without checking: John answers the question in App Store Connect, per build, until it is settled.

**A build stops working 90 days after its upload.** For Sunspot, set `testflight_expires_utc` in `workloads/sunspot-watch/values.yaml`; `sunspot-watch` warns 14 days before. Photo Streams has a board card that falls due 14 days before, and each upload moves it. Slapp has no warning yet.

## Renewing

| What | Ends | What to do |
|---|---|---|
| Distribution certificate | 2027-12-27 | Make a new one in Xcode > Settings > Accounts > Manage Certificates, then store it again (below). |
| Store profiles | with the certificate | Nothing. The script makes new ones, also after a capability changes. |
| App Store Connect key `CVA4AARPV9` | never | If it leaks: revoke it in App Store Connect > Users and Access > Integrations, make a new team key with the role App Manager, and store it. |

The entry `appstore` has the fields `key` (the `.p8`), `key_id`, `issuer`, `team_id`, `p12` (base64), `p12_password` and `certificate_serial`. `scripts/ios-store-secrets.sh` on the MacBook writes all of them. A second copy of only the key is in the cloud OpenBao, `t-sunspot` `kv/ci/appstore`, for Sunspot's `just app-testflight`: change it too.

## When it fails

| Message | Cause and fix |
|---|---|
| The job stays `waiting` | The MacBook is asleep or logged out, or the repository is not in `2143-Labs`. |
| The workflow is not found | Actions is off for the repository (step 5). |
| `App Store Connect has no app for …` | Step 3 was not done. |
| `has no App ID …` | Step 1 was not done. |
| `The distribution certificate … is revoked or expired` | See Renewing. |
| OpenBao answers 400 or 403 | The repository is not in the role `ios-release`, or the run is not a dispatch on `main` or `master`. |
| `doesn't include the … entitlement` | The capability is missing on the App ID. Tick it and dispatch again. |
| `exportArchive No Accounts` | The build ran without `ios-signing.sh` and Xcode's sign-in has run out: Xcode > Settings > Accounts. |
| `Invalid large app icon … alpha channel (90717)` | The icon has transparency (step 6). `sips -g hasAlpha <icon>.png` must say `no`. |
| Green, but testers see no build; `Missing Compliance` | The encryption question is open (see Testers). |
| `Apple refused the build` | The reason is in App Store Connect > TestFlight and in Apple's email. |

Before trusting a change to `ios-signing.sh`, run it on the MacBook with `UPLOAD=0`, `APPSTORE_JSON` set to a file with the fields above, and a build command that does not upload.
