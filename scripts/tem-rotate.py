#!/usr/bin/env python3
"""Rotate the Scaleway TEM SMTP credential in OpenBao and prove the result.

The credential lives in OpenBao at consumers/data/shared/mail/scaleway-tem-smtp with fields
TEM_SMTP_SERVER, TEM_USERNAME, API_ACCESS_KEY_ID and API_SECRET_KEY. Scaleway's SMTP mapping
is opaque: TEM_USERNAME is the Project ID of the project the TEM domain lives in (the SMTP
username), and API_SECRET_KEY is the secret key of a Scaleway IAM API key whose policy grants
Transactional Email. Sending over the SMTP relay specifically needs
TransactionalEmailEmailSmtpCreate; a 535 at AUTH means the key is not permitted to send.
TEM_SMTP_SERVER and API_ACCESS_KEY_ID are carried for reference (see
docs/2026-09-20-stalwart-tem-outbound.md and docs/2026-09-21-pocket-id-smtp.md).

Rotation stages a new Scaleway API key for the same IAM principal while the old one keeps
working, so no consumer ever holds a dead credential: issue -> propagate -> verify -> retire.
Every mutating subcommand prints what it would do unless --apply is given. No credential value
is ever passed in argv or written to stdout: Scaleway calls carry it in a header, OpenBao writes
go through 0600 temp files, and every known secret in output is replaced by ***.

What is automated:
  audit, status   OpenBao metadata, Scaleway key metadata, cluster Secret/ConfigMap scan by
                  value, per-namespace Secret comparison, last verify state.
  issue           creates an API key with POST /iam/v1alpha1/api-keys for the bearer of the
                  current key when that key is allowed to create keys (IAMAPIKeyCreate), or
                  accepts a supplied new key (.--access-key plus --secret-key-file or --prompt).
                  The new credential is staged in a 0600 state file; OpenBao is not touched yet.
  propagate       writes the staged TEM_USERNAME/API_SECRET_KEY into OpenBao through a 0600
                  JSON temp file, force-syncs every ExternalSecret that extracts the entry
                  (namespace default, stalwart, odoo-labs, odoo-aross, odoo-labs-test, book-2143
                  and book-aross if deployed, and freepbx postfix-sasl and ava-smtp), waits for
                  the rendered Secrets, then restarts the consumers. Stalwart's restart costs
                  about two minutes of mail; each Odoo restarts once (Recreate, brief downtime).
  verify          sends one test message through smtp.tem.scaleway.com:587 with STARTTLS and
                  AUTH, checks the Scaleway key, and checks each namespace's Secret carries the
                  current credential.
  retire          deletes the old API key with DELETE /iam/v1alpha1/api-keys/{access_key} when
                  the current key has IAMAPIKeyDelete, or prints the exact console steps; then
                  checks the old credential is rejected and clears the rotation state.

What is manual (cannot be reached by this script):
  - Pocket ID holds its own copy in its SQLite database, entered at
    https://au.2143.me/settings/admin/application-configuration. After propagate and before
    retire, change SMTP Password there to the new secret (SMTP User is the Project ID and does
    not change on a key rotation). retire --apply requires --pocket-id-updated after that.
  - If Scaleway refuses API key creation or deletion (403), create/delete the key in the
    Scaleway console (https://console.scaleway.com/iam/api-keys) and stage/confirm with the
    commands this script prints.
  - A change of TEM_USERNAME (Project ID) also needs Stalwart's `tem` MtaRoute authUsername
    updated via JMAP (it stores the literal Project ID; docs/2026-09-20-stalwart-tem-outbound.md)
    and Pocket ID's SMTP User field updated. A secret-key rotation leaves both alone.

Usage:
  tem-rotate.py audit [--json]
  tem-rotate.py issue [--apply] [--access-key AK (--secret-key-file FILE | --prompt)]
                      [--username PROJECT_ID] [--description TEXT] [--discard-pending]
  tem-rotate.py propagate [--apply]
  tem-rotate.py verify [--json] [--skip-mail] [--from ADDR] [--to ADDR]
  tem-rotate.py retire [--apply] [--pocket-id-updated]
  tem-rotate.py status
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import smtplib
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate

BAO_MOUNT = "consumers"
SECRET_KEY = "shared/mail/scaleway-tem-smtp"
FIELDS = ("TEM_SMTP_SERVER", "TEM_USERNAME", "API_ACCESS_KEY_ID", "API_SECRET_KEY")
CONTEXT = os.environ.get("KUBE_CONTEXT", "closet-as-admin")

SCW_API = "https://api.scaleway.com"
SMTP_HOST = "smtp.tem.scaleway.com"
SMTP_PORT = 587
MAIL_FROM = "terminals@m.2143.me"
MAIL_TO = "john2143@m.2143.me"

# ExternalSecrets that extract shared/mail/scaleway-tem-smtp through ClusterSecretStore
# openbao-shared-mail. Secret keys rendered by the tem-smtp entries are the vault field names
# verbatim; the two FreePBX entries template the same login into postfix's sasl map and AVA's
# SMTP_USERNAME/SMTP_PASSWORD.
EXTERNALS = (
    dict(namespace="default", es="tem-smtp", secret="tem-smtp", kind="tem-smtp"),
    dict(namespace="stalwart", es="tem-smtp", secret="tem-smtp", kind="tem-smtp"),
    dict(namespace="odoo-labs", es="tem-smtp", secret="tem-smtp", kind="tem-smtp"),
    dict(namespace="odoo-aross", es="tem-smtp", secret="tem-smtp", kind="tem-smtp"),
    dict(namespace="odoo-labs-test", es="tem-smtp", secret="tem-smtp", kind="tem-smtp"),
    # Easy!Appointments was retired (namespaces book-2143 and book-aross deleted,
    # docs/odoo.md); kept here so a restore is covered.
    dict(namespace="book-2143", es="tem-smtp", secret="tem-smtp", kind="tem-smtp", optional=True),
    dict(namespace="book-aross", es="tem-smtp", secret="tem-smtp", kind="tem-smtp", optional=True),
    dict(namespace="freepbx", es="postfix-sasl", secret="postfix-sasl", kind="postfix-sasl"),
    dict(namespace="freepbx", es="ava-smtp", secret="ava-smtp", kind="ava-smtp"),
)

# Workloads whose environment is read at process start, so a new Secret needs a restart.
# Reloader also watches these Secrets (reloader.stakater.com/auto: "true"), but the explicit
# restart is what this script can wait for and report.
CONSUMERS = (
    dict(namespace="stalwart", workload="deployment/stalwart-stalwart",
         note="Stalwart relay: restart interrupts mail for about 2 minutes"),
    dict(namespace="default", workload="deployment/asciinema", note="asciinema SMTP submission"),
    dict(namespace="odoo-labs", workload="deployment/odoo",
         note="Odoo o.2143.me (Recreate: brief downtime)"),
    dict(namespace="odoo-aross", workload="deployment/odoo",
         note="Odoo o.aross.studio (Recreate: brief downtime)"),
    dict(namespace="odoo-labs-test", workload="deployment/odoo",
         note="Odoo test copy (Recreate: brief downtime)"),
    dict(namespace="book-2143", workload="deployment/booking", optional=True, note="booking (retired)"),
    dict(namespace="book-aross", workload="deployment/booking", optional=True, note="booking (retired)"),
    dict(namespace="freepbx", workload="deployment/freepbx", note="FreePBX postfix mail"),
    dict(namespace="freepbx", workload="deployment/ava", note="FreePBX AVA mail"),
)

STATE_DIR = os.path.expanduser("~/.local/state/tem-rotation")
STATE_FILE = os.path.join(STATE_DIR, "rotation.json")
LAST_VERIFY = os.path.join(STATE_DIR, "last-verify.json")

POCKET_ID_NOTE = ("Pocket ID keeps its own copy in its database: change SMTP Password at "
                  "https://au.2143.me/settings/admin/application-configuration")


class Fail(Exception):
    pass


_SECRETS: list[str] = []


def redact(text: str) -> str:
    for value in _SECRETS:
        if value:
            text = text.replace(value, "***")
    return text


def mask(value: str) -> str:
    """Show enough of an identifier to recognize it without printing the whole value."""
    if not value:
        return "(missing)"
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}...{value[-4:]}"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run(cmd, env=None, input_bytes=None, check=True):
    proc = subprocess.run(cmd, input=input_bytes, capture_output=True, env=env)
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    if check and proc.returncode != 0:
        raise Fail(redact(f"{' '.join(cmd[:4])}... failed ({proc.returncode}): {err.strip()[:400]}"))
    return proc.returncode, out, err


def require_token() -> None:
    rc, out, err = run(["bao", "token", "lookup", "-format=json"], check=False)
    if rc != 0:
        raise Fail("no usable OpenBao token: run `bao login -method=oidc` first")
    info = json.loads(out)
    policies = info.get("data", {}).get("policies", [])
    if not any(p in ("root", "openbao-admin") for p in policies):
        raise Fail(f"token lacks openbao-admin (policies: {policies})")


# ---------------------------------------------------------------- OpenBao

def bao_kv_get(path: str, missing_ok: bool = False) -> dict:
    rc, out, err = run(["bao", "kv", "get", "-mount=" + BAO_MOUNT, "-format=json", path], check=False)
    if rc != 0:
        if missing_ok and "No value found" in err:
            return {}
        raise Fail(redact(f"bao kv get {path} failed ({rc}): {err.strip()[:300]}"))
    body = json.loads(out)["data"]
    return body.get("data", body)


def _scrub(path: str) -> None:
    """Zero a temp file that held a value, then unlink it."""
    try:
        with open(path, "r+b") as handle:
            handle.write(b"\0" * os.path.getsize(path))
        os.unlink(path)
    except OSError:
        pass


def bao_kv_put(path: str, fields: dict) -> None:
    """Write the whole KV entry from a 0600 JSON file: no value appears in argv or ps."""
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=STATE_DIR, prefix=".put-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({k: str(v) for k, v in fields.items()}, handle)
        run(["bao", "kv", "put", "-mount=" + BAO_MOUNT, path, "@" + name])
    finally:
        _scrub(name)


def kv_metadata() -> dict:
    rc, out, _err = run(["bao", "kv", "metadata", "get", "-mount=" + BAO_MOUNT, "-format=json",
                         SECRET_KEY], check=False)
    if rc != 0:
        return {}
    body = json.loads(out).get("data", {})
    return {k: body.get(k) for k in ("current_version", "created_time", "updated_time",
                                     "custom_metadata")}


def load_credential() -> dict:
    fields = bao_kv_get(SECRET_KEY)
    for key in ("TEM_USERNAME", "API_ACCESS_KEY_ID", "API_SECRET_KEY"):
        if fields.get(key):
            _SECRETS.append(str(fields[key]))
    return fields


# ---------------------------------------------------------------- rotation state

def load_state() -> dict:
    state: dict = {"pending": None, "previous": None}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                state.update(loaded)
        except (OSError, ValueError) as exc:
            raise Fail(f"cannot read rotation state {STATE_FILE}: {exc}")
    for slot in ("pending", "previous"):
        blob = state.get(slot) or {}
        if isinstance(blob, dict):
            for key in ("access_key", "secret_key", "username"):
                if blob.get(key):
                    _SECRETS.append(str(blob[key]))
    return state


def save_state(state: dict) -> None:
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".state-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(state, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r+b") as old:
                    old.write(b"\0" * os.fstat(old.fileno()).st_size)
                    old.flush()
                    os.fsync(old.fileno())
            except OSError:
                pass
        os.replace(tmp, STATE_FILE)
        os.chmod(STATE_FILE, 0o600)
    except BaseException:
        _scrub(tmp)
        raise


def read_last_verify() -> dict:
    if not os.path.exists(LAST_VERIFY):
        return {}
    try:
        with open(LAST_VERIFY, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- cluster

def force_sync(namespace: str, name: str) -> None:
    run(["kubectl", "--context", CONTEXT, "-n", namespace, "annotate", "externalsecret", name,
         f"force-sync={time.time_ns()}", "--overwrite"])


def es_status(namespace: str, name: str) -> tuple[str, dict | None]:
    """Return ('missing'|'ready'|'notready', object or None) for an ExternalSecret."""
    rc, out, _ = run(["kubectl", "--context", CONTEXT, "-n", namespace, "get", "externalsecret",
                      name, "-o", "json"], check=False)
    if rc != 0:
        return "missing", None
    try:
        obj = json.loads(out)
    except ValueError:
        return "notready", None
    conds = (obj.get("status") or {}).get("conditions") or []
    ready = next((c.get("status") for c in conds if c.get("type") == "Ready"), None)
    return ("ready" if ready == "True" else "notready"), obj


def secret_keys(namespace: str, name: str) -> dict:
    """Return the Secret's data keys mapped to their decoded values (never printed)."""
    rc, out, _ = run(["kubectl", "--context", CONTEXT, "-n", namespace, "get", "secret", name,
                      "-o", "json"], check=False)
    if rc != 0:
        return {}
    data = json.loads(out).get("data") or {}
    return {k: base64.b64decode(v).decode("utf-8", "replace") for k, v in data.items()}


def workload_exists(namespace: str, workload: str) -> bool:
    rc, _, _ = run(["kubectl", "--context", CONTEXT, "-n", namespace, "get", workload, "-o", "name"],
                   check=False)
    return rc == 0


def restart_workload(namespace: str, workload: str) -> tuple[bool, str]:
    run(["kubectl", "--context", CONTEXT, "-n", namespace, "rollout", "restart", workload])
    rc, _, err = run(["kubectl", "--context", CONTEXT, "-n", namespace, "rollout", "status",
                      workload, "--timeout=600s"], check=False)
    return rc == 0, redact(err.strip()[:300])


def scan_cluster(needles: list[tuple[str, str]]) -> list[dict]:
    """Find every Secret/ConfigMap carrying any of the given values. Values are never printed.

    needles is a list of (label, value); the result records the label, never the value."""
    wanted = [(label, value) for label, value in needles if value and len(value) >= 8]
    if not wanted:
        return []
    rc, out, err = run(["kubectl", "--context", CONTEXT, "get", "secret,configmap", "-A", "-o",
                        "json"], check=False)
    if rc != 0:
        raise Fail(redact(f"cluster scan failed: {err.strip()[:300]}"))
    hits = []
    for item in json.loads(out).get("items", []):
        meta = item.get("metadata", {})
        ns, name = meta.get("namespace", ""), meta.get("name", "")
        kind = item.get("kind", "").lower()
        if kind == "secret":
            values = {k: base64.b64decode(v).decode("utf-8", "replace")
                      for k, v in (item.get("data") or {}).items()}
        else:
            values = {k: str(v) for k, v in (item.get("data") or {}).items()}
            for k, v in (item.get("binaryData") or {}).items():
                values[k] = base64.b64decode(v).decode("utf-8", "replace")
        for field, value in values.items():
            for label, needle in wanted:
                if needle in value:
                    hits.append({"kind": kind, "namespace": ns, "name": name,
                                 "field": field, "which": label})
                    break
    return hits


def describe_hits(hits: list[dict]) -> str:
    return ", ".join(f"{h['kind']} {h['namespace']}/{h['name']} field {h['field']} ({h['which']})"
                     for h in hits)


# ---------------------------------------------------------------- Scaleway IAM

def scw_request(method: str, path: str, token: str, body: dict | None = None):
    url = SCW_API + path
    data = None
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Auth-Token"] = token
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.getcode()
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:
            raw = ""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Fail(redact(f"Scaleway API {method} {path} unreachable: {exc}"))
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except ValueError:
        parsed = {}
    return status, parsed, redact(raw[:400])


def scw_error(parsed, raw: str) -> str:
    if isinstance(parsed, dict):
        parts = [str(parsed.get(k)) for k in ("type", "message") if parsed.get(k)]
        if parts:
            return redact(": ".join(parts))[:300]
    return redact(raw)[:300]


def scaleway_key(token: str, access_key: str):
    return scw_request("GET", f"/iam/v1alpha1/api-keys/{access_key}", token)


def probe_scaleway_key(fields: dict) -> dict:
    """Read-only Scaleway key metadata using the current vault credential."""
    ak, sk = fields.get("API_ACCESS_KEY_ID"), fields.get("API_SECRET_KEY")
    info: dict = {"status": None, "note": ""}
    if not ak or not sk:
        info["note"] = "vault entry lacks API_ACCESS_KEY_ID or API_SECRET_KEY"
        return info
    try:
        status, body, raw = scaleway_key(sk, ak)
    except Fail as exc:
        info["note"] = redact(str(exc))
        return info
    info["status"] = status
    if status == 200:
        app_id = body.get("application_id") or ""
        user_id = body.get("user_id") or ""
        info.update({
            "present": True,
            "bearer_type": "application" if app_id else ("user" if user_id else "unknown"),
            "bearer_id": mask(app_id or user_id),
            "description": body.get("description") or "",
            "created_at": body.get("created_at") or "",
            "expires_at": body.get("expires_at") or "",
            "deletable": body.get("deletable"),
            "managed": body.get("managed"),
            "default_project_id": body.get("default_project_id") or "",
        })
    elif status == 403:
        info.update({"present": None, "note": "key authenticated, IAM key read denied (TEM-only policy)"})
    elif status == 401:
        info.update({"present": False, "note": "Scaleway rejected the credential (401)"})
    elif status == 404:
        info.update({"present": False, "note": "API key not found (404)"})
    else:
        info.update({"present": None, "note": f"unexpected status {status}: {scw_error(body, raw)}"})
    return info


def print_manual_create_steps(bearer: dict | None = None) -> None:
    print("MANUAL: create the new Scaleway API key in the console:")
    print("  1. Open https://console.scaleway.com/iam/api-keys (Organization > IAM > API keys).")
    if bearer and bearer.get("id"):
        print(f"  2. Create an API key for the same {bearer['kind']} as the current key "
              f"({bearer['kind']} {mask(bearer['id'])}) whose policy grants TEM "
              "(TransactionalEmailEmailSmtpCreate for the SMTP relay, "
              "TransactionalEmailEmailApiCreate for the REST API).")
    else:
        print("  2. Create an API key for the same user/application as the current key, whose "
              "policy grants TEM (TransactionalEmailEmailSmtpCreate for the SMTP relay).")
    print("  3. Copy the secret key shown once; it cannot be read back later.")
    print("Stage it without putting the secret in argv (either --prompt, or a 0600 file):")
    print("  scripts/tem-rotate.py issue --access-key <NEW_ACCESS_KEY_ID> --prompt --apply")


def print_manual_delete_steps(access_key: str, description: str | None = None) -> None:
    print("MANUAL: delete the old Scaleway API key in the console:")
    print("  1. Open https://console.scaleway.com/iam/api-keys (Organization > IAM > API keys).")
    extra = f" (description: {description})" if description else ""
    print(f"  2. Delete the API key with access key {mask(access_key)}{extra}.")
    print("  3. Re-run: scripts/tem-rotate.py retire --apply --pocket-id-updated")


# ---------------------------------------------------------------- SMTP probe

def smtp_session(username: str, password: str, send_mail: bool, from_addr: str, to_addr: str):
    """Authenticate against TEM over STARTTLS and optionally send one message.

    Returns (status, detail) where status is 'ok', 'auth' (AUTH rejected, e.g. 535) or
    'error' (connection/TLS/other SMTP failure). Detail is always redacted."""
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Date"] = formatdate()
    msg["Subject"] = f"Scaleway TEM credential check {now_iso()}"
    msg.set_content("Sunspot/argo TEM credential rotation test message. No action is needed.")
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
            smtp.ehlo()
            if not smtp.has_extn("starttls"):
                return "error", "server did not advertise STARTTLS"
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
            smtp.login(username, password)
            if not send_mail:
                return "ok", "AUTH accepted"
            refused = smtp.send_message(msg)
            if refused:
                return "error", redact(f"recipients refused: {refused}")[:200]
            return "ok", f"message accepted for delivery ({from_addr} -> {to_addr})"
    except smtplib.SMTPAuthenticationError as exc:
        err = exc.smtp_error
        err = err.decode("utf-8", "replace") if isinstance(err, (bytes, bytearray)) else str(err)
        return "auth", redact(f"{exc.smtp_code} {err}")[:200]
    except smtplib.SMTPException as exc:
        return "error", redact(f"{type(exc).__name__}: {exc}")[:200]
    except (OSError, ssl.SSLError) as exc:
        return "error", redact(f"connection error: {exc}")[:200]


# ---------------------------------------------------------------- consumers

def expected_pairs(entry: dict, fields: dict) -> dict:
    """The rendered Secret keys a consumer reads and what the given credential makes them."""
    kind = entry["kind"]
    if kind == "tem-smtp":
        return {"TEM_USERNAME": fields.get("TEM_USERNAME"),
                "API_SECRET_KEY": fields.get("API_SECRET_KEY")}
    if kind == "postfix-sasl":
        return {"postfix_sasl_passwd":
                f"[{SMTP_HOST}]:{SMTP_PORT} {fields.get('TEM_USERNAME', '')}:{fields.get('API_SECRET_KEY', '')}"}
    if kind == "ava-smtp":
        return {"SMTP_USERNAME": fields.get("TEM_USERNAME"),
                "SMTP_PASSWORD": fields.get("API_SECRET_KEY")}
    raise Fail(f"unknown consumer kind {kind}")


def previous_fields(fields: dict, prev: dict) -> dict:
    out = dict(fields)
    out["TEM_USERNAME"] = prev.get("username") or fields.get("TEM_USERNAME")
    out["API_SECRET_KEY"] = prev.get("secret_key")
    out["API_ACCESS_KEY_ID"] = prev.get("access_key")
    return out


def matches(secret: dict, expected: dict) -> bool:
    return bool(expected) and all(v is not None and secret.get(k) == v
                                  for k, v in expected.items())


def check_consumers(fields: dict, prev: dict | None = None) -> list[dict]:
    """Compare every ExternalSecret target Secret with the given credential.

    Returns statuses: ok, previous, problem, absent (optional entries not deployed)."""
    results = []
    prev_f = previous_fields(fields, prev) if prev else None
    for entry in EXTERNALS:
        res = {"namespace": entry["namespace"], "externalsecret": entry["es"],
               "secret": entry["secret"], "optional": bool(entry.get("optional"))}
        es_state, _obj = es_status(entry["namespace"], entry["es"])
        if es_state == "missing":
            res.update(status="absent" if entry.get("optional") else "problem",
                       note="ExternalSecret not found (namespace not deployed)"
                       if entry.get("optional") else "ExternalSecret not found")
            results.append(res)
            continue
        secret = secret_keys(entry["namespace"], entry["secret"])
        if not secret:
            res.update(status="problem", note=f"Secret {entry['secret']} missing or unreadable")
            results.append(res)
            continue
        expected = expected_pairs(entry, fields)
        if matches(secret, expected):
            status, note = "ok", "carries the current credential"
        elif prev_f and matches(secret, expected_pairs(entry, prev_f)):
            status, note = "previous", "still holds the previous credential"
        else:
            status, note = "problem", "holds neither the current nor the previous credential"
        if es_state != "ready":
            note += "; ExternalSecret not Ready"
            if status == "ok":
                status = "problem"
        res.update(status=status, note=note)
        results.append(res)
    return results


def secrets_not_current(entries, target: dict) -> list[str]:
    stale = []
    for entry in entries:
        secret = secret_keys(entry["namespace"], entry["secret"])
        expected = expected_pairs(entry, target)
        if secret and matches(secret, expected):
            continue
        stale.append(f"{entry['namespace']}/{entry['secret']}")
    return stale


def previous_needles(prev: dict | None) -> list[tuple[str, str]]:
    if not prev:
        return []
    return [("previous-secret", prev.get("secret_key", "")),
            ("previous-access-key", prev.get("access_key", ""))]


def current_needles(fields: dict) -> list[tuple[str, str]]:
    return [("current-secret", fields.get("API_SECRET_KEY", "")),
            ("current-access-key", fields.get("API_ACCESS_KEY_ID", ""))]


def missing_fields(fields: dict) -> list[str]:
    return [k for k in FIELDS if not fields.get(k)]


# ---------------------------------------------------------------- audit

def cmd_audit(args) -> int:
    require_token()
    fields = load_credential()
    state = load_state()
    prev = state.get("previous")
    meta = kv_metadata()
    probe = probe_scaleway_key(fields)
    results = check_consumers(fields, prev)
    needles = current_needles(fields) + previous_needles(prev)
    try:
        hits = scan_cluster(needles)
    except Fail as exc:
        hits = []
        scan_note = str(exc)
    else:
        scan_note = ""
    last = read_last_verify()

    problems = []
    missing = missing_fields(fields)
    if missing:
        problems.append("vault entry is missing fields: " + ", ".join(missing))
    if probe.get("status") in (401, 404) or probe.get("status") is None:
        problems.append(f"Scaleway key check: {probe.get('note') or probe.get('status')}")
    for res in results:
        if res["status"] == "problem":
            problems.append(f"{res['namespace']}/{res['externalsecret']}: {res['note']}")

    report = {
        "openbao": {
            "mount": BAO_MOUNT, "key": SECRET_KEY, **meta,
            "fields_present": [k for k in FIELDS if fields.get(k)],
            "fields_missing": missing,
            "TEM_SMTP_SERVER": fields.get("TEM_SMTP_SERVER", ""),
            "TEM_USERNAME": mask(fields.get("TEM_USERNAME", "")),
            "API_ACCESS_KEY_ID": mask(fields.get("API_ACCESS_KEY_ID", "")),
        },
        "scaleway": probe,
        "rotation": {
            "pending": ({"access_key": mask(state["pending"].get("access_key", "")),
                         "created_at": state["pending"].get("created_at", ""),
                         "source": state["pending"].get("source", "")}
                        if state.get("pending") else None),
            "previous": ({"access_key": mask(prev.get("access_key", "")),
                          "username": mask(prev.get("username", "")),
                          "rotated_at": state.get("rotated_at", "")}
                         if prev else None),
        },
        "consumers": results,
        "cluster_hits": hits,
        "cluster_scan_note": scan_note,
        "last_verify": last,
        "problems": [redact(p) for p in problems],
    }

    if args.json:
        print(json.dumps(report, indent=2))
        return 1 if problems else 0

    print(f"credential: {BAO_MOUNT}/data/{SECRET_KEY}   version {meta.get('current_version', '?')}"
          f"   updated {meta.get('updated_time', '?')}")
    print(f"  fields: {', '.join(report['openbao']['fields_present']) or '(none)'}"
          + (f"   MISSING: {', '.join(missing)}" if missing else ""))
    print(f"  TEM_SMTP_SERVER: {fields.get('TEM_SMTP_SERVER', '(missing)')}")
    print(f"  TEM_USERNAME: {mask(fields.get('TEM_USERNAME', ''))}   (Project ID, the SMTP username)")
    print(f"  API_ACCESS_KEY_ID: {mask(fields.get('API_ACCESS_KEY_ID', ''))}")
    if probe.get("status") == 200:
        print(f"scaleway: key {mask(fields.get('API_ACCESS_KEY_ID', ''))} exists - "
              f"bearer {probe.get('bearer_type')} {probe.get('bearer_id')}"
              f"   description: {probe.get('description') or '(none)'}")
        print(f"          created {probe.get('created_at') or '?'}"
              f"   expires {probe.get('expires_at') or 'never'}"
              f"   deletable {probe.get('deletable')}   managed {probe.get('managed')}")
    else:
        print(f"scaleway: {probe.get('note') or 'unchecked'}"
              + (f" (status {probe.get('status')})" if probe.get("status") else ""))
    print(f"rotation: pending "
          + (f"{mask(state['pending'].get('access_key', ''))} ({state['pending'].get('source', '')}, "
             f"{state['pending'].get('created_at', '')})" if state.get("pending") else "none")
          + "   previous awaiting retirement: "
          + (mask(prev.get("access_key", "")) if prev else "none"))
    print("consumers:")
    for res in results:
        print(f"  {res['status']:8} {res['namespace']}/{res['externalsecret']} -> "
              f"{res['secret']}: {res['note']}")
    if hits:
        print("cluster holders (scan by value):")
        for hit in hits:
            print(f"  {hit['kind']} {hit['namespace']}/{hit['name']} field {hit['field']}"
                  f" matches {hit['which']}")
    else:
        print("cluster holders (scan by value): none found"
              + (f"   (scan failed: {scan_note})" if scan_note else ""))
    if last:
        print(f"verification: {'ok' if last.get('ok') else 'FAIL'} at {last.get('at', '?')}"
              + (f" - {len(last.get('problems', []))} problem(s)" if last.get("problems") else ""))
    else:
        print("verification: never run")
    for problem in problems:
        print(f"! {problem}")
    return 1 if problems else 0


# ---------------------------------------------------------------- issue

def cmd_issue(args) -> int:
    require_token()
    fields = load_credential()
    state = load_state()

    if args.discard_pending:
        if not state.get("pending"):
            print("no staged credential to discard")
            return 0
        state["pending"] = None
        if state.get("previous") or state.get("last_retired"):
            save_state(state)
        elif os.path.exists(STATE_FILE):
            _scrub(STATE_FILE)
        print(f"discarded the staged credential in {STATE_FILE}")
        return 0

    if state.get("pending"):
        raise Fail(f"a credential is already staged in {STATE_FILE}; run propagate --apply first"
                   " or discard it with `issue --discard-pending`")
    if state.get("previous"):
        raise Fail(f"the previous credential {mask(state['previous'].get('access_key', ''))} is "
                   "still awaiting retirement; finish with retire --apply before a new rotation")

    supplied = bool(args.access_key or args.secret_key_file or args.prompt)
    new_username = (args.username or "").strip() or None
    if new_username and new_username == fields.get("TEM_USERNAME"):
        new_username = None
    description = (args.description or "").strip() or \
        f"tem-smtp rotation {datetime.now(timezone.utc).date().isoformat()}"

    if supplied:
        access_key = (args.access_key or "").strip()
        if not access_key and args.prompt:
            access_key = input("New Scaleway access key id: ").strip()
        if not access_key:
            raise Fail("--access-key is required with --prompt or --secret-key-file")
        if args.secret_key_file:
            try:
                st = os.stat(args.secret_key_file)
            except OSError as exc:
                raise Fail(f"cannot read secret key file {args.secret_key_file}: {exc.strerror}")
            if st.st_mode & 0o077:
                print(f"note: {args.secret_key_file} is readable by group/others; chmod 600 it")
            try:
                with open(args.secret_key_file, encoding="utf-8") as handle:
                    secret_key = handle.read().strip()
            except OSError as exc:
                raise Fail(f"cannot read secret key file {args.secret_key_file}: {exc.strerror}")
        elif args.prompt:
            secret_key = getpass.getpass("New Scaleway secret key (not echoed): ").strip()
        else:
            raise Fail("supply --secret-key-file FILE or --prompt to pass the secret")
        if not secret_key:
            raise Fail("the supplied secret key is empty")
        _SECRETS.append(access_key)
        _SECRETS.append(secret_key)
        print(f"supplied credential: access key {mask(access_key)}"
              + (f", TEM_USERNAME {mask(new_username)}" if new_username else ""))
        if not args.apply:
            print("DRY RUN: would stage it in " + STATE_FILE + ". Re-run with --apply.")
            return 0
        pending = {"access_key": access_key, "secret_key": secret_key,
                   "created_at": now_iso(), "source": "supplied", "description": description}
        if new_username:
            pending["username"] = new_username
        state["pending"] = pending
        save_state(state)
        print(f"staged credential {mask(access_key)} in {STATE_FILE} (0600); "
              "OpenBao is unchanged. Run propagate --apply next.")
        return 0

    # Automated path: create a new API key for the same IAM principal that bears the current
    # key. The new key inherits the bearer's policies (so TEM sending keeps working), and both
    # keys authenticate until the old one is retired.
    if not fields.get("API_ACCESS_KEY_ID") or not fields.get("API_SECRET_KEY"):
        raise Fail("OpenBao entry lacks API_ACCESS_KEY_ID/API_SECRET_KEY; create the key in the "
                   "console and use --access-key ... --prompt")
    try:
        status, info, raw = scaleway_key(fields["API_SECRET_KEY"], fields["API_ACCESS_KEY_ID"])
    except Fail as exc:
        raise Fail(str(exc))
    if status != 200:
        print(f"Scaleway IAM read of the current key returned {status}: {scw_error(info, raw)}")
        print_manual_create_steps(None)
        return 1
    if info.get("application_id"):
        bearer = {"kind": "application", "id": info["application_id"], "field": "application_id"}
    elif info.get("user_id"):
        bearer = {"kind": "user", "id": info["user_id"], "field": "user_id"}
    else:
        raise Fail("Scaleway key metadata has neither application_id nor user_id")
    print(f"current key {mask(fields['API_ACCESS_KEY_ID'])} belongs to {bearer['kind']} "
          f"{mask(bearer['id'])}")
    if not args.apply:
        print(f"would POST https://api.scaleway.com/iam/v1alpha1/api-keys with "
              f"{bearer['field']}={mask(bearer['id'])} and description: {description}")
        print("DRY RUN: nothing created or staged. Re-run with --apply.")
        return 0
    payload = {bearer["field"]: bearer["id"], "description": description[:200]}
    status, created, raw = scw_request("POST", "/iam/v1alpha1/api-keys", fields["API_SECRET_KEY"],
                                       payload)
    if status in (401, 403):
        print(f"Scaleway refused API key creation ({status}: {scw_error(created, raw)}). "
              "The current key lacks IAMAPIKeyCreate on this bearer.")
        print_manual_create_steps(bearer)
        return 1
    if status != 200:
        raise Fail(f"Scaleway API key creation failed ({status}: {scw_error(created, raw)})")
    access_key = created.get("access_key")
    secret_key = created.get("secret_key")
    if not access_key or not secret_key:
        raise Fail("Scaleway API key creation returned no access_key/secret_key")
    _SECRETS.append(access_key)
    _SECRETS.append(secret_key)
    pending = {"access_key": access_key, "secret_key": secret_key,
               "created_at": now_iso(), "source": "scaleway-api", "description": description}
    if new_username:
        pending["username"] = new_username
    state["pending"] = pending
    save_state(state)
    print(f"created Scaleway API key {mask(access_key)} for {bearer['kind']} "
          f"{mask(bearer['id'])} and staged it in {STATE_FILE} (0600).")
    print("OpenBao is unchanged; run propagate --apply next.")
    return 0


# ---------------------------------------------------------------- propagate

def cmd_propagate(args) -> int:
    require_token()
    fields = load_credential()
    state = load_state()
    pending = state.get("pending")

    target = dict(fields)
    if pending:
        target["API_ACCESS_KEY_ID"] = pending["access_key"]
        target["API_SECRET_KEY"] = pending["secret_key"]
        if pending.get("username"):
            target["TEM_USERNAME"] = pending["username"]
        _SECRETS.append(pending["access_key"])
        _SECRETS.append(pending["secret_key"])
    else:
        print("no staged credential; using the current OpenBao entry as the target (idempotent)")
    missing = missing_fields(target)
    if missing:
        raise Fail("target credential is missing fields: " + ", ".join(missing))
    username_changed = target.get("TEM_USERNAME") != fields.get("TEM_USERNAME")

    es_present, skipped, missing_required = [], [], []
    for entry in EXTERNALS:
        st, _obj = es_status(entry["namespace"], entry["es"])
        label = f"{entry['namespace']}/{entry['es']}"
        if st == "missing":
            if entry.get("optional"):
                skipped.append(label)
            else:
                missing_required.append(label)
        else:
            es_present.append(entry)
    if missing_required:
        raise Fail("expected ExternalSecret(s) missing: " + ", ".join(missing_required))

    work_present, missing_work = [], []
    for consumer in CONSUMERS:
        label = f"{consumer['namespace']}/{consumer['workload']}"
        if workload_exists(consumer["namespace"], consumer["workload"]):
            work_present.append(consumer)
        elif consumer.get("optional"):
            skipped.append(label)
        else:
            missing_work.append(label)
    if missing_work:
        raise Fail("expected workload(s) missing: " + ", ".join(missing_work))

    writes_vault = bool(pending) and any(
        target.get(k) != fields.get(k)
        for k in ("TEM_USERNAME", "API_ACCESS_KEY_ID", "API_SECRET_KEY"))
    write_verb = "would write" if not args.apply else "writing"
    print(f"OpenBao {BAO_MOUNT}/data/{SECRET_KEY}: "
          + (f"{write_verb} TEM_USERNAME, API_ACCESS_KEY_ID, API_SECRET_KEY through a 0600 temp file"
             if writes_vault else "already holds the target credential (no write needed)")
          + (" [dry run]" if not args.apply else ""))
    print(f"force-sync ExternalSecrets ({len(es_present)}): "
          + ", ".join(f"{e['namespace']}/{e['es']}" for e in es_present))
    if skipped:
        print("skipping (not deployed): " + ", ".join(skipped))
    print(f"restart consumers ({len(work_present)}):")
    for consumer in work_present:
        print(f"  {consumer['namespace']}/{consumer['workload']}  - {consumer['note']}")
    if username_changed:
        print("WARNING: TEM_USERNAME changes. Stalwart's `tem` MtaRoute stores the literal "
              "Project ID in authUsername and must be updated via JMAP; Pocket ID's SMTP User "
              "must change too.")
    print(f"MANUAL after propagate, before retire: {POCKET_ID_NOTE}.")

    if not args.apply:
        print("\nDRY RUN. Re-run with --apply.")
        return 0

    # Save the credential being replaced so retire can delete it and check its rejection.
    previous_record = None
    if pending:
        if (target.get("API_ACCESS_KEY_ID") != fields.get("API_ACCESS_KEY_ID")
                or target.get("API_SECRET_KEY") != fields.get("API_SECRET_KEY")):
            previous_record = {"access_key": fields.get("API_ACCESS_KEY_ID"),
                               "secret_key": fields.get("API_SECRET_KEY"),
                               "username": fields.get("TEM_USERNAME")}
            for value in previous_record.values():
                if value:
                    _SECRETS.append(str(value))
        prior_state = json.loads(json.dumps(state))
        next_state = dict(state)
        next_state["pending"] = None
        if previous_record:
            next_state["previous"] = previous_record
            next_state["rotated_at"] = now_iso()
        if prior_state != next_state:
            save_state(next_state)
        if writes_vault:
            try:
                bao_kv_put(SECRET_KEY, target)
            except Fail:
                save_state(prior_state)
                raise
            print(f"wrote {BAO_MOUNT}/data/{SECRET_KEY} version "
                  f"{kv_metadata().get('current_version', '?')}")

    for entry in es_present:
        force_sync(entry["namespace"], entry["es"])
    print(f"annotated {len(es_present)} ExternalSecret(s) for immediate sync")

    deadline = time.time() + 60
    stale = secrets_not_current(es_present, target)
    while stale and time.time() < deadline:
        time.sleep(2)
        stale = secrets_not_current(es_present, target)
    if stale:
        raise Fail("Secret(s) did not pick up the new credential within 60s: " + ", ".join(stale)
                   + ". Check ESO, then re-run propagate --apply.")
    print("all rendered Secrets carry the target credential")

    failures = []
    for consumer in work_present:
        ok, err = restart_workload(consumer["namespace"], consumer["workload"])
        if ok:
            print(f"restarted {consumer['namespace']}/{consumer['workload']}")
        else:
            print(f"restart of {consumer['namespace']}/{consumer['workload']} did not finish: {err}")
            failures.append(f"{consumer['namespace']}/{consumer['workload']}")
    print(f"MANUAL: {POCKET_ID_NOTE}; do it now, then run verify and retire.")
    if failures:
        raise Fail("rollout status failed for: " + ", ".join(failures))
    return 0


# ---------------------------------------------------------------- verify

def cmd_verify(args) -> int:
    require_token()
    fields = load_credential()
    state = load_state()
    prev = state.get("previous")

    problems, notes = [], []
    missing = missing_fields(fields)
    if missing:
        problems.append("vault entry is missing fields: " + ", ".join(missing))

    results = check_consumers(fields, prev)
    for res in results:
        label = f"{res['namespace']}/{res['externalsecret']} -> {res['secret']}"
        if res["status"] == "problem":
            problems.append(f"{label}: {res['note']}")
        elif res["status"] == "previous":
            notes.append(f"{label}: {res['note']}")
        elif res["status"] == "absent":
            notes.append(f"{label}: skipped ({res['note']})")

    probe = probe_scaleway_key(fields)
    if probe.get("status") == 200:
        notes.append(f"Scaleway key {mask(fields.get('API_ACCESS_KEY_ID', ''))} exists"
                     f" (bearer {probe.get('bearer_type')} {probe.get('bearer_id')}, "
                     f"deletable {probe.get('deletable')})")
    elif probe.get("status") == 403:
        notes.append("Scaleway IAM key read denied (TEM-only policy); SMTP probe is authoritative")
    else:
        problems.append(f"Scaleway key check: {probe.get('note') or probe.get('status')}")

    smtp_result = None
    if args.skip_mail:
        notes.append("SMTP test message skipped (--skip-mail)")
    elif fields.get("TEM_USERNAME") and fields.get("API_SECRET_KEY"):
        smtp_status, detail = smtp_session(fields["TEM_USERNAME"], fields["API_SECRET_KEY"], True,
                                           args.mail_from, args.mail_to)
        smtp_result = {"status": smtp_status, "detail": detail}
        if smtp_status == "ok":
            notes.append(f"SMTP test accepted: {detail}")
        elif smtp_status == "auth":
            problems.append(f"SMTP AUTH with the current credential failed: {detail}. "
                            "A 535 means the key lacks TransactionalEmailEmailSmtpCreate or is revoked.")
        else:
            problems.append(f"SMTP probe failed: {detail}")
    else:
        notes.append("SMTP probe skipped: vault entry lacks credentials")

    if prev:
        try:
            st, _body, _raw = scaleway_key(fields.get("API_SECRET_KEY", ""),
                                           prev.get("access_key", ""))
            if st == 200:
                notes.append(f"previous key {mask(prev.get('access_key', ''))} still exists at "
                             "Scaleway (expected until retire)")
            elif st == 404:
                notes.append("previous key is already gone from Scaleway")
            elif st == 403:
                notes.append("previous key status not readable (IAM read denied)")
        except Fail as exc:
            notes.append(f"previous key check skipped: {exc}")
        try:
            hits = scan_cluster(previous_needles(prev))
        except Fail as exc:
            notes.append(f"previous credential cluster scan failed: {exc}")
        else:
            if hits:
                notes.append("previous credential still present in " + describe_hits(hits))

    report = {
        "at": now_iso(),
        "ok": not problems,
        "problems": [redact(p) for p in problems],
        "notes": [redact(n) for n in notes],
        "consumers": results,
        "smtp": smtp_result,
        "scaleway": probe,
    }
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".verify-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(report, handle, indent=2)
        os.replace(tmp, LAST_VERIFY)
        os.chmod(LAST_VERIFY, 0o600)
    except BaseException:
        _scrub(tmp)
        raise

    counts = {}
    for res in results:
        counts[res["status"]] = counts.get(res["status"], 0) + 1
    summary = " ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    print(f"tem-smtp: {'ok' if not problems else 'FAIL'}  (consumers: {summary})")
    for note in notes:
        print(f"  - {note}")
    for problem in problems:
        print(f"  ! {problem}")
    if args.json:
        print(json.dumps(report, indent=2))
    return 0 if not problems else 1


# ---------------------------------------------------------------- retire

def cmd_retire(args) -> int:
    require_token()
    fields = load_credential()
    state = load_state()
    prev = state.get("previous")
    if not prev or not prev.get("access_key") or not prev.get("secret_key"):
        raise Fail("no previous credential recorded in " + STATE_FILE
                   + "; run issue --apply then propagate --apply first")
    if (prev.get("access_key") == fields.get("API_ACCESS_KEY_ID")
            and prev.get("secret_key") == fields.get("API_SECRET_KEY")):
        raise Fail("the recorded previous credential equals the current one; nothing to retire "
                   f"(delete {STATE_FILE} if it is stale)")
    prev_f = previous_fields(fields, prev)
    prev_username = prev_f.get("TEM_USERNAME", "")

    results = check_consumers(fields, prev)
    blocking = [f"{r['namespace']}/{r['externalsecret']}: {r['note']}"
                for r in results if r["status"] not in ("ok", "absent")]
    if blocking:
        raise Fail("refusing to retire: consumers not on the current credential: "
                   + "; ".join(blocking))

    smtp_status, smtp_detail = smtp_session(fields.get("TEM_USERNAME", ""),
                                            fields.get("API_SECRET_KEY", ""), False,
                                            MAIL_FROM, MAIL_TO)
    if smtp_status != "ok":
        raise Fail("refusing to retire: the current credential does not authenticate over SMTP "
                   f"({smtp_detail})")

    hits = scan_cluster(previous_needles(prev))
    if hits:
        raise Fail("refusing to retire: cluster values still carry the previous credential in "
                   + describe_hits(hits))

    print(f"old key: {mask(prev['access_key'])}   current key: {mask(fields.get('API_ACCESS_KEY_ID', ''))}")
    print(f"MANUAL reminder: {POCKET_ID_NOTE}. retire --apply needs --pocket-id-updated.")

    desc = None
    try:
        st, body, raw = scaleway_key(fields.get("API_SECRET_KEY", ""), prev["access_key"])
    except Fail as exc:
        st, body, raw = None, {}, str(exc)
    pre_st = st
    if st == 200:
        desc = body.get("description") or None
        app_id = body.get("application_id") or body.get("user_id") or ""
        print(f"Scaleway: old key still exists (bearer {mask(app_id)}, description: {desc or '(none)'},"
              f" deletable {body.get('deletable')}, managed {body.get('managed')})")
    elif st == 404:
        print("Scaleway: old key is already absent")
    elif st in (401, 403):
        print(f"Scaleway: old key metadata unreadable (status {st}); console deletion may be needed")
    elif st is None:
        print(f"Scaleway: old key metadata check failed: {redact(raw)[:160]}")

    if not args.apply:
        print("DRY RUN: would DELETE https://api.scaleway.com/iam/v1alpha1/api-keys/<old key>, "
              "verify it no longer authenticates, and clear the rotation state. "
              "Re-run with --apply --pocket-id-updated.")
        return 0
    if not args.pocket_id_updated:
        raise Fail("pass --pocket-id-updated after changing the SMTP Password in Pocket ID "
                   "(https://au.2143.me/settings/admin/application-configuration); its old copy "
                   "would otherwise stop sending when the old key is deleted")

    delete_refused = False
    if pre_st == 404:
        print(f"old Scaleway API key {mask(prev['access_key'])} already absent")
    else:
        st, body, raw = scw_request("DELETE", f"/iam/v1alpha1/api-keys/{prev['access_key']}",
                                    fields.get("API_SECRET_KEY", ""))
        if st in (200, 204):
            print(f"deleted old Scaleway API key {mask(prev['access_key'])}")
        elif st == 404:
            print(f"old Scaleway API key {mask(prev['access_key'])} already absent")
        elif st in (401, 403):
            print(f"Scaleway refused API key deletion ({st}: {scw_error(body, raw)}).")
            print_manual_delete_steps(prev["access_key"], desc)
            delete_refused = True
        else:
            raise Fail(f"Scaleway API key deletion failed ({st}: {scw_error(body, raw)})")

    if delete_refused:
        gone = "Scaleway IAM refused deletion (console step printed); relying on SMTP AUTH"
    else:
        gone = None
        for attempt in range(3):
            gst, gbody, graw = scaleway_key(fields.get("API_SECRET_KEY", ""), prev["access_key"])
            if gst == 404:
                gone = "IAM GET now returns 404"
                break
            if gst == 200:
                if attempt < 2:
                    time.sleep(2)
                    continue
                raise Fail("old API key still exists at Scaleway after DELETE (GET returned 200)")
            if gst in (401, 403):
                gone = f"IAM GET is not readable (status {gst}); relying on SMTP AUTH"
                break
            raise Fail(f"unexpected Scaleway status {gst}: {scw_error(gbody, graw)}")

    old_status, old_detail = smtp_session(prev_username, prev["secret_key"], False,
                                          MAIL_FROM, MAIL_TO)
    if old_status == "ok":
        raise Fail("old credential still authenticates to Scaleway TEM; it is not retired"
                   + (" - delete the key in the console and re-run" if delete_refused else ""))
    if old_status == "error":
        raise Fail("could not verify the old credential is rejected over SMTP: " + old_detail)

    save_state({"pending": None, "previous": None,
                "last_retired": {"at": now_iso(), "access_key": mask(prev["access_key"]),
                                 "confirmed": gone, "smtp": f"rejected ({old_detail})"}})
    print(f"old credential rejected: {gone}; SMTP AUTH rejected ({old_detail})")
    if delete_refused:
        print("note: Scaleway IAM refused the DELETE; delete the old key record in the console "
              "if it still exists - the credential itself no longer authenticates.")
    print(f"retirement complete; rotation state cleared in {STATE_FILE}")
    return 0


# ---------------------------------------------------------------- status

def cmd_status(args) -> int:
    require_token()
    fields = load_credential()
    state = load_state()
    meta = kv_metadata()
    prev = state.get("previous")
    results = check_consumers(fields, prev)
    counts = {}
    for res in results:
        counts[res["status"]] = counts.get(res["status"], 0) + 1
    last = read_last_verify()

    print(f"vault: {BAO_MOUNT}/data/{SECRET_KEY} version {meta.get('current_version', '?')}"
          f" (updated {meta.get('updated_time', '?')})")
    print(f"TEM_SMTP_SERVER: {fields.get('TEM_SMTP_SERVER', '(missing)')}   "
          f"TEM_USERNAME: {mask(fields.get('TEM_USERNAME', ''))}   "
          f"API_ACCESS_KEY_ID: {mask(fields.get('API_ACCESS_KEY_ID', ''))}")
    pending = state.get("pending")
    print("pending staged: "
          + (f"yes ({mask(pending.get('access_key', ''))}, {pending.get('source', '')})" if pending else "no")
          + "   previous awaiting retirement: "
          + (f"yes ({mask(prev.get('access_key', ''))})" if prev else "no"))
    print("consumers: " + (" ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "(none)"))
    print(f"last verify: {'ok' if last.get('ok') else 'FAIL'} {last.get('at', '')}"
          if last else "last verify: never")
    return 0


# ---------------------------------------------------------------- main

def main(argv=None) -> int:
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("audit", help="report credential metadata, Scaleway key, holders, verification")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("issue", help="create or accept the new Scaleway key and stage it")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--access-key", dest="access_key", default=None)
    p.add_argument("--secret-key-file", dest="secret_key_file", default=None)
    p.add_argument("--prompt", action="store_true")
    p.add_argument("--username", default=None, help="new Project ID (TEM_USERNAME), if it changes")
    p.add_argument("--description", default=None)
    p.add_argument("--discard-pending", dest="discard_pending", action="store_true")
    p.set_defaults(func=cmd_issue)

    p = sub.add_parser("propagate", help="write OpenBao, force-sync ExternalSecrets, restart consumers")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_propagate)

    p = sub.add_parser("verify", help="SMTP test message and per-namespace Secret checks")
    p.add_argument("--json", action="store_true")
    p.add_argument("--skip-mail", dest="skip_mail", action="store_true")
    p.add_argument("--from", dest="mail_from", default=MAIL_FROM)
    p.add_argument("--to", dest="mail_to", default=MAIL_TO)
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("retire", help="delete the old Scaleway key and verify it is rejected")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--pocket-id-updated", dest="pocket_id_updated", action="store_true")
    p.set_defaults(func=cmd_retire)

    p = sub.add_parser("status", help="one summary of the credential and rotation state")
    p.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Fail as exc:
        print(f"error: {redact(str(exc))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
