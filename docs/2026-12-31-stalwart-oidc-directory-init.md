# Webmail sign-in "could not finish signing you in": Stalwart's OIDC directory caches its first fetch failure

Date: 2026-12-31

**Status: fixed in place, guarded in the chart.** Restarting Stalwart restored sign-in; a chart
init container (`charts/stalwart`) now waits for Pocket ID's discovery document before Stalwart starts.

## Symptom

`https://mail.ts.2143.me` accepted the Pocket ID login and then failed on the callback:
*"Sign-in did not work — We could not finish signing you in."* Mail delivery over SMTP was unaffected.

## What was wrong

Bulwark's pod log named it at the moment of the callback:

```
stalwart-context: could not verify the sign-in with the mail server: Failed to verify JMAP session
  serverUrl: https://stalwart.ts.2143.me  status: 502  upstreamStatus: 500
```

Stalwart's own log gave the reason:

```
ERROR Store not configured (store.not-configured) listenerId = "http", localPort = 8080
  details = "Directory is unavailable because it failed to initialize"
  reason  = "Provider error: Discovery HTTP error: HTTP status server error (503 Service Unavailable)
             for url (https://au.2143.me/.well-known/openid-configuration)"
```

Stalwart fetches the OIDC discovery document **once, at startup**, and caches a failure for the
life of the process. Upstream calls this won't-fix (`support.stalw.art/t/stalwart-unable-to-recover-from-transient-oidc-errors-during-startup/80`):
"make sure that Stalwart is started after the OIDC provider". Its `Configuration build error
(registry.build-error) source = "Directory"` at startup was the only place the failure appeared.

The discriminator, matching the same failure at another estate:

| Request to `https://stalwart.ts.2143.me/jmap/session` | before | after |
|---|---|---|
| anonymous | 200 | 200 |
| `Authorization: Bearer bogus` | **500** | **401** |

A token Stalwart never issued must be refused with 401. 500 means the request never reached token
validation — the directory provider is unavailable. Bulwark verifies the sign-in with the token
Pocket ID just issued, gets the 500, and shows the sign-in error.

## Why it started on 2026-12-28

Node `big` rebooted at 02:44:12Z. Stalwart and Pocket ID both run there and both pods came back in
the same second; Stalwart's one discovery fetch reached `au.2143.me` while Pocket ID was not yet
ready, Traefik answered 503, and the directory stayed failed for the next three days. App
passwords, SMTP, IMAP and mail delivery do not consult the directory, so only the interactive webmail
sign-in was broken.

## Fix

- **Recovery:** `kubectl -n stalwart rollout restart deploy/stalwart-stalwart`. The directory
  re-fetches at startup (now 200) and the bogus-bearer probe answers 401 again.
- **Guard:** `charts/stalwart/templates/statefulset.yaml` gains a `wait-for-oidc` init container
  that polls `oidcDiscovery.url` (`values.yaml`) for up to `waitSeconds` (180 s) before Stalwart
  starts. It is bounded: if Pocket ID is genuinely down past the deadline, Stalwart starts anyway,
  so an OIDC outage never holds inbound SMTP and IMAP down.

## Residual risk

The underlying behaviour is Stalwart 0.16.27's and has no configuration knob. The init container
removes the startup-ordering race (the recurring trigger: any restart wave that restarts both pods);
a directory that fails its fetch for another reason while Stalwart is already running still needs a
Stalwart restart. Nothing probes the bogus-bearer response automatically yet.
