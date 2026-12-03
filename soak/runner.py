#!/usr/bin/env python3
"""L2 lifecycle soak runner (#55961, tasks 3.5, 3.6, 3.8) on the soak hosts in the soak fleet.

One cycle for one app on one host:
  1. make sure the FMA is available in the soak fleet (adds it if needed; remembers it as harness-owned)
  2. pre-check: the app must NOT already be on the host (its catalog `exists` query) -> otherwise skip;
     apps the harness didn't install are never touched
  3. install through Fleet          -> Fleet status vs presence on the host (S3), install output
  4. inventory after a refetch      -> reported version has the same shape as the FMA version (S1)
  5. uninstall through Fleet        -> status vs absence on the host (S3)
  6. reinstall + uninstall again    -> a host that had the app before behaves the same
Every step is recorded; the cycle JSON goes to results/soak/<date>/.

  python3 runner.py <slug> [--host <id>]     one cycle (host defaults to the platform's soak host)
  python3 runner.py --canaries [darwin|windows]
"""
import argparse, shlex, datetime, glob, json, os, re, socket, subprocess, sys, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.dirname(HERE)
sys.path.insert(0, WS)
import settings
CFG = settings.load()
# apps stuck.py caught hanging a host's queue: skipped on that host everywhere known_environment is (stuck.py)
_Q = os.path.join(WS, "results", "state", "quarantine.json")
QUARANTINE = json.load(open(_Q)) if os.path.exists(_Q) else {}
CFG.setdefault("known_environment", {}).update({k: v for k, v in QUARANTINE.items() if k not in CFG["known_environment"]})
REPO = settings.catalog_repo(CFG)  # CI: a sparse checkout
FID = CFG["soak_fleet_id"]
POLL, STEP_TIMEOUT = 15, 1800


def ctx_token(ctx):
    import yaml
    return yaml.safe_load(open(os.path.expanduser("~/.fleet/config")))["contexts"][ctx]["token"]


def token():
    # CI (task 4.9) passes the token as a secret env var; locally it comes from the fleetctl context
    return os.environ.get("FMA_SOAK_TOKEN") or ctx_token(CFG.get("fleetctl_context", "default"))


TOKEN = token()
if os.environ.get("FMA_SOAK_CA_FILE"):
    # prhost.py's throwaway server on the runner has a self-signed certificate: trust it as well as the usual CAs,
    # so the harness reaches it and vendors' HTTPS still verifies
    import ssl
    _ctx = ssl.create_default_context()
    _ctx.load_verify_locations(os.environ["FMA_SOAK_CA_FILE"])
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=_ctx)))
BASE = CFG["instance"].rstrip("/") + "/api/latest/fleet"


# POSTs that are safe to send twice: a live query, a refetch, a login
SAFE_POST = ("/query", "/refetch", "/login")


def api(method, path, body=None, timeout=120, tries=5):
    """HTTP errors are returned as (status, body). Connection errors on this side (DNS, resets, timeouts)
    are retried; after the last try they come back as status 0 so a cycle records them instead of crashing.
    A POST/PATCH/PUT that may have reached the server (timeout, reset) is not retried: a second install or script
    request would queue twice. Callers already treat status 0 as "no answer" and wait for the result."""
    resend = method in ("GET", "DELETE") or path.split("?")[0].endswith(SAFE_POST)
    for i in range(tries):
        req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": "Bearer " + TOKEN, "User-Agent": "fleet-qa-fma-soak", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                d = json.loads(raw)
            except Exception:
                d = None
            if isinstance(d, dict):
                # Fleet's message is generic ("Bad request"); the reason is in errors[]. Keep both, so a 400 says
                # which check refused it (pending request, title not available, wrong platform).
                why = "; ".join(str(x.get("reason")) for x in d.get("errors") or [] if isinstance(x, dict) and x.get("reason"))
                if why and why not in str(d.get("message") or ""):
                    d["message"] = f"{d.get('message') or e.code}: {why}"
                return e.code, d
            if d is not None:
                return e.code, {"message": str(d)[:300]}
            else:
                return e.code, {"message": raw[:300].decode(errors="replace")}
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = f"{type(e).__name__}: {e}"
            unsent = isinstance(getattr(e, "reason", e), (socket.gaierror, ConnectionRefusedError))
            if not (resend or unsent):
                return 0, {"message": f"no answer to {method} (not retried, it may have reached the server): {err}"}
            time.sleep(15 * (i + 1))
    return 0, {"message": f"connection failed after {tries} tries: {err}"}


def state_path(host):
    # one file per host: the macOS and Windows runs execute in parallel. Under results/state/ so CI can save and
    # restore all harness state as one folder (task 4.9).
    return os.path.join(WS, "results", "state", f"state-{host}.json")


def load_state(host):
    p = state_path(host)
    old = os.path.join(HERE, f"state-{host}.json")  # pre-4.9 location, read until the first save moves it
    for f in (p, old):
        if os.path.exists(f):
            return json.load(open(f))
    return {"harness_titles": {}, "harness_installed": {}}


def save_state(s, host):
    os.makedirs(os.path.dirname(state_path(host)), exist_ok=True)
    json.dump(s, open(state_path(host), "w"), indent=1)


def catalog_manifest(slug):
    base, plat = slug.split("/")
    if os.environ.get("FMA_CATALOG_DIR"):  # prhost.py: a PR head's manifests, served by a local origin
        return json.load(open(os.path.join(os.environ["FMA_CATALOG_DIR"], base, f"{plat}.json")))
    out = subprocess.run(["git", "-C", REPO, "show", f"origin/main:ee/maintained-apps/outputs/{base}/{plat}.json"],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def catalog_id(v):
    """Short fingerprint of what the catalog ships for one version: installer hash, scripts, queries. rc_report.py
    uses it to tell a catalog change (ships on its own, not a release blocker) from a Fleet build change."""
    import hashlib
    keep = {k: v.get(k) for k in ("version", "sha256", "install_script_ref", "uninstall_script_ref", "queries")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:12]


BUILD_FILE = os.path.join(WS, "results", "state", "fleet-build.json")


def build():
    """The instance's build, "<version> (<revision[:10]>)". Fleet 5 removed the public root /version (410 Gone), so
    ask the API's /version (needs the token) and keep it in results/state/fleet-build.json. The results branch is
    public, so jobs without the soak token (PR-checks plan and drafts, L1's rc target) read the soak's build from
    there. Without a working token, fall back to that saved file."""
    st, v = api("GET", "/version", timeout=30, tries=2)
    if st == 200 and isinstance(v, dict) and v.get("revision"):
        keep = {"version": v["version"], "revision": v["revision"]}
        try:
            old = json.load(open(BUILD_FILE))
        except Exception:
            old = {}
        if {k: old.get(k) for k in keep} != keep:
            os.makedirs(os.path.dirname(BUILD_FILE), exist_ok=True)
            json.dump({**keep, "seen": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")},
                      open(BUILD_FILE, "w"), indent=1)
    else:
        try:
            v = json.load(open(BUILD_FILE))
        except Exception:
            raise RuntimeError(f"GET /version returned {st}: {v.get('message') if isinstance(v, dict) else v}")
    return f"{v['version']} ({v['revision'][:10]})"


PRESENCE_ERRORS = []


def present(host, exists_query, tries=4):
    """True/False from the app's catalog `exists` query; None if the host never answered.
    Right after an install or uninstall the host is busy, so retry before giving up; then ask the host's own
    osqueryd through a script (present_by_script) before calling it unknown."""
    for i in range(tries):
        st, d = api("POST", f"/hosts/{host}/query", {"query": exists_query}, timeout=180)
        if st == 200 and not d.get("error"):
            return len(d.get("rows") or []) > 0
        PRESENCE_ERRORS.append(f"{st} {d.get('error') or d.get('message')}"[:160])
        time.sleep(20)
    got = present_by_script(host, exists_query)
    if got is not None:
        PRESENCE_ERRORS.append(f"answered by the osqueryd script fallback: {got}")
    return got


def programs_named(host, name, tries=3):
    """Windows: the `programs` rows named exactly `name`, any publisher. That's how Fleet's inventory matches a Windows
    title, while catalog exists queries usually also pin the publisher, so an entry that lost its Publisher (a Burn
    bundle's half-removed key: Omnissa Horizon Client, #60688) passes the exists check yet Fleet still lists the app.
    None if the host didn't answer."""
    sql = ("SELECT name, version, publisher, identifying_number FROM programs WHERE name = '%s';"
           % name.replace("'", "''"))
    for i in range(tries):
        st, d = api("POST", f"/hosts/{host}/query", {"query": sql}, timeout=180)
        if st == 200 and not d.get("error"):
            return d.get("rows") or []
        if i < tries - 1:
            time.sleep(20)
    return None


def describe_named(rows):
    r = rows[0]
    more = f" (+{len(rows) - 1} more)" if len(rows) > 1 else ""
    return (f"{r.get('version') or 'no version'}, publisher {r.get('publisher') or 'none'}, "
            f"{r.get('identifying_number') or 'no product code'}{more}")


def named_after_uninstall(host, name, rec, find, wait=60):
    """After the last uninstall: an Add or Remove Programs entry with the app's own name that the exists query
    doesn't match. The leftovers diff can't see it when the key was already there before the install (an earlier
    cycle left it), and the exists query misses it when the publisher differs or is gone."""
    if not name:
        return
    rows = programs_named(host, name)
    if rows:
        time.sleep(wait)  # a bundle can drop its own key a moment after the uninstall returns
        rows = programs_named(host, name)
    rec["programs_named_after_uninstall"] = rows
    if rows:
        find("leftover", f"after the uninstall, Add or Remove Programs still has an entry named {name!r} "
                         f"({describe_named(rows)}) that the exists query doesn't match: Fleet's inventory still "
                         f"lists the app")


OSQUERYD_SHELL = {
    # orbit's bundled osqueryd in shell mode (-S): same tables and query as the live query, through the script
    # channel instead of distributed reads. 149 cycles 2026-11-15..20 ended "presence unknown" because a busy
    # host never answered the live query.
    "darwin": 'Q=$(echo {b64} | base64 -D); for b in /opt/orbit/bin/osqueryd/*/stable/osquery.app/Contents/MacOS/osqueryd; '
              'do "$b" -S --json "$Q"; exit $?; done; exit 3',
    "windows": "$q = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}'))\n"
               "$b = Get-ChildItem 'C:\\Program Files\\Orbit\\bin\\osqueryd\\*\\stable\\osqueryd.exe' | Select-Object -First 1\n"
               "if (-not $b) {{ exit 3 }}\n& $b.FullName -S --json $q\nexit $LASTEXITCODE",
}


def present_by_script(host, exists_query, timeout=600):
    """True/False from running the exists query in the host's osqueryd shell, or None (no platform, script failed,
    output not a JSON array)."""
    import base64
    code, d = api("GET", f"/hosts/{host}")
    plat = {"darwin": "darwin", "windows": "windows"}.get(((d.get("host") or {}).get("platform") or "") if code == 200 else "")
    if not plat:
        return None
    body = OSQUERYD_SHELL[plat].format(b64=base64.b64encode(exists_query.encode()).decode())
    res = run_script(host, body, timeout=timeout)
    out = res.get("output") or ""
    if res.get("exit_code") != 0 or "[" not in out:
        return None
    try:
        rows = json.loads(out[out.index("["):out.rindex("]") + 1])
    except ValueError:
        return None
    return len(rows) > 0 if isinstance(rows, list) else None

def scope_query(exists_q, hive):
    """Windows: the catalog exists query's DisplayName match, limited to the uninstall keys of one registry hive
    ("HKEY_LOCAL_MACHINE" = machine-wide, "HKEY_USERS" = per-user), or None when the query isn't a plain programs
    name match. osquery's `programs` reads both hives, so the exists query alone can't tell the copies apart."""
    if not exists_q.strip().startswith("SELECT 1 FROM programs"):
        return None
    m = re.search(r"\bname\s+(=|LIKE)\s+'((?:[^']|'')*)'", exists_q, re.I)
    if not m:
        return None
    # osquery's registry table expands % only in the last key segment, so WOW6432Node (where 32-bit installers
    # like OneDriveSetup.exe and Edge register) needs its own pattern; one "SOFTWARE\%Microsoft" missed Edge on 859
    keys = {"HKEY_LOCAL_MACHINE": [r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\%",
                                   r"HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\%"],
            "HKEY_USERS": [r"HKEY_USERS\%\Software\Microsoft\Windows\CurrentVersion\Uninstall\%"]}[hive]
    where = " OR ".join(f"key LIKE '{k}'" for k in keys)
    return (f"SELECT 1 FROM registry WHERE ({where}) AND name = 'DisplayName' "
            f"AND data {m.group(1).upper()} '{m.group(2)}';")


def run_script(host, body, timeout=900, raw=False):
    """Run a one-off script on the host (as root / SYSTEM) and wait for its result.
    raw=True adds "raw_output", unscrubbed, for paths the harness acts on (a scrubbed C:\\Users\\<user>\\... path
    matches no process). Never save a raw=True result in a record."""
    st, d = api("POST", "/scripts/run", {"host_id": host, "script_contents": body})
    if st >= 300:
        return {"error": f"{st} {d.get('message')}"}
    eid = d.get("execution_id")
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(15)
        st, r = api("GET", f"/scripts/results/{eid}")
        if r.get("exit_code") is not None:
            res = {"execution_id": eid, "exit_code": r["exit_code"], "output": scrub(r.get("output", ""))}
            if raw:
                res["raw_output"] = r.get("output", "")
            return res
    return {"execution_id": eid, "error": "no result in time"}


# What the FMA macOS uninstall scripts' trash() names an item it moves to the console user's Trash (Homebrew's `zap
# trash:`): <name>_<YYYY-MM-DD>-<epoch>_<random>[_<n>]. Nobody empties a soak host's Trash, so every cycle's app data
# stayed: 865 had 4,140 such items (37 GB, Postman's 672 MB ShipIt cache once per cycle) and fell below disk.min_gb on
# 2026-11-29, which skipped every cycle there, the Fleet 5 canaries included.
FMA_TRASH_RE = r".*/[^/]+_[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]+_[0-9]+(_[0-9]+)?"


def trash_sweep_script(min_age_minutes):
    """macOS: remove only items in /Users/*/.Trash named like the FMA uninstall's trash() output, moved there at least
    min_age_minutes ago (ctime: mv keeps an item's mtime, the rename sets its ctime). Prints "swept <n> <MB>"."""
    return f"""#!/bin/sh
n=0; mb=0
for t in /Users/*/.Trash; do
  [ -d "$t" ] || continue
  find -E "$t" -mindepth 1 -maxdepth 1 -regex '{FMA_TRASH_RE}' -cmin +{int(min_age_minutes)} -print0 2>/dev/null > "/tmp/fma-trash.$$"
  [ -s "/tmp/fma-trash.$$" ] || {{ rm -f "/tmp/fma-trash.$$"; continue; }}
  s=$(xargs -0 du -sm < "/tmp/fma-trash.$$" 2>/dev/null | awk '{{s+=$1}} END {{print s+0}}')
  c=$(tr -cd '\\0' < "/tmp/fma-trash.$$" | wc -c | tr -d ' ')
  xargs -0 rm -rf < "/tmp/fma-trash.$$" 2>/dev/null
  rm -f "/tmp/fma-trash.$$"
  n=$((n + c)); mb=$((mb + s))
done
echo "swept $n $mb"
"""


def empty_fma_trash(host):
    """Sweep the FMA uninstall leftovers out of a macOS soak host's Trash (trash_sweep_script); refetch the host when
    anything went, so the disk gate (low_disk) reads the new free space. Returns (items, MB) or None."""
    conf = CFG.get("trash", {})
    if not conf.get("sweep", True):
        return None
    res = run_script(host, trash_sweep_script(conf.get("min_age_minutes", 60)), timeout=600)
    m = re.search(r"swept (\d+) (\d+)", res.get("output") or "")
    if not m:
        print(f"trash sweep on {host}: no result ({res.get('error') or res.get('output', '')[:200]})")
        return None
    n, mb = int(m.group(1)), int(m.group(2))
    print(f"trash sweep on {host}: {n} FMA uninstall item(s), {mb} MB")
    if n:
        api("POST", f"/hosts/{host}/refetch")
    return n, mb


def patch_closed_path(plat):
    return os.path.join(WS, "results", "state", f"patch-closed-{plat}.json")


def app_slug(key):
    """The slug of a triage / known_environment key "<slug>[@<host>]". Slugs can hold an @ themselves
    (firefox@developer-edition/darwin), so only a trailing @<host id> is a host."""
    return re.sub(r"@\d+$", "", key)


def busy_slugs():
    """Apps a multi-pass scenario (patch_closed.py) holds on a host: cycles, the update path and cleanup skip them."""
    out = set()
    for plat in ("darwin", "windows"):
        try:
            a = json.load(open(patch_closed_path(plat))).get("active")
        except (OSError, ValueError):
            continue
        if a:
            out.add(a["slug"])
    return out


def host_sw(host, title_id):
    st, d = api("GET", f"/hosts/{host}/software?available_for_install=true&per_page=500&{'fleet_id'}={FID}")
    return next((s for s in d.get("software", []) if s.get("id") == title_id), None)


def host_snapshot(host):
    st, d = api("GET", f"/hosts/{host}")
    h = d.get("host") or {}
    return {"status": h.get("status"), "seen": h.get("seen_time"), "restarted": h.get("last_restarted_at"),
            "software_updated": h.get("software_updated_at")}


def utc(ts):
    return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


# times a cycle's polling found its host offline; finish() uses it to tell a disrupted cycle from a real finding
HOST_OFFLINE_SEEN = []
STALE_INVENTORY_MIN = 120  # software_updated_at this far behind seen_time, unchanged through a cycle


def start_watch(host):
    HOST_OFFLINE_SEEN.clear()
    PRESENCE_ERRORS.clear()  # per cycle: --canaries / --update-all run many cycles in one process
    return host_snapshot(host)


def disruption(rec):
    """Why the host can't be trusted for this cycle: it restarted (Fleet's last_restarted_at moved; it's computed from
    uptime, so allow some jitter) or was seen offline. The VMs' Mac is managed with FileVault, so a restart leaves
    them down until someone logs in."""
    a, b = rec.get("host_at_start") or {}, rec.get("host_at_end") or {}
    why = []
    if a.get("restarted") and b.get("restarted") and abs((utc(b["restarted"]) - utc(a["restarted"])).total_seconds()) > 300:
        why.append(f"restarted at {b['restarted']}")
    if HOST_OFFLINE_SEEN:
        why.append(f"offline at {HOST_OFFLINE_SEEN[0]}")
    if b.get("status") and b["status"] != "online":
        why.append(f"{b['status']} when the cycle ended")
    # 2026-11-19: 858 stayed online but sent no software inventory for 12 h, so every app it ran "never showed up in
    # inventory" (S1) and landed in the RC regression report. A cycle refetches the host; if software_updated_at
    # didn't move through the whole cycle and is hours old, the host's inventory is stuck, not the app.
    # Fleet only moves software_updated_at when the host's software list changes, so this counts only for a cycle
    # that installed something (an idle host's timestamp is old, and a failed add changes nothing).
    su, eu = a.get("software_updated"), b.get("software_updated")
    installed = any(k.endswith("_status") and v == "installed" for k, v in rec.items())
    if installed and su and su == eu and b.get("seen") and (utc(b["seen"]) - utc(eu)).total_seconds() > STALE_INVENTORY_MIN * 60:
        why.append(f"software inventory frozen since {eu}")
    return why


def wait_status(host, title_id, pending, timeout=STEP_TIMEOUT):
    t0 = time.time()
    # first wait (briefly) for Fleet to show the request as pending; polling straight away can still see the
    # previous status ("installed" right after an uninstall request) and stop too early
    while time.time() - t0 < 90:
        s = host_sw(host, title_id)
        if s and s.get("status") == pending:
            break
        time.sleep(5)
    n = 0
    while time.time() - t0 < timeout:
        s = host_sw(host, title_id)
        if s and s.get("status") != pending:
            return s, round(time.time() - t0)
        n += 1
        if n % 20 == 0 and host_snapshot(host)["status"] != "online":  # every ~5 min
            HOST_OFFLINE_SEEN.append(datetime.datetime.now().isoformat(timespec="seconds"))
        time.sleep(POLL)
    return host_sw(host, title_id), None


def upcoming(host):
    st, d = api("GET", f"/hosts/{host}/activities/upcoming?per_page=100")
    return d.get("activities") or [] if st == 200 else None


def queue_idle(host, timeout=STEP_TIMEOUT):
    """Wait for the host's queue to empty before asking for anything. Fleet runs a host's activities one at a time,
    so a request behind a slow one (a big download on the instance's slow link) only times out here and piles up:
    on 2026-10-31 canaries left 14 installs queued on 631 that way."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if upcoming(host) == []:
            return True
        time.sleep(POLL * 4)
    return False


def cancel_pending(host, title_id):
    """After a step times out, take back what it queued, so it doesn't run later untracked."""
    codes = []
    for a in upcoming(host) or []:
        if (a.get("details") or {}).get("software_title_id") == title_id and not a.get("fleet_initiated"):
            codes.append(api("DELETE", f"/hosts/{host}/activities/upcoming/{a['uuid']}")[0])
    return codes


class AddEnvironment(RuntimeError):
    """Adding the FMA failed for a reason that isn't a finding; str(e) is the record's outcome."""


def variant_sibling(slug):
    """The title an -arm64 build or an @variant shares its unique_identifier with ("slack-arm64/windows" ->
    "slack/windows", "firefox@esr/darwin" -> "firefox/darwin"), or None."""
    base, plat = slug.split("/")
    sib = base[:-len("-arm64")] if base.endswith("-arm64") else base.split("@")[0]
    return f"{sib}/{plat}" if sib != base else None


# prhost.py: {slug: title id} of a custom package it uploaded for a catalog PR (Windows on qa.fleetdm.com, where a PR's
# manifest can't arrive as an FMA); the cycle uses that title instead of adding the FMA
TITLE_OVERRIDE = {}


def ensure_title(slug, state, host):
    if slug in TITLE_OVERRIDE:
        return TITLE_OVERRIDE[slug], False
    for attempt in (1, 2):
        st, d = api("GET", f"/software/fleet_maintained_apps?fleet_id={FID}&per_page=2000")
        if st == 200 or attempt == 2:
            break
        time.sleep(60)
    if st != 200:
        # an error answer has no app list: without this check every 524 night read as "not in the FMA catalog"
        # (dropzone/darwin, sqlectron/windows on 2026-12-01, when qa hung on authenticated requests)
        msg = d.get("message") if isinstance(d, dict) else ""
        raise AddEnvironment(f"environment: the FMA catalog lookup failed {st}: {msg}"[:300])
    apps = d.get("fleet_maintained_apps", [])
    row = next((a for a in apps if a["slug"] == slug), None)
    if not row:
        raise RuntimeError(f"{slug} not in the FMA catalog on this instance")
    if row.get("software_title_id"):
        return row["software_title_id"], False
    for attempt in (1, 2):
        st, d = api("POST", "/software/fleet_maintained_apps", {"fleet_maintained_app_id": row["id"], "fleet_id": FID}, timeout=900)
        tid = d.get("software_title_id") if st < 300 else None
        if st >= 500 or st == 0:
            tid = added_late(slug)
        # a 502/524 is the proxy in front of qa giving up (43 + 14 adds 2026-11-15..20), not Fleet: one more try
        if tid or attempt == 2 or st not in (0, 502, 503, 504, 524):
            break
        time.sleep(60)
    if not tid:
        msg = d.get("message") if isinstance(d, dict) else ""
        sib = variant_sibling(slug)
        if st == 409 and sib and any(a["slug"] == sib and a.get("software_title_id") for a in apps):
            if "@" not in slug.split("/")[0]:
                # by design (PR #52964, #53050): an -arm64 build is the same app as its x64 sibling, one title per fleet
                raise AddEnvironment(f"environment: by design: {sib} is already in the fleet and shares this title "
                                     f"(add failed 409: {msg})")
            # an @variant can be a different product (Druva inSync vs GovCloud). A customer reported this as a bug
            # (#57051, open), so it stays a finding; triage.json's "*" entry files it under #57051 until that closes
            raise RuntimeError(f"add failed 409: variant shares its sibling's title (#57051): {sib} is already in "
                               f"the fleet: {msg}")
        raise RuntimeError(f"add failed {st}: {msg}")
    state["harness_titles"][slug] = tid
    save_state(state, host)
    return tid, True

def added_late(slug, minutes=10):
    """The title Fleet created after the add request itself failed, or None. Cloudflare in front of qa gives up on
    a request after ~100 s (524, or 502 through the tunnel) while Fleet keeps downloading the installer and adds the
    title anyway: QGIS LTR's 1.55 GB DMG took 125 s and was in the fleet at 15:13 (2026-11-11). Without this the
    cycle fails at "add" and the title stays behind as if someone else had added it."""
    end = time.time() + minutes * 60
    while time.time() < end:
        time.sleep(30)
        st, d = api("GET", f"/software/fleet_maintained_apps?fleet_id={FID}&per_page=2000")
        row = next((a for a in d.get("fleet_maintained_apps", []) if a["slug"] == slug), None)
        if row and row.get("software_title_id"):
            print(f"{slug}: the add request failed but Fleet added it anyway (title {row['software_title_id']})")
            return row["software_title_id"]
    return None


# Error text that means the install script really failed, even if Fleet says "installed" and the app is on disk
# (#51123: "Success" followed by `realpath: ... No such file` and `hdiutil: attach failed`). Kept to specific
# phrases: MSI verbose logs and plist dumps are full of the bare words "error" and "failed".
ERROR_MARKERS = re.compile(r"realpath: .*No such file|hdiutil: .*failed|image not recognised|Error running|"
                           r"script execution error|exit status [1-9]|command not found|Permission denied|"
                           r"cannot open|is damaged|No space left", re.I)


# the whole version is a numeric release plus a pre-release suffix (not a hash: spotify 1.3.6.1921.g7086c071a617)
PRE = re.compile(r"(?i)(?<=\d)[._-]?(alpha|beta|preview|pre|dev|rc|a|b)\.?(\d*)$")


def vkey(v):
    """(release numbers, pre-release rank): a pre-release (160.0b2) sorts below its release (160.0)."""
    s = str(v)
    m = PRE.search(s) if re.fullmatch(r"(?i)v?\d+(?:[._]\d+)*[._-]?(?:alpha|beta|preview|pre|dev|rc|a|b)\.?\d*", s) else None
    rank = {"dev": 0, "alpha": 1, "a": 1, "beta": 2, "b": 2}
    rel, pre = (s[:m.start()], (rank.get(m.group(1).lower(), 3), int(m.group(2) or 0))) if m else (s, (4, 0))
    return [int(x) for x in re.findall(r"\d+", rel)], pre


def vcmp(a, b):
    """Numeric compare; trailing zeros don't matter (2.42304.2.0 == 2.42304.2); 160.0b2 < 160.0."""
    (pa, ra), (pb, rb) = vkey(a), vkey(b)
    n = max(len(pa), len(pb))
    ka, kb = (pa + [0] * (n - len(pa)), ra), (pb + [0] * (n - len(pb)), rb)
    return (ka > kb) - (ka < kb)


def same_version(got, want):
    """True when the host's version is the catalog's, allowing a trailing build number the installer adds
    (8x8 Work pinned to 8.37.2 registers as 8.37.2.1)."""
    return vcmp(got, want) == 0 or str(got).startswith(f"{want}.")


def vshape(v):
    return len([p for p in re.split(r"[.\-_ ]", str(v)) if p])


def last_result_id(sw, kind):
    pkg = (sw or {}).get("software_package") or {}
    return ((pkg.get("last_install") or {}).get("install_uuid") if kind == "install"
            else (pkg.get("last_uninstall") or {}).get("script_execution_id"))


def not_run(host, tid, rec, label, kind, before):
    """A request that was cancelled (or never ran) leaves the previous result in place, and Fleet goes back to the
    previous status: 2026-10-31 an upgrade cancelled mid-wait read as "installed" with the old version's output.
    Only a new result counts."""
    s = host_sw(host, tid)
    if rec.get(f"{label}_status") and rec[f"{label}_status"] != f"pending_{kind}" and last_result_id(s, kind) == before:
        rec[f"{label}_status"] = f"not_run (no new {kind} result; status was {rec[f'{label}_status']})"
        return True
    return False


def self_service_due(slug, day=None):
    """config self_service.share of cycles (stable per app per day) do their second install the way an end user does:
    Fleet Desktop's self-service endpoint instead of the admin's (#51138 #57583 #59238 ran through self-service)."""
    import zlib
    share = CFG.get("self_service", {}).get("share", 0.25)
    day = day or datetime.date.today().isoformat()
    return zlib.crc32(f"{slug}|{day}".encode()) % 100 < share * 100


SS_DARWIN = r'''#!/bin/bash
T=$(cat /opt/orbit/identifier 2>/dev/null)
[ -n "$T" ] || { echo "SS_STATUS=0 no device token on the host"; exit 0; }
code=$(curl -s -m 60 __CURL_CA__-o /tmp/fleet-qa-ss.out -w '%{http_code}' -X POST -H 'Content-Length: 0' "__URL__$T/software/install/__TID__")
echo "SS_STATUS=$code $(head -c 300 /tmp/fleet-qa-ss.out | tr -d '\n' | sed "s/$T/<token>/g")"; rm -f /tmp/fleet-qa-ss.out
'''

SS_WINDOWS = r'''
$t = (Get-Content "C:\Program Files\Orbit\identifier" -Raw -ErrorAction SilentlyContinue)
if (-not $t) { Write-Output "SS_STATUS=0 no device token on the host"; exit 0 }
$t = $t.Trim()
try {
  $r = Invoke-WebRequest -UseBasicParsing -Method POST -TimeoutSec 60 -Uri ("__URL__" + $t + "/software/install/__TID__")
  Write-Output "SS_STATUS=$([int]$r.StatusCode)"
} catch {
  $code = 0; if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
  Write-Output ("SS_STATUS=$code " + ("$($_.ErrorDetails.Message)" -replace [regex]::Escape($t), "<token>"))
}
'''


def self_service_request(host, tid, plat):
    """Ask for the install from the host itself with its own device token (orbit's identifier file), as a click in
    Fleet Desktop does. The token never leaves the host; the soak's API user (a fleet maintainer) can't read device
    URLs anyway. Returns (HTTP status or 0, message)."""
    url = CFG["instance"].rstrip("/") + "/api/latest/fleet/device/"
    # a throwaway Fleet with a self-signed cert (soak/prhost.py on a GitHub runner, which is also the host): the
    # host-side curl needs the same CA the harness trusts, or it fails before reaching Fleet (curl's 000)
    ca = os.environ.get("FMA_SOAK_CA_FILE", "")
    curl_ca = f"--cacert '{ca}' " if ca and "'" not in ca else ""
    body = (SS_DARWIN if plat == "darwin" else SS_WINDOWS).replace("__URL__", url).replace("__TID__", str(tid))
    body = body.replace("__CURL_CA__", curl_ca)
    r = run_script(host, body, timeout=600)
    m = re.search(r"SS_STATUS=(\d+)\s*(.*)", r.get("output", ""))
    if not m:
        return 0, r.get("error") or "no answer from the host-side request"
    st, msg = int(m.group(1)), m.group(2).strip()[:300]
    if st == 0 and not msg:
        msg = "the host-side request never reached Fleet (connection or TLS failure)"
    return st, msg


def install(host, tid, rec, label, via="admin"):
    before = last_result_id(host_sw(host, tid), "install")
    if via == "self_service":
        rec[f"{label}_via"] = "self_service"
        if not title_pkg(tid).get("self_service"):
            rec[f"{label}_self_service_enabled"] = patch_pkg(tid, {"self_service": "true"})
        st, msg = self_service_request(host, tid, rec["slug"].split("/")[1])
        d = {"message": msg}
    else:
        st, d = api("POST", f"/hosts/{host}/software/{tid}/install")
    rec[f"{label}_request"] = st
    if st >= 300 or st == 0:
        rec[f"{label}_error"] = d.get("message")
        return None
    s, secs = wait_status(host, tid, "pending_install")
    rec[f"{label}_status"], rec[f"{label}_seconds"] = (s or {}).get("status"), secs
    if secs is None and rec[f"{label}_status"] == "pending_install":
        rec[f"{label}_cancelled_after_timeout"] = cancel_pending(host, tid)
    if not_run(host, tid, rec, label, "install", before):
        return s
    uuid = (((s or {}).get("software_package") or {}).get("last_install") or {}).get("install_uuid")
    if uuid:
        st, r = api("GET", f"/software/install/{uuid}/results")
        res = r.get("results", {})
        out = res.get("output") or ""
        rec[f"{label}_output_tail"] = scrub(out)[-600:]
        rec[f"{label}_error_markers"] = sorted({m.group(0)[:80] for m in ERROR_MARKERS.finditer(out)})
        # quit/relaunch lines from the install script come early, before the tail (S6, running.py), including
        # force_quit_application's (#59031: "Stopping application", "stopped", "didn't stop; forcing it to quit")
        rec[f"{label}_app_lines"] = [scrub(l.strip())[:160] for l in out.splitlines()
                                     if re.search(r"was running|quit|relaunch|stop|whether application", l, re.I)][:10]
    return s


def uninstall(host, tid, rec, label):
    before = last_result_id(host_sw(host, tid), "uninstall")
    st, d = api("POST", f"/hosts/{host}/software/{tid}/uninstall")
    rec[f"{label}_request"] = st
    if st >= 300:
        rec[f"{label}_error"] = d.get("message")
        return None
    s, secs = wait_status(host, tid, "pending_uninstall")
    rec[f"{label}_status"], rec[f"{label}_seconds"] = (s or {}).get("status"), secs
    if secs is None and rec[f"{label}_status"] == "pending_uninstall":
        rec[f"{label}_cancelled_after_timeout"] = cancel_pending(host, tid)
    if not_run(host, tid, rec, label, "uninstall", before):
        return s
    eid = (((s or {}).get("software_package") or {}).get("last_uninstall") or {}).get("script_execution_id")
    if eid:
        st, r = api("GET", f"/scripts/results/{eid}")
        rec[f"{label}_output_tail"] = scrub(r.get("output") or "")[-600:]
        rec[f"{label}_exit_code"] = r.get("exit_code")
    return s


FLEETD_DESKTOP = {"darwin": "/opt/orbit/bin/desktop/%", "windows": "%\\Orbit\\bin\\desktop\\%"}


def fleetd_desktop_running(host, plat):
    """fleetd's own Fleet Desktop (not the Fleet Desktop FMA): True/False, None if the host didn't answer."""
    st, d = api("POST", f"/hosts/{host}/query",
                {"query": f"SELECT pid FROM processes WHERE path LIKE '{FLEETD_DESKTOP[plat]}';"}, timeout=180)
    return bool(d.get("rows")) if st == 200 and not d.get("error") else None


_CASKS = {}


def cask_has_arm_build(slug):
    """True if the Homebrew cask ships a separate Apple Silicon build (its API `url` is the arm64 one; an Intel
    macOS variation with a different URL means the builds differ), False if not, None if unknown."""
    base = slug.split("/")[0]
    if base in _CASKS:
        return _CASKS[base]
    try:
        token = json.load(open(os.path.join(REPO, "ee/maintained-apps/inputs/homebrew", base + ".json")))["token"]
        with urllib.request.urlopen(f"https://formulae.brew.sh/api/cask/{token}.json", timeout=30) as r:
            c = json.loads(r.read())
        intel = [v.get("url") for k, v in (c.get("variations") or {}).items()
                 if not k.startswith("arm64_") and not k.endswith("_linux") and v.get("url")]
        _CASKS[base] = any(u != c.get("url") for u in intel)
    except Exception:
        _CASKS[base] = None
    return _CASKS[base]


def arch_findings(host, ctx, slug, rec, find):
    """#48010: an Intel-only executable on an Apple Silicon host, when Homebrew has an Apple Silicon build."""
    exe = (ctx or {}).get("exe")
    if not exe:
        return
    r = run_script(host, f"echo HOST=$(uname -m); echo EXE=$(lipo -archs {shlex.quote(exe)} 2>&1)", timeout=300)
    out = r.get("output", "")
    hm, em = re.search(r"HOST=(\S+)", out), re.search(r"EXE=(.*)", out)
    rec["arch"] = {"host": hm and hm.group(1), "exe": em and em.group(1).strip()}
    if not (hm and em) or hm.group(1) != "arm64" or "arm64" in em.group(1) or "x86_64" not in em.group(1):
        return
    arm = cask_has_arm_build(slug)
    rec["arch"]["cask_has_arm_build"] = arm
    if arm:
        find("S2", f"the installed executable is {em.group(1).strip()} only on an Apple Silicon host, though the "
                   f"Homebrew cask has an Apple Silicon build (#48010 shape)")
    else:
        rec["arch"]["note"] = "Intel-only on Apple Silicon, but upstream ships no Apple Silicon build (Rosetta)"


def replaces_preexisting(slug, host):
    """Whether a copy of the app that the harness didn't install gets uninstalled so the FMA can be tested. Only on
    the soak's own hosts and pool runners: a one-off cycle on a shared host (Mac 50 on main) never removes apps. On an
    except_hosts host only the apps its `allow` list names, and those are reinstalled afterwards (restores_preexisting)."""
    c = CFG.get("replace_preexisting", {})
    soak_host = host in {h for hs in (*CFG["hosts"].values(), *CFG.get("standby", {}).values()) for h in hs} \
        or bool(os.environ.get("FMA_SOAK_POOL_SLOT"))
    allowed = host not in c.get("except_hosts", []) or slug in c.get("allow", {}).get(str(host), [])
    return bool(c.get("enabled")) and soak_host and allowed and slug not in c.get("keep", [])


def restores_preexisting(host):
    """A host people use (except_hosts) gets a replaced app back: reinstalled at the catalog version when the cycle ends."""
    return host in CFG.get("replace_preexisting", {}).get("except_hosts", [])


STORE_BROKEN = "environment: installer store"


def http_size(url, headers=None):
    """Content-Length of a GET (headers only, body not read), or None when the server doesn't say or can't be reached.
    A 404 raises FileNotFoundError: for the instance's own installer that means the store lost the file."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "fleet-qa-fma-soak", **(headers or {})}),
                                    timeout=60) as r:
            n = r.headers.get("Content-Length")
            return int(n) if n is not None else None
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise FileNotFoundError(url)
        return None
    except Exception:
        return None


def stored_sha256(tid):
    """SHA-256 of the installer Fleet serves for the title, or None if the download fails (Cloudflare 502s on big ones)."""
    import hashlib
    h = hashlib.sha256()
    try:
        req = urllib.request.Request(f"{BASE}/software/titles/{tid}/package?alt=media&fleet_id={FID}",
                                     headers={"Authorization": "Bearer " + TOKEN, "User-Agent": "fleet-qa-fma-soak"})
        with urllib.request.urlopen(req, timeout=1800) as r:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def store_problem(tid, installer_url):
    """Why the installer the instance serves for title tid is broken, or None (fine, or can't tell: the cycle runs).
    On qa.fleetdm.com's filesystem store a full disk left empty or truncated files that every install then failed
    on (#57132, 2026-11-06): ~700 false failures in a day. Fleet's Content-Length is the stored file's size and
    comes back in a second, so: 0 bytes is broken; smaller than the vendor's file is checked by hash against the
    title's (computed from the full download at add time), since a vendor can also ship a smaller file at the same
    URL; larger, the same, or a vendor that doesn't say is taken as fine."""
    try:
        stored = http_size(f"{BASE}/software/titles/{tid}/package?alt=media&fleet_id={FID}", {"Authorization": "Bearer " + TOKEN})
    except FileNotFoundError:
        # fleetd gets the same 404 ("Resource Not Found") and reports "Software installer download failed" (2026-11-07)
        return "the instance answers 404 for this title's installer: the store has no file for it"
    if stored == 0:
        return "the instance serves this title's installer as 0 bytes"
    try:
        vendor = http_size(installer_url) if stored else None
    except FileNotFoundError:
        vendor = None
    if not stored or not vendor or stored >= vendor:
        return None
    st, d = api("GET", f"/software/titles/{tid}?fleet_id={FID}")
    want = (((d.get("software_title") or {}).get("software_package") or {}).get("hash_sha256") or "") if st == 200 else ""
    got = stored_sha256(tid) if want else None
    if got and got != want:
        return f"the instance serves {stored} bytes of the vendor's {vendor} and the SHA-256 doesn't match the title's"
    return None


def low_disk(host):
    """A reason to skip the cycle when the host is below disk.min_gb free (Fleet's host details, like disk.py), else None.
    631 froze for 2.5 h on 2026-11-08 when Topaz Gigapixel AI (a 396 MB pkg that installs 13 GB) filled its disk;
    an install on a nearly full host fails for the host's sake, not the app's, and can take the host down."""
    code, d = api("GET", f"/hosts/{host}")
    h = (d.get("host") or {}) if code == 200 else {}
    free, total = h.get("gigs_disk_space_available"), h.get("gigs_total_disk_space")
    if not total:  # not reported yet: Fleet shows 0 free until the host's details come in, which skipped every pool cycle 2026-11-08/09
        free = None
    floor = CFG.get("disk", {}).get("min_gb", 5)
    if free is None or free >= floor:
        return None
    return f"host low on disk ({free} GB free of {total}, below disk.min_gb {floor})"


def cycle(slug, host):
    state = load_state(host)
    man = catalog_manifest(slug)
    v = man["versions"][0]
    exists_q = v["queries"]["exists"]
    rec = {"slug": slug, "host": host, "build": build(), "started": datetime.datetime.now().isoformat(timespec="seconds"),
           "catalog_version": v["version"], "catalog_id": catalog_id(v), "findings": [],
           "host_at_start": start_watch(host)}
    if os.environ.get("FMA_SOAK_POOL_SLOT"):  # on every record, the first run of a retry pair too
        rec["pool_slot"] = int(os.environ["FMA_SOAK_POOL_SLOT"])
    if CFG.get("host_variety", {}).get(str(host)):
        rec["host_variety"] = CFG["host_variety"][str(host)]
    def find(shape, msg):
        rec["findings"].append({"shape": shape, "msg": msg})

    if f"{slug}@{host}" in QUARANTINE:
        rec["outcome"] = f"skipped: quarantined on this host ({QUARANTINE[f'{slug}@{host}']})"
        return finish(rec)
    low = low_disk(host)
    if low:
        rec["outcome"] = f"skipped: {low}"
        return finish(rec)
    try:
        tid, added = ensure_title(slug, state, host)
    except AddEnvironment as e:
        rec["outcome"] = str(e)
        return finish(rec)
    except RuntimeError as e:
        # adding the FMA to the fleet failed (e.g. #55360's 500): a result in its own right, not a crash
        find("add", str(e))
        rec["outcome"] = "findings"
        return finish(rec)
    rec.update(title_id=tid, title_added_by_harness=added)
    bad = store_problem(tid, v.get("installer_url"))
    if bad:
        rec["outcome"] = f"{STORE_BROKEN}: {bad}"
        return finish(rec)
    if slug in busy_slugs():
        rec["outcome"] = "skipped: held by the patch-when-closed scenario"
        return finish(rec)
    presence_q, per_user_q = exists_q, None  # presence_q narrows to the machine-wide copy in coexist mode
    pre = present(host, exists_q)
    rec["present_before"] = pre
    key = f"{slug}@{host}"
    if pre and key not in state["harness_installed"]:
        if not replaces_preexisting(slug, host):
            rec["outcome"] = "skipped: app already on host and not installed by the harness"
            return finish(rec)
        # a copy that was on the host before the soak blocks this app's test and takes disk (631 ran out on
        # 2026-11-05): remove it with the FMA's own uninstall, as an admin would, then test the FMA normally
        if restores_preexisting(host):
            rec["restore_after"] = True  # set first, so every way out of the cycle puts it back (finish)
        uninstall(host, tid, rec, "preexisting_uninstall")
        pre = present(host, exists_q)
        rec["preexisting_removed"] = pre is False
        if pre is not False and slug.endswith("/windows"):
            # Windows 11 ships OneDrive per user (HKEY_USERS); the FMA installs machine-wide and its uninstall only
            # looks under HKLM, so the built-in copy can't be removed and the app never cycled (34 skips on 859,
            # 2026-11-19/20). That is also every customer's starting point: test the machine-wide copy next to it.
            mq, uq = scope_query(exists_q, "HKEY_LOCAL_MACHINE"), scope_query(exists_q, "HKEY_USERS")
            if mq and uq and present(host, mq) is False and present(host, uq) is True:
                rec["coexist_per_user"] = True
                rec.pop("restore_after", None)  # nothing was removed, nothing to put back
                presence_q, per_user_q, pre = mq, uq, False
        if pre is not False:
            rec["outcome"] = ("skipped: the copy already on the host is still there after its uninstall "
                              f"({rec.get('preexisting_uninstall_status')})")
            return finish(rec)
    if pre is None:
        rec["outcome"] = "skipped: host didn't answer the presence query"
        return finish(rec)
    plat = slug.split("/")[1]
    if pre is False and not rec.get("coexist_per_user"):  # the per-user copy is listed, rightly
        # #51299: Fleet listed the Fleet Desktop FMA as installed (with fleetd's version) on a host that didn't have
        # it. Inventory lags an uninstall until the next refetch, so a listing gets one refetch before it counts.
        listed = lambda: [iv.get("version") for iv in (host_sw(host, tid) or {}).get("installed_versions") or []]
        rec["listed_before_install"] = listed()
        if rec["listed_before_install"]:
            api("POST", f"/hosts/{host}/refetch")
            time.sleep(300)
            rec["listed_before_install"] = listed()
            if rec["listed_before_install"] and present(host, presence_q) is False:
                named = programs_named(host, (host_sw(host, tid) or {}).get("name") or "") if plat == "windows" else None
                if named:  # the app's own leftover entry, not another app's (Omnissa's publisher-less bundle key)
                    find("S3", f"before it was installed, Fleet lists it as installed {rec['listed_before_install']}: "
                               f"Add or Remove Programs has an entry with its name that the exists query doesn't "
                               f"match ({describe_named(named)})")
                else:
                    find("S3", f"before it was installed, Fleet lists it as installed {rec['listed_before_install']}: another "
                               f"app's inventory matches this title (#51299 shape)")
    if slug.startswith("fleet-desktop/"):
        rec["fleetd_desktop_before"] = fleetd_desktop_running(host, plat)

    if not queue_idle(host):
        rec["outcome"] = f"skipped: the host's queue was still busy after {STEP_TIMEOUT // 60} min; nothing queued"
        return finish(rec)

    rec["console_admin"] = console_admin(host, plat)
    import leftovers  # phase 2: what the uninstall leaves behind (three read-only live-query snapshots)
    leftovers.start(host, plat, rec)
    for rnd in ("first", "second"):
        # recorded before the request, so a crash mid-cycle never leaves an untracked app on the host
        state["harness_installed"][key] = True; save_state(state, host)
        via = "self_service" if rnd == "second" and self_service_due(slug) else "admin"
        s = install(host, tid, rec, f"{rnd}_install", via=via)
        if via == "self_service" and rec.get(f"{rnd}_install_error"):
            find("install", f"{rnd} install through self-service: request refused "
                            f"({rec[f'{rnd}_install_request']}: {rec[f'{rnd}_install_error']})")
        p = present(host, presence_q)
        status = rec.get(f"{rnd}_install_status")
        if status == "installed" and p is False:
            # per-user installers (Figma) can register the app shortly after they exit; recheck before flagging
            time.sleep(120)
            p = present(host, presence_q)
            rec[f"{rnd}_present_needed_grace"] = p is True
        rec[f"{rnd}_present_after_install"] = p
        if rnd == "first" and status == "installed" and p:
            leftovers.after_install(host, plat, rec)
        if status == "installed" and p is False:
            find("S3", f"{rnd} install: Fleet says installed but the app isn't on the host")
        if status == "failed_install" and p is True:
            find("S3", f"{rnd} install: Fleet says failed but the app is on the host")
        if status not in ("installed",):
            find("install", f"{rnd} install ended as {status}")
        if status == "installed" and rec.get(f"{rnd}_install_error_markers"):
            find("S3", f"{rnd} install: Fleet says installed but the output shows errors: {rec[f'{rnd}_install_error_markers']}")
        if rnd == "first" and status == "installed":
            api("POST", f"/hosts/{host}/refetch")
            inv, t0 = None, time.time()
            while time.time() - t0 < 900 and not inv:
                time.sleep(30)
                sw = host_sw(host, tid) or {}
                inv = [iv.get("version") for iv in sw.get("installed_versions") or []]
            rec["inventory_versions"] = inv
            pkg_ver = ((host_sw(host, tid) or {}).get("software_package") or {}).get("version")
            rec["package_version"] = pkg_ver
            rec["context_after_install"] = context(host, exists_q)
            context_findings(rec["context_after_install"], find, "first install", slug)
            if plat == "darwin":
                arch_findings(host, rec["context_after_install"], slug, rec, find)
            if rec.get("fleetd_desktop_before") and fleetd_desktop_running(host, plat) is False:
                find("S2", "fleetd's own Fleet Desktop stopped running after installing the Fleet Desktop FMA")
            # the patch policy Fleet generates evaluates the manifest's `patched` query; on a host that just got
            # the current version it must return a row (#51377: OneDrive's never could)
            patched_q = v["queries"].get("patched", "")
            if patched_q and pkg_ver and pkg_ver != v["version"]:
                patched_q = patched_q.replace(f"'{v['version']}'", f"'{pkg_ver}'")
            if patched_q:
                rec["patched_query_passes"] = present(host, patched_q)
                if rec["patched_query_passes"] is False:
                    find("S1", f"patched query fails right after installing {pkg_ver}: the patch policy would flag an up-to-date host"
                               + (" (an older per-user copy is also on the host, #48248 shape)" if per_user_q else ""))
            if not inv:
                find("S1", "inventory never reported the app after install + refetch")
            elif pkg_ver and all(vcmp(x, pkg_ver) < 0 for x in inv):
                if rec.get("patched_query_passes") is True:
                    # the patch query reads another field (e.g. bundle_version) and is fine; only what Fleet shows differs
                    find("S1", f"inventory shows {inv} after installing {pkg_ver}; the patch query passes, so only the "
                               f"version Fleet displays is behind")
                else:
                    find("S1", f"inventory {inv} is lower than the installed package {pkg_ver} (#51377 shape: the patch policy can't pass)")
        import running  # S6: install again while the app is open
        if rnd == "second" and status == "installed" and p and running.in_cycle(slug):
            running.reinstall_open(host, tid, rec, find, slug.split("/")[1],
                                   rec.get("context_after_install") or context(host, exists_q))
            if plat == "windows":  # #51138: errors the app logs on first launch after a Fleet (SYSTEM) install
                ev = app_event_errors(host, (host_sw(host, tid) or {}).get("name") or "", rec["started"])
                rec["event_log_errors"] = ev
                if ev:
                    find("S2", f"the Application event log has errors naming the app after Fleet installed and opened it: {ev[0]}")
        uninstall(host, tid, rec, f"{rnd}_uninstall")
        import restarts  # a restart the uninstall left pending: restart now, before the next install (Google Drive)
        restarts.after_uninstall(host, plat, rec, f"{rnd}_uninstall")
        p = present(host, presence_q)
        rec[f"{rnd}_present_after_uninstall"] = p
        ustatus = rec.get(f"{rnd}_uninstall_status")
        if p is True:
            find("S3" if ustatus not in ("failed_uninstall",) else "uninstall", f"{rnd} uninstall: app still on host (status {ustatus})")
        elif p is False:  # None: the host didn't answer, so keep it for cleanup_leftovers
            state["harness_installed"].pop(key, None); save_state(state, host)
    if plat == "windows" and rec.get("second_present_after_uninstall") is False and not rec.get("coexist_per_user"):
        named_after_uninstall(host, (host_sw(host, tid) or {}).get("name"), rec, find)
    leftovers.finish(host, plat, rec, find, app_gone=rec.get("second_present_after_uninstall") is False)
    if rec.get("fleetd_desktop_before") and fleetd_desktop_running(host, plat) is False:
        find("S2", "fleetd's own Fleet Desktop isn't running after uninstalling the Fleet Desktop FMA")
    if per_user_q:
        rec["per_user_copy_after"] = present(host, per_user_q)
        if rec["per_user_copy_after"] is False:
            find("uninstall", "the FMA's uninstall also removed the per-user copy that was on the host before the cycle")
    unknown = [k for k, v in rec.items() if k.endswith(("_present_after_install", "_present_after_uninstall")) and v is None]
    if unknown:
        find("harness", f"presence unknown after {', '.join(unknown)} (host didn't answer the live query)")
    rec["presence_query_errors"] = PRESENCE_ERRORS[:]
    rec["outcome"] = "pass" if not rec["findings"] else "findings"
    known = CFG.get("known_environment", {}).get(f"{slug}@{host}")
    restart = restart_needed(rec) if plat == "windows" else None
    if restart:
        rec["needs_restart"] = restart  # sample.py restarts the host and reruns the app (restarts.py)
    if known and rec["findings"]:
        rec["outcome"], rec["known_environment"] = "environment (known)", known
    elif restart and rec["findings"] and all(f["shape"] in ("install", "uninstall", "S3") for f in rec["findings"]):
        rec["outcome"] = f"environment: host needs a restart ({restart})"
    return finish(rec)


# an installer saying the host must restart: 3010/1641 = done but a restart is pending, 1610 = blocked by a pending
# restart (Google Drive's own message says "restart the host, then install again", #57390 / #57488)
RESTART_MARK = re.compile(r"exit code: (1610|1641|3010)\b|waiting on a restart|restart the host", re.I)


EVENTS = r'''
$name = "__NAME__"
Get-WinEvent -FilterHashtable @{LogName = "Application"; Level = 2; StartTime = (Get-Date).AddMinutes(-__MIN__)} -MaxEvents 300 -ErrorAction SilentlyContinue |
  Where-Object { $_.ProviderName -notmatch "__SKIP__" -and (($_.ProviderName + " " + $_.Message) -match [regex]::Escape($name)) } |
  Select-Object -First 5 | ForEach-Object { "EV $($_.Id) $($_.ProviderName): " + (($_.Message -replace "\s+", " ") + "").Substring(0, [Math]::Min(220, ($_.Message -replace "\s+", " ").Length)) }
'''


def app_event_errors(host, name, since):
    """Error-level Application events since the cycle started whose provider or message names the app (its first
    word of 4+ letters: "Firefox" for "Firefox Developer Edition"). Fleet's and osquery's own events are skipped,
    and so are config event_log.skip_providers (MsiInstaller logs the soak's own failed installs)."""
    word = next((w for w in re.findall(r"[A-Za-z][A-Za-z0-9.+-]{3,}", name)), "")
    if not word:
        return []
    mins = int((datetime.datetime.now() - datetime.datetime.fromisoformat(since)).total_seconds() // 60) + 5
    skip = "|".join(["Orbit", "osquery", "Fleet"] + CFG.get("event_log", {}).get("skip_providers", ["MsiInstaller"]))
    r = run_script(host, EVENTS.replace("__NAME__", word.replace('"', "")).replace("__MIN__", str(mins)).replace("__SKIP__", skip), timeout=300)
    return [l.strip()[3:] for l in r.get("output", "").splitlines() if l.startswith("EV ")]


def restart_needed(rec):
    """The first restart marker in the cycle's install/uninstall output, or None."""
    done = set(rec.get("restarted_after") or [])  # restarted in the cycle (restarts.after_uninstall)
    for k in sorted(rec):
        if k.endswith("_output_tail") and not k.startswith("preexisting") and k[:-len("_output_tail")] not in done:
            m = RESTART_MARK.search(str(rec[k]))
            if m:
                return f"{k[:-len('_output_tail')]}: {m.group(0)}"
    return None



def sql_str(v):
    return "'" + str(v).replace("'", "''") + "'"


def context(host, exists_q, tries=4):
    """Task 3.6 context: where the app landed and with what ownership. Uses the app's own exists query with
    different columns, so it finds exactly what Fleet's detection finds. Returns a dict, or None if unknown."""
    q = exists_q.strip()
    if q.startswith("SELECT 1 FROM apps"):
        q = q.replace("SELECT 1 FROM apps", "SELECT path, bundle_executable, bundle_identifier, bundle_short_version FROM apps", 1)
        for i in range(tries):
            st, d = api("POST", f"/hosts/{host}/query", {"query": q}, timeout=180)
            rows = [r for r in d.get("rows") or [] if r.get("path", "").startswith("/Applications")] or d.get("rows") or []
            if st == 200 and not d.get("error") and rows:
                app = rows[0]["path"]
                exe = f"{app}/Contents/MacOS/{rows[0]['bundle_executable']}"
                st2, d2 = api("POST", f"/hosts/{host}/query",
                              {"query": "SELECT path, uid, gid, mode FROM file WHERE path IN (%s, %s);" % (sql_str(app), sql_str(exe))}, timeout=180)
                files = {r["path"]: f"{r['uid']}:{r['gid']} {r['mode']}" for r in d2.get("rows") or []}
                return {"path": app, "bundle": files.get(app), "executable": files.get(exe), "exe": exe,
                        "bundle_id": rows[0].get("bundle_identifier"),
                        "versions": sorted({r.get("bundle_short_version") or "" for r in rows})}
            time.sleep(20)
        return None
    if q.startswith("SELECT 1 FROM programs"):
        q = q.replace("SELECT 1 FROM programs", "SELECT name, version, install_location FROM programs", 1)
        for i in range(tries):
            st, d = api("POST", f"/hosts/{host}/query", {"query": q}, timeout=180)
            if st == 200 and not d.get("error") and d.get("rows"):
                return {"install_locations": sorted({r.get("install_location") or "" for r in d["rows"]}),
                        "names": sorted({r.get("name") or "" for r in d["rows"]}),
                        "versions": sorted({r.get("version") or "" for r in d["rows"]})}
            time.sleep(20)
    return None


# phase 3: is the console user an admin? Every check that acts "as the signed-in user" (running.py opens the app as
# the console user; context_findings' SYSTEM-profile check) means something different on a standard account, which
# is what most customer fleets have. Recorded, never a finding by itself; the username isn't saved.
CONSOLE_ADMIN_Q = {
    "darwin": "SELECT EXISTS(SELECT 1 FROM user_groups ug JOIN groups g ON g.gid = ug.gid WHERE ug.uid = u.uid "
              "AND g.groupname = 'admin') AS admin FROM users u WHERE u.username = "
              "(SELECT user FROM logged_in_users WHERE tty = 'console' LIMIT 1);",
    "windows": "SELECT EXISTS(SELECT 1 FROM users u JOIN user_groups ug ON ug.uid = u.uid WHERE u.uuid = l.sid "
               "AND ug.gid = 544) AS admin FROM logged_in_users l WHERE l.type = 'active' LIMIT 1;",
}


def console_admin(host, plat):
    """True / False for the signed-in console user, None when nobody is signed in or the host didn't answer."""
    q = CONSOLE_ADMIN_Q.get(plat)
    if not q:
        return None
    st, d = api("POST", f"/hosts/{host}/query", {"query": q}, timeout=180)
    rows = d.get("rows") or [] if st == 200 and not d.get("error") else []
    return rows[0].get("admin") == "1" if rows else None


def context_findings(ctx, find, label, slug=None):
    if not ctx:
        return
    # per-app expectations (config perm_expectations), e.g. Firefox's updater needs root:admin + group-writable
    # (#55093: Fleet-installed Firefox ended up root:admin rwxr-xr-x and looped on its helper-tool prompt)
    want = CFG.get("perm_expectations", {}).get(slug or "")
    if want and ctx.get("executable"):
        owner, mode = ctx["executable"].split()
        if want.get("owner") and owner != want["owner"]:
            find("S2", f"{label}: executable owner {owner}, expected {want['owner']} ({want.get('why', '')})")
        need = int(want.get("mode_bits", "0"), 8)
        if need and int(mode, 8) & need != need:
            find("S2", f"{label}: executable mode {mode}, needs at least {want['mode_bits']} ({want.get('why', '')})")
    for loc in ctx.get("install_locations", []):
        if "systemprofile" in loc.lower():
            find("S2", f"{label}: installed into the SYSTEM profile ({loc}), not the signed-in user's (#50857)")
    exe = ctx.get("executable")
    if exe:
        mode = int(exe.split()[-1], 8)
        if not mode & 0o001:
            find("S2", f"{label}: app executable isn't runnable by all users ({exe})")


SCRIPT_FIELDS = ("install_script", "uninstall_script", "post_install_script", "pre_install_query")


def patch_pkg(tid, fields, encode_scripts=False):
    """PATCH the title's package (multipart, like the UI): {"version": ...} pins, {"self_service": "true"} etc.
    encode_scripts: send script fields base64-encoded with X-Fleet-Scripts-Encoded, as the UI does. Cloudflare's WAF
    in front of qa.fleetdm.com blocks a plain "${env:INSTALLER_PATH}" (every Windows install script) with a 403."""
    import base64 as _b64, uuid as _uuid
    b = _uuid.uuid4().hex
    headers = {"Authorization": "Bearer " + TOKEN, "User-Agent": "fleet-qa-fma-soak",
               "Content-Type": "multipart/form-data; boundary=" + b}
    if encode_scripts:
        fields = {k: _b64.b64encode(v.encode()).decode() if k in SCRIPT_FIELDS else v for k, v in fields.items()}
        headers["X-Fleet-Scripts-Encoded"] = "base64"
    parts = {"fleet_id": FID, **fields}
    body = ("".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in parts.items())
            + f"--{b}--\r\n").encode()
    req = urllib.request.Request(f"{BASE}/software/titles/{tid}/package", method="PATCH", data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def pin(tid, version):
    """Versions action: pin the title to a cached version ("" = Latest)."""
    return patch_pkg(tid, {"version": version})


def pin_older(tid, version, slug, host):
    """Pin for a test, writing it in the host's state first. If setting Latest afterwards fails (a 502 on 2026-11-13
    left docker/windows, 8x8-work/windows and both Postmans pinned for two weeks, so every later run installed the
    old package and the update path skipped them as pinned 'by someone else'), the next run on the host undoes it."""
    s = load_state(host)
    s.setdefault("harness_pins", {})[str(tid)] = {"slug": slug, "version": version,
                                                  "at": datetime.datetime.now().isoformat(timespec="seconds")}
    save_state(s, host)
    return pin(tid, version)


def restore_latest(tid, host, tries=5):
    """Set Latest and check it took (the title has an active version and no pinned_version), with backoff.
    Returns (statuses, package). The pin leaves the host's state only once it's gone."""
    statuses, pkg = [], {}
    for i in range(tries):
        statuses.append(pin(tid, ""))
        pkg = title_pkg(tid)
        if statuses[-1] < 300 and pkg.get("version") and not pkg.get("pinned_version"):
            s = load_state(host)
            if s.get("harness_pins", {}).pop(str(tid), None):
                save_state(s, host)
            break
        if i < tries - 1:
            time.sleep(30 * (i + 1))
    return statuses, pkg


def release_harness_pins(host):
    """Undo pins an earlier run on this host left behind. Only titles in the host's harness_pins: ones it pinned itself."""
    for tid, e in list(load_state(host).get("harness_pins", {}).items()):
        statuses, pkg = restore_latest(int(tid), host)
        ok = "cleared" if not pkg.get("pinned_version") and pkg.get("version") else "STILL PINNED"
        print(f"{e['slug']}: harness pin to {e['version']} from {e['at']} {ok} (Latest -> {statuses}, active {pkg.get('version')})")


def title_pkg(tid):
    return api("GET", f"/software/titles/{tid}?fleet_id={FID}")[1].get("software_title", {}).get("software_package") or {}


def settle(host, h, was_offline):
    """A VM that just (re)started comes back in stages: boot, auto-login, fleetd and osquery catching up, then whatever
    was queued while it was down. Don't start new work until it has been up loop.settle_minutes, by its own uptime.
    That takes a live query (slow while the host is busy), so only ask after this wait saw the host offline or when
    Fleet reports a restart in the last 70 min (last_restarted_at moves on the hourly detail refresh). If the live
    query fails, don't wait."""
    need = CFG.get("loop", {}).get("settle_minutes", 10) * 60
    r = utc(h.get("last_restarted_at"))
    recent = r and (datetime.datetime.now(datetime.timezone.utc) - r).total_seconds() < need + 3600
    if not (was_offline or recent):
        return
    st, d = api("POST", f"/hosts/{host}/query", {"query": "SELECT total_seconds FROM uptime;"}, timeout=120)
    rows = d.get("rows") or [] if st == 200 else []
    up = int(rows[0]["total_seconds"]) if rows and str(rows[0].get("total_seconds", "")).isdigit() else None
    if up is not None and up < need:
        print(f"host {host} has been up {up // 60} min: waiting {(need - up) // 60 + 1} min for it to settle")
        time.sleep(need - up)


def wait_online(host, minutes=None):
    """True once Fleet shows the host online, waiting up to loop.online_wait_minutes. Work queued for an offline host
    runs whenever it comes back, outside any cycle's tracking, so passes and samples check this first."""
    minutes = CFG.get("loop", {}).get("online_wait_minutes", 30) if minutes is None else minutes
    end = time.time() + minutes * 60
    was_offline = False
    while True:
        st, d = api("GET", f"/hosts/{host}")
        h = d.get("host") or {}
        if h.get("status") == "online":
            settle(host, h, was_offline)
            return True
        was_offline = True
        if time.time() >= end:
            print(f"host {host} is {h.get('status') or st} (last seen {h.get('seen_time')}) after waiting {minutes} min")
            return False
        time.sleep(60)


def answers_live_query(host, minutes=10):
    """True once the host answers a live query, waiting up to `minutes`. A pool runner shows online within a minute
    of enrolling but doesn't answer live queries yet, so its first cycles skipped as "didn't answer the presence
    query" (druva-insync@govcloud, icon-composer, affinity-designer@1 at the start of both runs on 2026-11-09)."""
    end = time.time() + minutes * 60
    while True:
        st, d = api("POST", f"/hosts/{host}/query", {"query": "SELECT 1;"}, timeout=120)
        if st == 200 and not d.get("error"):
            return True
        if time.time() >= end:
            print(f"host {host} still doesn't answer live queries after {minutes} min ({st} {d.get('error') or d.get('message')})")
            return False
        time.sleep(30)


def cancel_stale_queue(host):
    """Pass start: cancel installs, uninstalls and scripts the harness user queued on this host in an earlier run that
    was cancelled or crashed. Left in Fleet's queue they run later with nobody watching (2026-11-01: three Dialpad
    installs ran on 636 after the workflow was disabled, about an hour each) and delay this pass's own steps. Only the
    harness user's activities, never a person's; an activity the host already started can't be cancelled and is left.
    An app held by the patch-when-closed scenario keeps its queue (its policy installs are expected)."""
    st, me = api("GET", "/me", tries=2)
    uid = (me.get("user") or {}).get("id") if st == 200 else None
    if not uid:
        return []
    held = set()
    for plat in ("darwin", "windows"):
        try:
            act = json.load(open(patch_closed_path(plat))).get("active")
        except (OSError, ValueError):
            act = None
        if act:
            held.add(act.get("title_id"))
    out = []
    for a in upcoming(host) or []:
        d = a.get("details") or {}
        if a.get("actor_id") != uid or d.get("software_title_id") in held:
            continue
        cst, _ = api("DELETE", f"/hosts/{host}/activities/upcoming/{a['uuid']}", tries=2)
        out.append({"type": a.get("type"), "title": d.get("software_title"), "status": cst})
    if out:
        print(f"host {host}: cancelled {len(out)} activities an earlier run left queued: {out}")
    return out


def cleanup_leftovers(host):
    """Uninstall apps still marked harness-installed, left by an interrupted cycle (restart, crash, sleep, a stopped
    sample). Fleet's own status counts as well as the catalog's exists query, which never matches for #56971-class
    apps. Watcher residents are kept. A title the harness added is removed once its app is gone."""
    import sample as S
    cancel_stale_queue(host)
    state = load_state(host)
    residents = {x for xs in CFG.get("watcher", {}).get("residents", {}).values() for x in xs}
    out = []
    for key in list(state["harness_installed"]):
        slug = key.rsplit("@", 1)[0]
        if slug in residents or slug in busy_slugs():
            continue
        rec = {"slug": slug, "host": host}
        try:
            tid, _ = ensure_title(slug, state, host)
        except RuntimeError as e:
            out.append((slug, f"kept: title unavailable ({e})"))
            continue
        exists_q = catalog_manifest(slug)["versions"][0]["queries"]["exists"]
        sw = host_sw(host, tid) or {}
        on_host = present(host, exists_q) or bool(sw.get("installed_versions")) or sw.get("status") == "installed"
        if on_host:
            uninstall(host, tid, rec, "cleanup")
            # not installed_versions: inventory only drops the app at the host's next refetch, so right after a
            # successful uninstall (status cleared to None) it still lists it
            sw = host_sw(host, tid) or {}
            on_host = present(host, exists_q) or sw.get("status") == "failed_uninstall"
        if on_host:
            out.append((slug, f"still on the host after uninstall (status {rec.get('cleanup_status')}, exit {rec.get('cleanup_exit_code')})"))
            continue
        state = load_state(host)
        state["harness_installed"].pop(key, None)
        save_state(state, host)
        out.append((slug, "removed; title " + S.remove_if_added(slug, host, {})))
    for slug, what in out:
        print(f"cleanup {slug} on {host}: {what}")
    return out


def version_key(v):
    return [int(p) for p in re.findall(r"\d+", v)]


def priority_tier(slug):
    """The config priority tier this app is in, or None."""
    return next((t["name"] for t in CFG.get("priority", {}).get("tiers", []) if slug in t.get("apps", [])), None)


def update_host(plat, slug):
    """Where this title's update path runs: the primary, unless the primary is a known environment problem for it
    (x64-only installers on the Windows ARM VM); a priority app then moves to the first other soak host that can run
    it, anything else isn't run. None = nowhere."""
    known = CFG.get("known_environment", {})
    able = [h for h in CFG["hosts"][plat] if f"{slug}@{h}" not in known]
    if not able:
        return None
    if able[0] == CFG["hosts"][plat][0] or priority_tier(slug):
        return able[0]
    return None


def update_runs(plat):
    """(slug, host) -> the newest update-path record on this platform that really ran (not a skip or harness error)."""
    out = {}
    for p in glob.glob(os.path.join(WS, "results", "soak", "*", "*.json")):
        try:
            r = json.load(open(p))
        except (ValueError, OSError):
            continue
        if r.get("kind") != "update_path" or not str(r.get("slug", "")).endswith("/" + plat):
            continue
        if str(r.get("outcome", "")).startswith(("skipped", "error")):
            continue
        k = (r["slug"], r.get("host"))
        if r.get("started", "") > out.get(k, {}).get("started", ""):
            out[k] = r
    return out


def update_due(slug, newest, last, cur_build, now=None):
    """Why the update path should run now, or None. `last` is the newest real run on this host (update_runs).
    A priority app runs when the newest cached version isn't the one its last run upgraded to (a new release), when
    qa moved to another Fleet build (tiers in priority.update.new_build_tiers), and at least every
    priority.update.every_days; repeating the same old -> new on the same build tells nothing new. Any other title
    in the fleet (canaries, residents) runs once a day and on a new build, as before."""
    now = now or datetime.datetime.now()
    if not last:
        return "never run on this host"
    age = (now - datetime.datetime.fromisoformat(last["started"])).total_seconds() / 3600
    tier = priority_tier(slug)
    if tier is None:
        if last.get("build") != cur_build:
            return f"new Fleet build {cur_build}"
        return f"last run {age:.0f} h ago" if age >= 20 else None
    u = CFG.get("priority", {}).get("update", {})
    tested = (last.get("cached_versions") or [None])[-1]
    if tested != newest:
        return f"new version {newest} (last run upgraded to {tested})"
    if tier in u.get("new_build_tiers", []) and last.get("build") != cur_build:
        return f"new Fleet build {cur_build}"
    if age >= u.get("every_days", 7) * 24:
        return f"weekly: last run {age / 24:.0f} days ago"
    return None


def update_path(slug, host):
    """Task 3.7: install the previous cached version, then upgrade over it to the newest.
    Needs 2+ cached versions; otherwise recorded as skipped (not passed). Always restores Latest."""
    state = load_state(host)
    v = catalog_manifest(slug)["versions"][0]
    rec = {"slug": slug, "host": host, "build": build(), "kind": "update_path", "catalog_id": catalog_id(v),
           "started": datetime.datetime.now().isoformat(timespec="seconds"), "findings": [], "host_at_start": start_watch(host)}
    if os.environ.get("FMA_SOAK_POOL_SLOT"):
        rec["pool_slot"] = int(os.environ["FMA_SOAK_POOL_SLOT"])
    find = lambda shape, msg: rec["findings"].append({"shape": shape, "msg": msg})
    try:
        tid, _ = ensure_title(slug, state, host)
    except RuntimeError as e:
        find("add", str(e))
        rec["outcome"] = "findings"
        return finish(rec)
    if str(tid) in state.get("harness_pins", {}):
        rec["stale_harness_pin"] = state["harness_pins"][str(tid)]
        rec["stale_pin_latest_statuses"] = restore_latest(tid, host)[0]
        state = load_state(host)
    pkg = title_pkg(tid)
    cached = sorted({x["version"] for x in pkg.get("fleet_maintained_versions") or []},
                    key=lambda s: [int(p) for p in re.findall(r"\d+", s)])
    rec.update(title_id=tid, cached_versions=cached, active_before=pkg.get("version"))
    if len(cached) < 2:
        rec["outcome"] = "skipped: one version"
        return finish(rec)
    newest, older = cached[-1], cached[-2]
    if pkg.get("version") != newest:
        rec["outcome"] = ("skipped: the harness's own pin couldn't be cleared; the next run tries again"
                          if str(tid) in state.get("harness_pins", {}) else
                          "skipped: title is pinned to an older version by someone else; not touching it")
        return finish(rec)
    exists_q, patched_q = v["queries"]["exists"], v["queries"].get("patched", "").replace(f"'{v['version']}'", f"'{newest}'")
    if present(host, exists_q):
        rec["outcome"] = "skipped: app already on host"
        return finish(rec)
    if not queue_idle(host):
        rec["outcome"] = f"skipped: the host's queue was still busy after {STEP_TIMEOUT // 60} min; nothing queued"
        return finish(rec)
    key = f"{slug}@{host}"
    try:
        rec["self_service_before_pin"] = title_pkg(tid).get("self_service")
        rec["pin_older_status"] = pin_older(tid, older, slug, host)
        after_pin = title_pkg(tid)
        rec["active_after_pin"], rec["self_service_after_pin"] = after_pin.get("version"), after_pin.get("self_service")
        if rec["self_service_after_pin"] != rec["self_service_before_pin"]:
            find("S4", f"self-service changed by pinning (#59238): {rec['self_service_before_pin']} -> {rec['self_service_after_pin']}")
        if rec["active_after_pin"] != older:
            find("S4", f"pinning {older} left {rec['active_after_pin']} active")
        state = load_state(host)  # pin_older saved harness_pins; don't write over it with the copy from before
        state["harness_installed"][key] = True; save_state(state, host)
        install(host, tid, rec, "old_install")
        rec["old_patched_query_passes"] = present(host, patched_q) if patched_q else None
        rec["context_old"] = context(host, exists_q)
        context_findings(rec["context_old"], find, f"install of {older}", slug)
        # the pin is only real if the host ends up with that version (#56873: hashless rows can hold newer bytes)
        got = (rec["context_old"] or {}).get("versions") or []
        if got and not any(same_version(g, older) for g in got):
            find("S4", f"pinned {older}, but the host has {got} after installing it (#56873 shape)")
        if rec["old_patched_query_passes"] is True:
            find("S1", f"patched query passes with {older} installed: the patch policy can't see this host is outdated")
    finally:
        statuses, after_unpin = restore_latest(tid, host)
        rec["pin_latest_status"], rec["pin_latest_statuses"] = statuses[-1], statuses
        state = load_state(host)
        rec["active_after_unpin"], rec["self_service_after_unpin"] = after_unpin.get("version"), after_unpin.get("self_service")
        if rec.get("self_service_before_pin") is not None and rec["self_service_after_unpin"] != rec["self_service_before_pin"]:
            find("S4", f"self-service changed by setting Latest (#59238): {rec['self_service_before_pin']} -> {rec['self_service_after_unpin']}")
    if rec["active_after_unpin"] != newest:
        find("S4", f"setting Latest left {rec['active_after_unpin']} active, expected {newest}")
    if rec.get("old_install_status") != "installed":
        # without the older version on the host, the upgrade would be a fresh install of the latest: no update path
        find("install", f"install of {older} ended as {rec.get('old_install_status')}; upgrade not tested")
        uninstall(host, tid, rec, "cleanup_uninstall")
        if present(host, exists_q) is False:
            state["harness_installed"].pop(key, None); save_state(state, host)
        rec["outcome"] = "findings"
        return finish(rec)
    # S6 (running.py): on alternate days per app the older version is open during the upgrade, on the others it isn't
    import running
    plat = slug.split("/")[1]
    t = running.target(plat, rec.get("context_old")) if rec.get("old_install_status") == "installed" else None
    mode, before = (running.mode_for(slug) if t else "off"), set()
    if mode == "open":
        if running.open_app(host, t, rec, "upgrade_before"):
            before = set(rec["upgrade_before_open"]["pids"])
        else:
            running.close_app(host, t, rec, "upgrade_before")
            mode = "open failed"
    elif mode == "closed":
        running.find_exe(host, t)
    rec["app_during_upgrade"] = mode
    install(host, tid, rec, "upgrade_install")
    if mode in ("open", "closed"):
        after = running.processes(host, t)
        rec["upgrade_processes_after"] = after
        if mode == "open":
            running.judge_open(rec, find, t, "upgrade", f"upgrade to {newest} with the app open", before, after,
                               rec.get("upgrade_install_status"), rec.get("upgrade_install_app_lines", []))
        else:
            running.judge_closed(rec, find, "upgrade", f"upgrade to {newest}", after)
    rec["upgrade_patched_query_passes"] = present(host, patched_q) if patched_q else None
    rec["context_upgraded"] = context(host, exists_q)
    context_findings(rec["context_upgraded"], find, f"upgrade to {newest}", slug)
    t2 = running.after_upgrade(plat, rec["context_upgraded"], t)
    if t2 and mode != "off" and rec.get("upgrade_install_status") == "installed":
        running.starts(host, t2, rec, find, "upgrade_after", f"after the upgrade to {newest}", seen_running=mode == "open")
    got = (rec["context_upgraded"] or {}).get("versions") or []
    # only an upgrade that ran can be judged by what's on the host (not_run is reported as an install finding below)
    if got and rec.get("upgrade_install_status") == "installed" and not any(vcmp(g, newest) >= 0 for g in got):
        find("S1", f"upgraded to {newest}, but the host still has {got}")
    co, cu = rec.get("context_old") or {}, rec["context_upgraded"] or {}
    for part in ("bundle", "executable"):
        if co.get(part) and cu.get(part) and co[part] != cu[part]:
            find("S2", f"{part} ownership/mode changed by the upgrade: {co[part]} -> {cu[part]} (#55093 shape)")
    if rec.get("upgrade_install_status") != "installed":
        find("install", f"upgrade over {older} ended as {rec.get('upgrade_install_status')}")
    elif rec["upgrade_patched_query_passes"] is False:
        find("S1", f"after upgrading to {newest} the patched query still fails")
    uninstall(host, tid, rec, "cleanup_uninstall")
    if present(host, exists_q) is False:
        state["harness_installed"].pop(key, None); save_state(state, host)
    else:
        find("uninstall", "app still on host after cleanup uninstall")
    rec["outcome"] = "pass" if not rec["findings"] else "findings"
    return finish(rec)


SHOT = os.path.join(HERE, "tools", "shot.mjs")


# account names seen so far (in paths), plus FMA_SOAK_SCRUB_NAMES (comma-separated, a CI secret): replaced wherever
# they appear, since installers also print them in prose ("Restarting Chrome for user: <name>")
SCRUB_NAMES = {n.strip() for n in os.environ.get("FMA_SOAK_SCRUB_NAMES", "").split(",") if len(n.strip()) >= 3}
_PATH_USER = re.compile(r"(?i)(?:/Users/(?!Shared/)([^/\s\"']+)|C:\\Users\\(?!Public\\)([^\\\r\n\"'<>|]+))")


def scrub(text):
    """Saved output is meant to be publishable (task 4.9): hide local account names in paths and prose.
    Scrub the whole text before cutting it: a tail that starts mid-path ("/jane/Library/...") isn't a path any more."""
    text = text or ""
    SCRUB_NAMES.update(n for m in _PATH_USER.finditer(text) for n in m.groups()
                       if n and len(n) >= 3 and n not in ("<user>", "runner", "Default", "All Users"))
    text = re.sub(r"/Users/(?!Shared/)[^/\s]+", "/Users/<user>", text)
    # a profile folder can have spaces ("C:\\Users\\Jane Doe\\..."): everything up to the next separator
    text = re.sub(r"(?i)(C:\\Users\\)(?!Public\\)[^\\\r\n\"'<>|]+", r"\1<user>", text)
    text = re.sub(r"\buser=[^\s\\'\"]+", "user=<user>", text)   # the #51127 probe's "user=<name>"
    # installer prose: "for user: jane", "for user 'jane'", "Console user: jane (uid 501)", "ownership of X.app to 'jane'"
    text = re.sub(r"(?i)\b((?:for|console) user:? '?)(?!<user>)[A-Za-z0-9._-]+", r"\1<user>", text)
    text = re.sub(r"(ownership of .{1,80}? to ')[^']+'", r"\1<user>'", text)
    for n in sorted(SCRUB_NAMES, key=len, reverse=True):
        text = re.sub(r"(?<![\w.-])" + re.escape(n) + r"(?![\w-])", "<user>", text)
    # Windows account names ("HOSTNAME\\user"), which name the soak VM; not built-ins or registry roots
    # host names can have underscores (NUCBOX_G10) and account names spaces ("Jane Doe")
    return re.sub(r"(?<![\\\w])(?!(?:AUTHORITY|BUILTIN|HKLM|HKCU|HKCR|HKU|HKEY_\w+|NT SERVICE|SYSTEM)\\)([A-Z][A-Z0-9_-]{2,14})\\\\?"
                  r"([A-Za-z0-9._-]+(?: [A-Za-z0-9._-]+)*)(?=['\s.:,)]|$)", r"<host>\\<user>", text)


_UI = {}  # the UI session token, once per process


def ui_session():
    """A UI session for screenshots. CI logs in as the fleet-scoped Observer (FMA_SOAK_UI_EMAIL/PASSWORD) once per
    process; sessions expire, so a fixed token can't be a secret. Locally: FMA_SOAK_UI_TOKEN or a fleetctl context."""
    if "token" not in _UI:
        email, pw = os.environ.get("FMA_SOAK_UI_EMAIL"), os.environ.get("FMA_SOAK_UI_PASSWORD")
        if email and pw:
            st, d = api("POST", "/login", {"email": email, "password": pw}, tries=2)
            if st != 200 or not d.get("token"):
                raise RuntimeError(f"UI login failed: {st} {d.get('message')}")
            _UI["token"] = d["token"]
        else:
            _UI["token"] = os.environ.get("FMA_SOAK_UI_TOKEN") or ctx_token(CFG["evidence_context"])
    return _UI["token"]


def evidence(rec, base):
    """Task 3.8: screenshots of the host's Library row and Inventory for the app, taken as a real UI user
    (the harness user is API-only, so Fleet's UI refuses it). Best effort: an expired session leaves a note
    instead, and the record's output tails and inventory still carry the API evidence."""
    shots = {}
    try:
        ui_token = ui_session()
    except Exception as e:
        return {"error": f"no UI session for evidence: {type(e).__name__}: {e}"}
    env = {**os.environ, "FLEET_URL": CFG["instance"], "FLEET_UI_TOKEN": ui_token}
    st, d = api("GET", f"/software/titles/{rec.get('title_id')}?fleet_id={FID}")
    name = (d.get("software_title") or {}).get("name") or rec["slug"].split("/")[0]
    for tab in ("library", "inventory"):
        out = f"{base}-{tab}.png"
        r = subprocess.run(["node", SHOT, f"/hosts/{rec['host']}/software/{tab}?fleet_id={FID}", out, name],
                           capture_output=True, text=True, timeout=180, env=env)
        shots[tab] = os.path.relpath(out, WS) if r.returncode == 0 and os.path.exists(out) else \
            f"unavailable: {(r.stderr or r.stdout).strip()[-120:]}"
    return shots


def scrub_all(v):
    """Every string in the record, nested ones too (context() paths and names, script output)."""
    if isinstance(v, str):
        return scrub(v)
    if isinstance(v, dict):
        return {k: scrub_all(x) for k, x in v.items()}
    if isinstance(v, list):
        return [scrub_all(x) for x in v]
    return v


def restore(rec):
    """Reinstall an app this cycle removed from a host people use; reported on the record, not as an app finding."""
    host, tid = rec["host"], rec["title_id"]
    if present(host, catalog_manifest(rec["slug"])["versions"][0]["queries"]["exists"]):
        rec["restore_install_status"] = "already on host"
        return
    queue_idle(host)
    install(host, tid, rec, "restore_install")
    if rec.get("restore_install_status") != "installed":
        print(f"   RESTORE FAILED: {rec['slug']} on {host} ended as {rec.get('restore_install_status')}; reinstall it by hand")


def record_path(rec):
    """Where finish() writes a cycle's record (leftovers.py points its delayed recheck at it before it exists)."""
    return os.path.join(WS, "results", "soak", rec["started"][:10],
                        f"{rec['slug'].replace('/', '_')}-{rec['host']}-{rec['started'][11:19].replace(':', '')}.json")


def after_cycle(rec):
    """Run the host-side script config.after_cycle_scripts names for this slug and host (Chrome's orphaned MSI
    registration on Windows on ARM). With the app gone afterwards, it no longer counts as harness-installed, so
    cleanup_leftovers and the leftover alert stop chasing it. Never costs the cycle."""
    conf = CFG.get("after_cycle_scripts", {}).get(rec["slug"])
    if not conf or rec["host"] not in conf.get("hosts", []) or "title_id" not in rec:
        return
    host, out = rec["host"], {"script": conf["script"]}
    try:
        res = run_script(host, open(os.path.join(WS, conf["script"])).read(), timeout=600)
        out.update(exit_code=res.get("exit_code"), output=(res.get("output") or res.get("error") or "")[-600:])
        if res.get("exit_code") == 0:
            exists_q = catalog_manifest(rec["slug"])["versions"][0]["queries"]["exists"]
            out["present_after"] = gone = present(host, exists_q)
            if gone is False:
                state = load_state(host)
                if state["harness_installed"].pop(f"{rec['slug']}@{host}", None) is not None:
                    save_state(state, host)
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    rec["after_cycle_script"] = out
    print(f"   after-cycle {conf['script']} on {host}: exit {out.get('exit_code')}" + (f" ({out['error']})" if out.get("error") else ""))


def finish(rec):
    if rec.get("restore_after") and "restore_install_status" not in rec:
        try:
            restore(rec)
        except Exception as e:
            rec["restore_install_status"] = f"error: {type(e).__name__}: {e}"
    if "after_cycle_script" not in rec:
        after_cycle(rec)
    rec.update(scrub_all({k: v for k, v in rec.items() if k not in ("record", "retry_of")}))
    rec["finished"] = datetime.datetime.now().isoformat(timespec="seconds")
    if rec.get("host_at_start"):
        rec["host_at_end"] = host_snapshot(rec["host"])
        why = disruption(rec)
        if why:
            rec["host_disruption"] = why
            # findings from a cycle the host dropped out of aren't evidence; keep them in the record, not the digest
            if rec["findings"] and not str(rec.get("outcome")).startswith("environment"):
                rec["outcome"] = "environment: host unreliable during the cycle (" + "; ".join(why) + ")"
    p = record_path(rec)
    d = os.path.dirname(p)
    os.makedirs(d, exist_ok=True)
    if rec["findings"] and (CFG.get("evidence_context") or os.environ.get("FMA_SOAK_UI_EMAIL") or os.environ.get("FMA_SOAK_UI_TOKEN")):
        os.makedirs(os.path.join(d, "evidence"), exist_ok=True)
        try:
            rec["evidence"] = evidence(rec, os.path.join(d, "evidence", os.path.basename(p)[:-5]))
        except Exception as e:
            rec["evidence"] = {"error": f"{type(e).__name__}: {e}"}
    rec["record"] = p
    json.dump(rec, open(p, "w"), indent=1)
    print(f"{rec['slug']} on {rec['host']}: {rec['outcome']}" + "".join(f"\n   [{f['shape']}] {f['msg']}" for f in rec["findings"]))
    print(f"   record: {p}")
    return rec


def norm(f):
    """A finding's identity across runs: shape and message, numbers (durations, ids, pids) blanked."""
    return f["shape"], re.sub(r"\d+", "#", f["msg"])


def run(fn, slug, host):
    """Task 3.8: a cycle with findings runs once more before it counts. Same result twice = reproducible;
    a clean second run = flaky, reported as its own class, never folded into pass."""
    import leftovers
    try:  # an earlier cycle's leftovers that are due (or this app's, before it's installed again)
        leftovers.recheck(host, slug)
    except Exception as e:  # never costs the cycle
        print(f"leftover recheck on {host} failed: {type(e).__name__}: {e}")
    first = fn(slug, host)
    if first.get("outcome") != "findings":
        return first
    print(f"{slug} on {host}: retrying once to check the findings reproduce")
    leftovers.carry(first, host)
    second = fn(slug, host)
    second["retry_of"] = first["record"]
    leftovers.retried(first, second)
    if second.get("outcome") == "pass":
        second["outcome"] = "flaky: findings on the first run, clean on the retry"
    elif second.get("outcome") == "findings":
        # a harness finding is about the harness, not the app: it never makes a finding "reproduced"
        same = ({norm(f) for f in first["findings"] if f["shape"] != "harness"}
                & {norm(f) for f in second["findings"] if f["shape"] != "harness"})
        second["outcome"] = "findings (reproduced on retry)" if same else "findings (different on retry)"
    json.dump(second, open(second["record"], "w"), indent=1)
    print(f"   verdict: {second['outcome']}")
    return second


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("slug", nargs="?")
    ap.add_argument("--host", type=int)
    ap.add_argument("--canaries", nargs="?", const="all")
    ap.add_argument("--update", action="store_true", help="run the update path (3.7) instead of the lifecycle cycle")
    ap.add_argument("--update-all", choices=["darwin", "windows"], help="update path for the FMA titles in the soak fleet with 2+ cached versions that are due (update_due); --host for another soak host's share")
    ap.add_argument("--cleanup", choices=["darwin", "windows"], help="uninstall apps an interrupted cycle left on the host")
    ap.add_argument("--empty-trash", choices=["darwin"], help="remove the FMA uninstall scripts' items from the host's Trash (empty_fma_trash)")
    ap.add_argument("--online", choices=["darwin", "windows"], help="exit 0 once the platform's host is online, 3 if it stays offline")
    ap.add_argument("--until", type=datetime.datetime.fromisoformat,
                    help="--canaries / --update-all: start no app after this minus loop.cycle_budget_minutes")
    a = ap.parse_args()
    # a pass's deadline: on 2026-11-03 the canaries ran 5 h on 631 (busy-queue waits and retries), past the 340 min
    # job limit, so GitHub cancelled the run and the chain stopped
    stop = a.until - datetime.timedelta(minutes=CFG["loop"].get("cycle_budget_minutes", 30)) if a.until else None
    def late(slug):
        if stop and datetime.datetime.now() >= stop:
            print(f"{slug}: deferred, the pass's deadline ({a.until:%H:%M}) is near")
            return True
        return False
    if a.online:
        sys.exit(0 if wait_online(a.host or CFG["hosts"][a.online][0]) else 3)
    if a.cleanup:
        cleanup_leftovers(a.host or CFG["hosts"][a.cleanup][0])
        return
    if a.empty_trash:
        empty_fma_trash(a.host or CFG["hosts"][a.empty_trash][0])
        return
    if a.update_all:
        st, d = api("GET", f"/software/fleet_maintained_apps?fleet_id={FID}&per_page=2000")
        # only titles that already have 2+ cached versions in the soak fleet; the catalog itself publishes one version
        # per app, so older versions exist only where Fleet cached them as upstream moved on
        cached = {}
        for x in d.get("fleet_maintained_apps", []):
            if x.get("software_title_id") and x["slug"].endswith("/" + a.update_all):
                vs = {v["version"] for v in title_pkg(x["software_title_id"]).get("fleet_maintained_versions") or []}
                if len(vs) >= 2:
                    cached[x["slug"]] = max(vs, key=version_key)
        host = a.host or CFG["hosts"][a.update_all][0]
        release_harness_pins(host)
        mine = sorted(s for s in cached if update_host(a.update_all, s) == host)
        print(f"{len(cached)} titles with 2+ cached versions; {len(mine)} run on host {host}: {mine}")
        runs, cur = update_runs(a.update_all), build()
        for slug in mine:
            if slug in busy_slugs():
                print(f"{slug}: skipped (held by the patch-when-closed scenario)"); continue
            why = update_due(slug, cached[slug], runs.get((slug, host)), cur)
            if not why:
                print(f"{slug}: not due"); continue
            if late(slug):
                break
            print(f"{slug}: update path ({why})")
            try:
                run(update_path, slug, host)
            except Exception as e:
                print(f"{slug}: ERROR {type(e).__name__}: {e}")
        return
    if a.canaries:
        plats = ["darwin", "windows"] if a.canaries == "all" else [a.canaries]
        for p in plats:
            for slug in CFG["canaries"][p]:
                if late(slug):
                    break
                try:
                    run(cycle, slug, CFG["hosts"][p][0])
                except Exception as e:
                    print(f"{slug}: ERROR {type(e).__name__}: {e}")
    elif a.slug:
        plat = a.slug.split("/")[1]
        run(update_path if a.update else cycle, a.slug, a.host or CFG["hosts"][plat][0])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
