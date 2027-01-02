"""Converge the home-side pieces of every cloud tenant.

The tenant list is tenants/*.yaml on 2143-Labs/cloud-argo main. For each
tenant this ensures, and never deletes:

  * Pocket ID: the tenant's group (tenant-<t>-admin unless oidcGroup says
    otherwise), the shared group tenant-members (the union of every tenant
    group's members), and tenant-members on the cloud OIDC clients that are
    group-restricted;
  * deSEC: a TXT policy for _acme-challenge.<t>.acme on every token named
    cloud-cert-manager, for each tenant with wildcard TLS, inside a 15-minute
    window. The records themselves are served by the cloud cluster's own
    nameservers, so this process writes policies, never zone data;
  * GitHub: 2143-Labs/tenant-<t> from the template repository, its README and
    deploy/namespace.yaml filled in, and the tenant's `github:` user invited
    with push (only when the tenant file does not list its own repos).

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
import re
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request

DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
TIMEOUT = 20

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
        status, body = http("GET", f"{base}/api/admin/user-groups?pagination[limit]=100&pagination[page]={page}", hdr)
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
        status, body = write("POST", f"{base}/api/admin/user-groups", hdr,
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
        status, body = http("GET", f"{base}/api/admin/user-groups/{gid}", hdr)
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
            status, body = write("PUT", f"{base}/api/admin/user-groups/{groups[members_group]}/users", hdr,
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
        status, body = http("GET", f"{base}/api/admin/clients/{cid}", hdr)
        if not ok(status):
            error(f"pocket-id: read client {cid}: HTTP {status} {short(body)}")
            continue
        if not body.get("isGroupRestricted"):
            log(f"pocket-id: client {cid} is open to every Pocket ID user")
            continue
        allowed = [g["id"] for g in body.get("allowedUserGroups") or []]
        if members_id in allowed:
            continue
        status, body = write("PUT", f"{base}/api/admin/clients/{cid}/allowed-user-groups", hdr,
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


def desec_window(now):
    """True inside the minutes this process may call deSEC (UTC).

    Four short windows an hour keep this far below deSEC's 300 writes/day limit
    while retrying soon after a failure; the 03:00 stretch is the nightly
    backstop. Policy writes are idempotent, so a repeat costs nothing.
    """
    return now.minute % 15 < 5 or (now.hour == 3 and now.minute < 10)


def desec(tenants):
    base = "https://desec.io/api/v1"
    hdr = {"Authorization": f"Token {secret('desec_token')}", "Accept": "application/json"}
    domain = os.environ["DESEC_DOMAIN"]
    acme = os.environ["ACME_SUBNAME"]
    wild = [t["tenant"] for t in tenants if t["wildcard"]]
    if not wild:
        return
    if not desec_window(datetime.datetime.now(datetime.timezone.utc)):
        log("desec: outside policy window")
        return

    def call(method, url, body=None, summary=""):
        if method == "GET":
            status, resp = http(method, url, hdr, body)
        else:
            status, resp = write(method, url, hdr, body, summary)
        if status == 429:
            raise Throttled()
        return status, resp

    subnames = [f"_acme-challenge.{t}.{acme}" for t in wild]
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
    except Throttled:
        log("desec: throttled, retrying next run")


# --- 4. GitHub ----------------------------------------------------------------

# Files in the template repository that carry the __TENANT__ placeholder.
TEMPLATE_FILES = ("README.md", "deploy/namespace.yaml")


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

        for path in TEMPLATE_FILES:
            status, body = http("GET", f"{repo}/contents/{path}", hdr)
            if ok(status):
                text = base64.b64decode(body["content"]).decode("utf-8")
                if "__TENANT__" in text:
                    new = base64.b64encode(text.replace("__TENANT__", name).encode()).decode()
                    status, resp = write("PUT", f"{repo}/contents/{path}", hdr,
                                         {"message": f"chore: fill in the tenant name in {path}",
                                          "content": new, "sha": body["sha"]},
                                         path)
                    if DRY_RUN or ok(status):
                        log(f"github: {path} rendered for tenant-{name}")
                    else:
                        error(f"github: {path} tenant-{name}: HTTP {status} {short(resp)}")
            elif status != 404:  # 404: the tenant removed the file
                error(f"github: read {path} tenant-{name}: HTTP {status} {short(body)}")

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
           {"domain": "2143.me", "subname": "_acme-challenge.ewan.acme", "type": "TXT"},
           {"domain": "2143.me", "subname": "_acme-challenge.x.acme", "type": "A"}]
    subs = ["_acme-challenge.ewan.acme", "_acme-challenge.x.acme", "_acme-challenge.demo.acme"]
    assert missing_policies(pol, "2143.me", subs) == (False, subs[1:])
    assert missing_policies([], "2143.me", subs[:1]) == (True, subs[:1])
    # The 15-minute policy window: open at 0-4 past each quarter and through
    # 03:00-03:09, closed otherwise.
    def _utc(h, m):
        return datetime.datetime(2026, 12, 12, h, m, tzinfo=datetime.timezone.utc)

    for h, m in ((0, 0), (0, 4), (3, 5), (3, 9), (12, 30)):
        assert desec_window(_utc(h, m)), (h, m)
    for h, m in ((0, 5), (0, 14), (3, 10), (23, 59)):
        assert not desec_window(_utc(h, m)), (h, m)
    print("selftest: ok")
    return 0


if __name__ == "__main__":
    sys.exit(selftest() if sys.argv[1:] == ["--selftest"] else main())
