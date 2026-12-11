"""Converge the home-side pieces of every cloud tenant.

The tenant list is tenants/*.yaml on 2143-Labs/cloud-argo main. For each
tenant this ensures, and never deletes:

  * Pocket ID: the tenant's group (tenant-<t>-admin unless oidcGroup says
    otherwise), the shared group tenant-members (the union of every tenant
    group's members), and tenant-members on the cloud OIDC clients that are
    group-restricted;
  * deSEC: a TXT policy for _acme-challenge.<t>.cloud on every token named
    cloud-cert-manager, and the wildcard A record *.<t>.cloud (wildcardTLS);
  * GitHub: 2143-Labs/tenant-<t> from the template repository, its README
    filled in, and the tenant's `github:` user invited with push (only when
    the tenant file does not list its own repos).

Sections are independent: an error in one is recorded and the next still runs.
DRY_RUN=1 prints every write instead of sending it. Secrets come from /secret
and are never printed.

`python3 reconcile.py --selftest` runs the offline checks.
"""

import base64
import datetime
import io
import json
import os
import random
import re
import socket
import struct
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request

DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
TIMEOUT = 20
# The zone's authoritative server. A later delegation of cloud.<domain> to our
# own servers changes this value, not the code.
AUTH_NS = os.environ.get("DESEC_AUTH_NS", "ns1.desec.io")
DNS_TIMEOUT = 3

changes = 0
errors = []
notices = []


def log(msg):
    print(msg, flush=True)


def error(msg):
    errors.append(msg)
    log(f"ERROR: {msg}")


def secret(name):
    with open(f"/secret/{name}", encoding="utf-8") as f:
        return f.read().strip()


def http(method, url, headers=None, body=None):
    """Return (status, parsed JSON or text). Status 0 means no HTTP response."""
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        return 0, str(e)
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text) if text else None
    except ValueError:
        return status, text


def write(method, url, headers, body, summary):
    """Every change goes through here. In dry run it only prints."""
    global changes
    changes += 1
    if DRY_RUN:
        log(f"DRY-RUN would {method} {url} {summary}")
        return None, None
    return http(method, url, headers, body)


def ok(status):
    return status is not None and 200 <= status < 300


def short(body):
    return str(body)[:200]


# --- 1. Tenants ---------------------------------------------------------------

LINE = re.compile(r"^([A-Za-z][A-Za-z0-9]*):[ \t]*(.*?)[ \t]*$")
TENANT_RE = re.compile(r"^[a-z0-9]{1,30}$")
GITHUB_RE = re.compile(r"^[A-Za-z0-9-]{1,39}$")


def top_level(text):
    """Top-level `key: value` pairs; nested lines and comments are ignored."""
    keys = {}
    for line in text.splitlines():
        m = LINE.match(line)
        if not m:
            continue
        value = re.sub(r"\s+#.*$", "", m.group(2))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        keys[m.group(1)] = value
    return keys


def parse_tenant(stem, text):
    """Return the tenant dict, or raise ValueError."""
    keys = top_level(text)
    name = keys.get("tenant", "")
    if not TENANT_RE.match(name):
        raise ValueError(f"tenants/{stem}.yaml: tenant {name!r} must match {TENANT_RE.pattern}")
    if name != stem:
        raise ValueError(f"tenants/{stem}.yaml: tenant {name!r} must equal the file name")
    github = keys.get("github", "")
    if github and not GITHUB_RE.match(github):
        raise ValueError(f"tenants/{stem}.yaml: github {github!r} must match {GITHUB_RE.pattern}")
    return {
        "tenant": name,
        "group": keys.get("oidcGroup") or f"tenant-{name}-admin",
        "github": github,
        "wildcard": keys.get("wildcardTLS", "") != "false",
        "own_repo": "repos" in keys and keys["repos"] != "[]",
    }


def load_tenants():
    req = urllib.request.Request(os.environ["TENANTS_TARBALL"])
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = resp.read()
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"tenants download failed: {e}") from e
    tenants = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            m = re.match(r"^[^/]+/tenants/([^/]+)\.yaml$", member.name)
            if not m or not member.isfile():
                continue
            text = tar.extractfile(member).read().decode("utf-8")
            try:
                tenants.append(parse_tenant(m.group(1), text))
            except ValueError as e:
                error(str(e))
    return sorted(tenants, key=lambda t: t["tenant"])


# --- 2. Pocket ID -------------------------------------------------------------


def member_union(group_members):
    """Sorted union of the user ids of every tenant group."""
    union = set()
    for ids in group_members.values():
        union.update(ids)
    return sorted(union)


def pocket_id(tenants):
    base = os.environ["POCKET_ID_URL"].rstrip("/")
    hdr = {"X-API-Key": secret("pocket_id_api_key"), "Accept": "application/json"}
    members_group = os.environ["MEMBERS_GROUP"]

    groups = {}
    page = 1
    while True:
        status, body = http("GET", f"{base}/api/user-groups?pagination[limit]=100&pagination[page]={page}", hdr)
        if not ok(status):
            error(f"pocket-id: list groups: HTTP {status} {short(body)}")
            return
        items = body.get("data", []) if isinstance(body, dict) else body
        for g in items:
            groups[g["name"]] = g["id"]
        if len(items) < 100:
            break
        page += 1

    wanted = [(members_group, "Cloud tenants (all members)", None)]
    wanted += [(t["group"], f"Cloud tenant {t['tenant']}", t) for t in tenants]
    for name, friendly, tenant in wanted:
        if name in groups:
            continue
        status, body = write("POST", f"{base}/api/user-groups", hdr,
                             {"name": name, "friendlyName": friendly}, f"group {name}")
        if DRY_RUN:
            groups[name] = f"<new:{name}>"
        elif ok(status):
            groups[name] = body["id"]
        else:
            error(f"pocket-id: create group {name}: HTTP {status} {short(body)}")
            continue
        log(f"pocket-id: created group {name}")
        if tenant is not None:
            notices.append(tenant)

    def users_of(name):
        gid = groups.get(name)
        if gid is None:
            return None
        if gid.startswith("<new:"):
            return []
        status, body = http("GET", f"{base}/api/user-groups/{gid}", hdr)
        if not ok(status):
            error(f"pocket-id: read group {name}: HTTP {status} {short(body)}")
            return None
        return [u["id"] for u in body.get("users") or []]

    # Never shrink tenant-members on partial data: every tenant group must read.
    group_members = {}
    complete = True
    for t in tenants:
        ids = users_of(t["group"])
        if ids is None:
            complete = False
        else:
            group_members[t["group"]] = ids
    current = users_of(members_group)
    if complete and current is not None:
        union = member_union(group_members)
        if set(current) != set(union):
            status, body = write("PUT", f"{base}/api/user-groups/{groups[members_group]}/users", hdr,
                                 {"userIds": union}, f"{members_group} userIds ({len(union)} users)")
            if DRY_RUN or ok(status):
                log(f"pocket-id: {members_group} = {len(union)} users (updated)")
            else:
                error(f"pocket-id: set {members_group} members: HTTP {status} {short(body)}")
        else:
            log(f"pocket-id: {members_group} = {len(union)} users (unchanged)")
    else:
        log(f"pocket-id: {members_group} not updated this run (a group read failed)")

    members_id = groups.get(members_group)
    if members_id is None:
        return
    for cid in [c for c in os.environ["OIDC_CLIENT_IDS"].split(",") if c]:
        status, body = http("GET", f"{base}/api/oidc/clients/{cid}", hdr)
        if not ok(status):
            error(f"pocket-id: read client {cid}: HTTP {status} {short(body)}")
            continue
        if not body.get("isGroupRestricted"):
            log(f"pocket-id: client {cid} is open to every Pocket ID user")
            continue
        allowed = [g["id"] for g in body.get("allowedUserGroups") or []]
        if members_id in allowed:
            continue
        status, body = write("PUT", f"{base}/api/oidc/clients/{cid}/allowed-user-groups", hdr,
                             {"userGroupIds": allowed + [members_id]}, f"add {members_group}")
        if DRY_RUN or ok(status):
            log(f"pocket-id: client {cid} now allows {members_group}")
        else:
            error(f"pocket-id: client {cid} allowed groups: HTTP {status} {short(body)}")


# --- 3. deSEC -----------------------------------------------------------------


class Throttled(Exception):
    pass


def missing_policies(policies, domain, subnames):
    """(needs_default, [subnames lacking a TXT policy]) for one token."""
    has_default = any(p.get("domain") is None and p.get("subname") is None and p.get("type") is None
                      for p in policies)
    have = {p.get("subname") for p in policies if p.get("domain") == domain and p.get("type") == "TXT"}
    return not has_default, [s for s in subnames if s not in have]


def dns_query(name, qtype=1, attempts=2):
    """Raw UDP query with EDNS0 and the DO bit. The response bytes, or None."""
    labels = b"".join(bytes([len(p)]) + p.encode("ascii")
                      for p in name.split(".") if p) + b"\x00"
    qid = random.randrange(0, 65536)
    packet = (struct.pack("!HHHHHH", qid, 0, 1, 0, 0, 1)
              + labels + struct.pack("!HH", qtype, 1)
              + struct.pack("!BHHIH", 0, 41, 4096, 0x8000, 0))  # OPT, DO set
    try:
        addr = socket.getaddrinfo(AUTH_NS, 53, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
    except OSError:
        return None
    for _ in range(attempts):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(DNS_TIMEOUT)
        try:
            sock.sendto(packet, addr)
            data = sock.recv(4096)
        except OSError:
            continue
        finally:
            sock.close()
        if len(data) >= 12 and struct.unpack("!H", data[:2])[0] == qid:
            return data
    return None


def dns_skip_name(buf, off):
    """Step over a possibly compressed domain name."""
    while True:
        size = buf[off]
        if size == 0:
            return off + 1
        if size & 0xC0 == 0xC0:
            return off + 2
        off += 1 + size


def dns_parse(buf):
    """(rcode, [A addresses], RRSIG label count) or None when unusable."""
    if buf is None or len(buf) < 12:
        return None
    _, flags, questions, answers = struct.unpack("!HHHH", buf[:8])
    if flags & 0x0200:  # truncated: do not guess
        return None
    off = 12
    for _ in range(questions):
        off = dns_skip_name(buf, off) + 4
    ips, labels = [], None
    for _ in range(answers):
        off = dns_skip_name(buf, off)
        rtype, _, _, rdlen = struct.unpack("!HHIH", buf[off:off + 10])
        off += 10
        rdata = buf[off:off + rdlen]
        if rtype == 1 and rdlen == 4:
            ips.append(".".join(str(b) for b in rdata))
        elif rtype == 46 and rdlen >= 4:  # RRSIG: covered type, alg, labels
            labels = rdata[3]
        off += rdlen
    return flags & 0x000F, sorted(ips), labels


def auth_a(name):
    """(A addresses, RRSIG label count), or (None, None) when there is no reply."""
    parsed = dns_parse(dns_query(name))
    if parsed is None:
        return None, None
    _, ips, labels = parsed
    return ips, labels


def tenant_record(tenant, domain, cloud, edge, query=auth_a):
    """'ok' | 'missing' | 'drift' | 'unknown' for *.<tenant>.<cloud>.<domain>."""
    ips, labels = query(f"*.{tenant}.{cloud}.{domain}")
    if ips is None:
        return "unknown"
    if labels != len(domain.split(".")) + 2:
        return "missing"  # NXDOMAIN, or synthesised from *.<cloud>
    return "ok" if sorted(ips) == sorted(edge) else "drift"


def desec(tenants):
    base = "https://desec.io/api/v1"
    hdr = {"Authorization": f"Token {secret('desec_token')}", "Accept": "application/json"}
    domain = os.environ["DESEC_DOMAIN"]
    cloud = os.environ["CLOUD_SUBNAME"]
    edge = [ip for ip in os.environ["EDGE_IPS"].split(",") if ip]
    wild = [t["tenant"] for t in tenants if t["wildcard"]]
    if not wild:
        return
    # PUT with records=[] deletes the RRset, so an empty EDGE_IPS would wipe
    # every tenant record. Refuse instead of writing.
    if not edge:
        error("desec: EDGE_IPS is empty; refusing to touch tenant records")
        return

    # One authoritative query per tenant decides everything below, so a run
    # with nothing to do makes no deSEC API request at all.
    stale, unknown = [], []
    for t in wild:
        state = tenant_record(t, domain, cloud, edge)
        if state == "unknown":
            unknown.append(t)
        elif state != "ok":
            stale.append((t, state))
    if unknown:
        log(f"desec: no DNS answer for {', '.join(unknown)}; leaving them alone")

    now = datetime.datetime.now(datetime.timezone.utc)
    audit = now.hour == 3 and now.minute < 10
    if not stale and not unknown and not audit:
        log("desec: records match, no API calls")
        return
    if not stale and not audit:
        return

    def call(method, url, body=None, summary=""):
        if method == "GET":
            status, resp = http(method, url, hdr, body)
        else:
            status, resp = write(method, url, hdr, body, summary)
        if status == 429:
            raise Throttled()
        return status, resp

    try:
        status, tokens = call("GET", f"{base}/auth/tokens/")
        if not ok(status):
            error(f"desec: list tokens: HTTP {status} {short(tokens)}")
            tokens = []
        cert = [t for t in tokens if t.get("name") == os.environ["CERT_TOKEN_NAME"]]
        if ok(status) and not cert:
            error(f"desec: no token named {os.environ['CERT_TOKEN_NAME']}")
        for tok in cert:
            purl = f"{base}/auth/tokens/{tok['id']}/policies/rrsets/"
            status, policies = call("GET", purl)
            if not ok(status):
                error(f"desec: token {tok['id'][:8]} policies: HTTP {status} {short(policies)}")
                continue
            subnames = [f"_acme-challenge.{t}.{cloud}" for t in wild]
            need_default, missing = missing_policies(policies, domain, subnames)
            if need_default:
                status, resp = call("POST", purl, {"domain": None, "subname": None, "type": None},
                                    f"default policy on token {tok['id'][:8]}")
                if not (DRY_RUN or ok(status)):
                    error(f"desec: default policy on token {tok['id'][:8]}: HTTP {status} {short(resp)}")
                    continue
            for sub in missing:
                status, resp = call("POST", purl, {"domain": domain, "subname": sub, "type": "TXT", "perm_write": True},
                                    f"TXT policy {sub}")
                if DRY_RUN or ok(status):
                    log(f"desec: policy added for {sub} on token {tok['id'][:8]}")
                else:
                    error(f"desec: policy {sub} on token {tok['id'][:8]}: HTTP {status} {short(resp)}")

        # Bulk PUT on the collection creates a missing RRset or replaces a
        # drifted one; the per-RRset PUT can only replace (404 when missing).
        for t, state in stale:
            sub = f"*.{t}.{cloud}"
            status, resp = call("PUT", f"{base}/domains/{domain}/rrsets/",
                                [{"subname": sub, "type": "A", "ttl": 900, "records": edge}],
                                f"{sub} A {edge} ({state})")
            if DRY_RUN or ok(status):
                log(f"desec: {'would write' if DRY_RUN else 'wrote'} {sub} A {edge} ({state})")
            else:
                error(f"desec: write {sub} A: HTTP {status} {short(resp)}")
    except Throttled:
        log("desec: throttled, retrying next run")


# --- 4. GitHub ----------------------------------------------------------------


def github(tenants):
    base = "https://api.github.com"
    org = os.environ["GITHUB_ORG"]
    hdr = {
        "Authorization": f"Bearer {secret('github_token')}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "cloud-tenants",
    }
    for t in [t for t in tenants if not t["own_repo"]]:
        name = t["tenant"]
        repo = f"{base}/repos/{org}/tenant-{name}"
        status, body = http("GET", repo, hdr)
        if status == 404:
            status, body = write("POST", f"{base}/repos/{org}/{os.environ['TEMPLATE_REPO']}/generate", hdr,
                                 {"owner": org, "name": f"tenant-{name}",
                                  "description": f"Manifests for cloud tenant {name}", "private": False},
                                 f"tenant-{name} from {os.environ['TEMPLATE_REPO']}")
            if DRY_RUN or ok(status):
                log(f"github: created {org}/tenant-{name}")
            else:
                error(f"github: generate tenant-{name}: HTTP {status} {short(body)}")
            continue  # README and invitation on the next run, once the repo is populated
        if not ok(status):
            error(f"github: read tenant-{name}: HTTP {status} {short(body)}")
            continue

        status, body = http("GET", f"{repo}/contents/README.md", hdr)
        if ok(status):
            text = base64.b64decode(body["content"]).decode("utf-8")
            if "__TENANT__" in text:
                new = base64.b64encode(text.replace("__TENANT__", name).encode()).decode()
                status, resp = write("PUT", f"{repo}/contents/README.md", hdr,
                                     {"message": "docs: fill in the tenant name", "content": new, "sha": body["sha"]},
                                     "README.md")
                if DRY_RUN or ok(status):
                    log(f"github: README rendered for tenant-{name}")
                else:
                    error(f"github: README tenant-{name}: HTTP {status} {short(resp)}")
        elif status != 404:
            error(f"github: read README tenant-{name}: HTTP {status} {short(body)}")

        user = t["github"]
        if not user:
            continue
        status, body = http("GET", f"{repo}/collaborators/{user}", hdr)
        if ok(status):
            continue
        if status != 404:
            error(f"github: collaborator {user} on tenant-{name}: HTTP {status} {short(body)}")
            continue
        status, body = http("GET", f"{repo}/invitations", hdr)
        if not ok(status):
            error(f"github: invitations tenant-{name}: HTTP {status} {short(body)}")
            continue
        if any((i.get("invitee") or {}).get("login", "").lower() == user.lower() for i in body):
            continue
        status, body = write("PUT", f"{repo}/collaborators/{user}", hdr, {"permission": "push"},
                             f"invite {user} (push)")
        if DRY_RUN or ok(status):
            log(f"github: invited {user} to tenant-{name}")
        else:
            error(f"github: invite {user} to tenant-{name}: HTTP {status} {short(body)}")


# --- 5. Finish ----------------------------------------------------------------


def ntfy(title, body, priority, tags=None):
    try:
        url = secret("ntfy_url")
    except OSError as e:
        log(f"ntfy: no URL ({e})")
        return
    hdr = {"Title": title, "Priority": priority}
    if tags:
        hdr["Tags"] = tags
    req = urllib.request.Request(url, data=body.encode(), method="POST", headers=hdr)
    try:
        urllib.request.urlopen(req, timeout=TIMEOUT).close()
    except (urllib.error.URLError, OSError) as e:
        log(f"ntfy: post failed ({e})")


def alert_errors():
    # One alert an hour for a lasting failure, none for a blip.
    if errors and not DRY_RUN and datetime.datetime.now(datetime.timezone.utc).minute < 5:
        ntfy("cloud-tenants failed", "\n".join(errors[:5]), "high", "warning")


def main():
    log(f"cloud-tenants reconciler{' (DRY RUN)' if DRY_RUN else ''}")
    try:
        tenants = load_tenants()
    except (RuntimeError, tarfile.TarError) as e:
        error(str(e))
        tenants = []
    if not tenants:
        if not errors:
            error("no valid tenants found")
        alert_errors()
        return 1
    log("tenants: " + ", ".join(t["tenant"] for t in tenants))

    for section in (pocket_id, desec, github):
        try:
            section(tenants)
        except Exception as e:  # keep the other sections running
            error(f"{section.__name__}: {type(e).__name__}: {e}")

    log(f"done: {changes} changes, {len(errors)} errors")
    if not DRY_RUN:
        for t in notices:
            ntfy(f"cloud tenant {t['tenant']} is ready for members",
                 f"Add people to the group {t['group']} at https://au.2143.me", "default")
    alert_errors()
    return 1 if errors else 0


# --- Self-test ----------------------------------------------------------------

SAMPLES = {
    "canary": """# canary
tenant: canary
oidcGroup: tenant-canary
repos:
  - https://github.com/2143-Labs/cloud-argo.git
quota:
  cpu: "2"
hostnames:
  - echo.canary.cloud.2143.me
wildcardTLS: false
""",
    "ewan": """tenant: ewan
oidcGroup: tenant-ewan-admin
repos:
  - https://github.com/2143-Labs/tenant-ewan.git
limitRange:
  default:
    cpu: 250m
bandwidth: 250M
hostnames: []
# *.ewan.cloud.2143.me
wildcardTLS: true
""",
    "timestone": """tenant: timestone
oidcGroup: "tenant-timestone-admin"  # quoted, with a comment
repos:
  - https://github.com/2143-Labs/tenant-timestone.git
wildcardTLS: true
""",
    "alice": """# Tenant alice. Created by scripts/new-tenant.sh on 2026-12-02.
tenant: alice
size: small
""",
    "Bad_Name": "tenant: Bad_Name\n",
}


def selftest():
    canary = parse_tenant("canary", SAMPLES["canary"])
    assert canary == {"tenant": "canary", "group": "tenant-canary", "github": "",
                      "wildcard": False, "own_repo": True}, canary
    ewan = parse_tenant("ewan", SAMPLES["ewan"])
    assert ewan["group"] == "tenant-ewan-admin" and ewan["wildcard"] and ewan["own_repo"], ewan
    timestone = parse_tenant("timestone", SAMPLES["timestone"])
    assert timestone["group"] == "tenant-timestone-admin" and timestone["own_repo"], timestone
    alice = parse_tenant("alice", SAMPLES["alice"])
    assert alice == {"tenant": "alice", "group": "tenant-alice-admin", "github": "",
                     "wildcard": True, "own_repo": False}, alice
    assert parse_tenant("bob", "tenant: bob\nrepos: []\ngithub: bob-gh\n")["own_repo"] is False
    for stem, text in (("Bad_Name", SAMPLES["Bad_Name"]), ("carol", "tenant: alice\n"),
                       ("dave", "tenant: dave\ngithub: not/valid\n")):
        try:
            parse_tenant(stem, text)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{stem} should be rejected")

    assert member_union({"a": ["u2", "u1"], "b": ["u1", "u3"], "c": []}) == ["u1", "u2", "u3"]
    assert member_union({}) == []

    pol = [{"domain": None, "subname": None, "type": None},
           {"domain": "2143.me", "subname": "_acme-challenge.ewan.cloud", "type": "TXT"},
           {"domain": "2143.me", "subname": "_acme-challenge.x.cloud", "type": "A"}]
    subs = ["_acme-challenge.ewan.cloud", "_acme-challenge.x.cloud", "_acme-challenge.demo.cloud"]
    assert missing_policies(pol, "2143.me", subs) == (False, subs[1:])
    assert missing_policies([], "2143.me", subs[:1]) == (True, subs[:1])
    # DNS answer parsing: one A RRset plus RRSIG(labels), a synthesised answer
    # (labels 3), an empty answer, and a truncated reply.
    def _resp(ips, labels):
        q = b"\x08_dnstest\x03lan\x00" + struct.pack("!HH", 1, 1)
        body = b""
        for ip in ips:
            body += b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + bytes(int(x) for x in ip.split("."))
        if labels is not None:
            rdata = struct.pack("!HBB", 1, 13, labels) + b"\x00" * 21
            body += b"\xc0\x0c" + struct.pack("!HHIH", 46, 1, 30, len(rdata)) + rdata
        count = len(ips) + (1 if labels is not None else 0)
        return struct.pack("!HHHHHH", 0x1234, 0x8000, 1, count, 0, 0) + q + body

    assert dns_parse(_resp(["1.2.3.4"], 4)) == (0, ["1.2.3.4"], 4)
    assert dns_parse(_resp(["1.2.3.4"], 3)) == (0, ["1.2.3.4"], 3)
    assert dns_parse(_resp([], None)) == (0, [], None)
    assert dns_parse(struct.pack("!HH", 0x1234, 0x8200) + b"\x00" * 10) is None
    assert dns_parse(None) is None
    assert dns_parse(b"\x00") is None

    edge = ["2.25.220.79", "31.132.60.154"]
    assert tenant_record("t", "2143.me", "cloud", edge,
                         lambda n: (edge, 4)) == "ok"
    assert tenant_record("t", "2143.me", "cloud", edge,
                         lambda n: (edge, 3)) == "missing"
    assert tenant_record("t", "2143.me", "cloud", edge,
                         lambda n: (["192.0.2.1"], 4)) == "drift"
    assert tenant_record("t", "2143.me", "cloud", edge,
                         lambda n: ([], None)) == "missing"
    assert tenant_record("t", "2143.me", "cloud", edge,
                         lambda n: (None, None)) == "unknown"
    print("selftest: ok")
    return 0


if __name__ == "__main__":
    sys.exit(selftest() if sys.argv[1:] == ["--selftest"] else main())
