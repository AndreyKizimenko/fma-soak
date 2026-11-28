"""Uninstall leftovers: what the install put on the host that the uninstall didn't take away (fma-soak plan, phase 2).

The cycle's uninstall check is the catalog's exists query: Fleet says uninstalled and the query no longer matches.
Nothing looked at the disk, so Herdr's staged update copy (/Applications/Herdr.app.new.noindex) only surfaced as a
false watchdog alarm (2026-11-26).

Three snapshots per cycle, each one read-only osquery live query (4-9 s on 636 and 635, 2026-11-28); nothing is
queued or run on the host, and nothing is written there. The snapshots stay in this process's memory:

  0  before the first install
  1  after the first install
  2  after the last uninstall  -> leftovers = in 1 but not in 0 (the install created it), and still in 2

Created-by-the-install-and-still-there filters out the host's own churn between snapshots (OS updates, other
agents), which a plain before/after diff would report. Places looked at:

  macOS    /Applications, ~/Applications, LaunchAgents/LaunchDaemons (system and per user), PrivilegedHelperTools,
           /Library/Extensions, system extensions, pkg receipts, Application Support / Preferences / Caches
           (system and per user)
  Windows  Program Files (both), ProgramData, AppData Local/Roaming (incl. Local\\Programs), Uninstall keys (HKLM
           both views, HKEY_USERS), services, scheduled tasks, HKLM Run values

Each item gets a kind; config leftovers.finding_kinds decides which are findings (shape "leftover"). The rest
(preferences, caches, app data, pkg receipts) go on the record only: apps keep user data by design, and Fleet's
generated uninstall scripts don't promise to remove it.

A cycle's retry starts from a host that still has the first run's leftovers, so its snapshot 0 already holds them
and they wouldn't count as created. carry() hands the first run's items to the retry, which reports any that are
still there, so a leftover reproduces instead of turning the result flaky.

Delayed recheck. Snapshot 2 comes seconds after the uninstall, and some apps' own updaters tidy up later: Chrome's
uninstall left GoogleUpdater's wake LaunchDaemon on 865 (2026-11-28, retry too), and an hour later GoogleUpdater had
removed it itself. So a finding-kind leftover isn't a finding yet: finish() saves it to
results/state/leftovers-<host>.json (account names replaced by <user>: the results branch is public) and
recheck() looks again leftovers.recheck_minutes later (default 30), from runner.run() before the host's next app and
from pass.sh. Still there: the original cycle record gets the "leftover" finding (pass/flaky -> findings). Gone: the
record notes it cleared. An app's own next cycle rechecks its items first, whatever the time, before it reinstalls.
Pool runners (FMA_SOAK_POOL_SLOT) are gone by then, so they report right away, as before.
"""
import argparse, json, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import runner as R  # noqa: E402

CFG = R.CFG.get("leftovers", {})
FINDING_KINDS = set(CFG.get("finding_kinds", ["app", "launchd", "helper", "extension", "program_dir",
                                               "uninstall_key", "service", "task", "run_key"]))
MAX_ITEMS = CFG.get("max_items", 80)  # per kind, on the record
# the OS's own churn during a cycle, never the app's (2026-11-28 on 635: Windows MDM added an EnterpriseMgmt
# SessionRetry task mid-cycle; per-user services get a new suffix, "CDPUserSvc_6f65b", each sign-in)
IGNORE = [re.compile(p) for p in CFG.get("ignore", [r"^task:\\Microsoft\\Windows\\", r"^service:.+_[0-9a-f]{4,8}$"])]
CARRY = {}  # "slug@host" -> finding-kind items the first run of a retry pair left (unscrubbed)
SNAPS = {}  # "slug@host" -> {phase: set of items}, this cycle's snapshots (process memory only, never saved)
RAW = {}    # "slug@host" -> the last cycle's finding-kind leftovers, unscrubbed: the record's copy gets user names
            # scrubbed and wouldn't match the host's paths in the retry
RECHECK_MINUTES = CFG.get("recheck_minutes", 30)  # 0: report right after the uninstall (no delayed recheck)
RECHECK_MAX_HOURS = CFG.get("recheck_max_hours", 24)  # a host that doesn't answer that long: dropped, noted on the record


def q(v):
    return "'" + v.replace("'", "''") + "'"


MAC_DIRS = ["/Applications", "/Library/LaunchAgents", "/Library/LaunchDaemons", "/Library/PrivilegedHelperTools",
            "/Library/Extensions", "/Library/Application Support", "/Library/Preferences", "/Library/Caches"]
MAC_USER = ["Applications", "Library/LaunchAgents", "Library/Application Support", "Library/Preferences",
            "Library/Caches"]
_UNI = r"\Microsoft\Windows\CurrentVersion\Uninstall"
_RUN = r"\Microsoft\Windows\CurrentVersion\Run"
# osquery's file table expands % within one path segment: 'C:\Program Files%\%' lists both Program Files folders
QUERY = {
    "darwin": " UNION ".join([
        "SELECT path AS item FROM file WHERE directory IN (%s)" % ", ".join(map(q, MAC_DIRS)),
        "SELECT path AS item FROM file WHERE " + " OR ".join(f"path LIKE {q('/Users/%/' + d + '/%')}" for d in MAC_USER),
        "SELECT 'receipt:' || package_id AS item FROM package_receipts",
        "SELECT 'sysext:' || identifier AS item FROM system_extensions",
    ]) + ";",
    "windows": " UNION ".join([
        "SELECT 'dir:' || path AS item FROM file WHERE path LIKE " + q("C:\\Program Files%\\%")
        + " OR path LIKE " + q("C:\\ProgramData\\%"),
        "SELECT 'dir:' || path AS item FROM file WHERE " + " OR ".join(
            "path LIKE " + q("C:\\Users\\%\\AppData\\" + d + "\\%") for d in ("Local\\Programs", "Local", "Roaming")),
        # the Uninstall keys' subkeys (path), not the keys of their values: a key with no values has none
        "SELECT 'key:' || path AS item FROM registry WHERE key IN (" + q("HKEY_LOCAL_MACHINE\\SOFTWARE" + _UNI)
        + ", " + q("HKEY_LOCAL_MACHINE\\SOFTWARE\\WOW6432Node" + _UNI) + ") OR key LIKE " + q("HKEY_USERS\\%\\Software" + _UNI),
        "SELECT 'service:' || name AS item FROM services",
        "SELECT 'task:' || path AS item FROM scheduled_tasks",
        "SELECT 'run:' || key || '\\' || name AS item FROM registry WHERE key IN ("
        + q("HKEY_LOCAL_MACHINE\\SOFTWARE" + _RUN) + ", " + q("HKEY_LOCAL_MACHINE\\SOFTWARE\\WOW6432Node" + _RUN) + ")",
    ]) + ";",
}


def kind(plat, item):
    """What a snapshot item is: app, launchd, helper, extension, receipt, data (macOS); program_dir, data,
    uninstall_key, service, task, run_key (Windows)."""
    if plat == "darwin":
        if item.startswith("receipt:"):
            return "receipt"
        if item.startswith("sysext:"):
            return "extension"
        if re.match(r"(/Users/[^/]+)?/Applications/", item):
            return "app"
        if "/LaunchAgents/" in item or "/LaunchDaemons/" in item:
            return "launchd"
        if item.startswith("/Library/PrivilegedHelperTools/"):
            return "helper"
        if item.startswith("/Library/Extensions/"):
            return "extension"
        return "data"  # Application Support, Preferences, Caches
    pre, _, rest = item.partition(":")
    if pre == "key":
        return "uninstall_key"
    if pre in ("service", "task"):
        return pre
    if pre == "run":
        return "run_key"
    low = rest.lower()
    if re.match(r"c:\\program files( \(x86\))?\\", low) or "\\appdata\\local\\programs\\" in low:
        return "program_dir"
    return "data"  # ProgramData, AppData Local/Roaming


def snapshot(host, plat, tries=3):
    """The set of items, or None when the host didn't answer (busy right after an install: retried)."""
    for i in range(tries):
        st, d = R.api("POST", f"/hosts/{host}/query", {"query": QUERY[plat]}, timeout=180)
        if st == 200 and not d.get("error") and d.get("rows"):
            # a folder's path ends in a separator on Windows ("C:\Program Files\X\"): one spelling per item
            return {r["item"].rstrip("/\\") for r in d["rows"] if r.get("item")}
        if i < tries - 1:
            time.sleep(20)
    return None


def enabled(rec):
    return CFG.get("enabled", True) and not rec.get("coexist_per_user")


def take(host, plat, rec, phase, snap=snapshot):
    """Snapshot `phase` (0, 1, 2); on no answer the cycle's leftover check is off (recorded, never a finding)."""
    lo = rec.get("leftovers")
    if not lo or not lo.get("ok"):
        return False
    t0 = time.time()
    s = snap(host, plat)
    lo.setdefault("seconds", 0)
    lo["seconds"] += round(time.time() - t0)
    if s is None:
        lo.update(ok=False, error=f"snapshot {phase}: host didn't answer the live query")
        SNAPS.pop(f"{rec['slug']}@{host}", None)
        return False
    SNAPS.setdefault(f"{rec['slug']}@{host}", {})[phase] = s
    return True


def start(host, plat, rec, snap=snapshot):
    """Snapshot 0, right before the first install is requested."""
    if not enabled(rec):
        return
    SNAPS.pop(f"{rec['slug']}@{host}", None)
    rec["leftovers"] = {"ok": True}
    take(host, plat, rec, 0, snap)


def after_install(host, plat, rec, snap=snapshot):
    """Snapshot 1, right after the first install (before its uninstall is requested)."""
    take(host, plat, rec, 1, snap)


def finish(host, plat, rec, find, app_gone, snap=snapshot):
    """Snapshot 2 and the diff. Findings only when the uninstall check already says the app is gone (app_gone):
    an app still on the host is its own S3 / uninstall finding."""
    key = f"{rec['slug']}@{host}"
    lo = rec.get("leftovers")
    if not lo or not lo.get("ok") or 1 not in SNAPS.get(key, {}):
        SNAPS.pop(key, None)
        return
    if not take(host, plat, rec, 2, snap):
        return
    s = SNAPS.pop(key)
    created = s[1] - s[0]
    left = sorted(it for it in (created | set(CARRY.pop(key, ()))) & s[2] if not any(p.search(it) for p in IGNORE))
    by_kind = {}
    for it in left:
        by_kind.setdefault(kind(plat, it), []).append(it)
    lo.update(created=len(created), left=len(left),
              items={k: R.scrub_all(v[:MAX_ITEMS]) for k, v in sorted(by_kind.items())})
    bad = [it for k, v in sorted(by_kind.items()) if k in FINDING_KINDS for it in v]
    RAW[key] = bad
    if not (bad and app_gone):
        return
    if RECHECK_MINUTES and not (rec.get("pool_slot") or os.environ.get("FMA_SOAK_POOL_SLOT")):
        defer(host, plat, rec, bad, s[2])
        return
    find("leftover", message(bad))


def message(items, minutes=None):
    shown = ", ".join(R.scrub(x) for x in items[:3]) + (f" and {len(items) - 3} more" if len(items) > 3 else "")
    later = f", still there {minutes} min later" if minutes is not None else ""
    return f"the uninstall left {len(items)} item{'s' if len(items) != 1 else ''} the install created{later}: {shown}"


# ---- delayed recheck ----

_USER_DIR = [re.compile(r"^(/Users/)(?!Shared/)[^/]+"), re.compile(r"(?i)^(dir:C:\\Users\\)(?!Public\\)[^\\]+")]


def norm(items):
    """Items as saved for the recheck, with account names out: user folders -> <user>, then runner.scrub. The same on
    both sides of the comparison, so an item in any user's folder matches. scrub() learns names as it reads them, so
    it reads the raw items once first."""
    items = list(items)
    for it in items:
        R.scrub(it)
    out = []
    for it in items:
        for rx in _USER_DIR:
            it = rx.sub(r"\1<user>", it)
        out.append(R.scrub(it))
    return out


def pending_path(host):
    return os.path.join(R.WS, "results", "state", f"leftovers-{host}.json")


def load_pending(host):
    try:
        return json.load(open(pending_path(host)))
    except (OSError, ValueError):
        return {}


def save_pending(host, d):
    p = pending_path(host)
    if not d:
        if os.path.exists(p):
            os.remove(p)
        return
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump(d, open(p, "w"), indent=1)


def defer(host, plat, rec, bad, snap2, now=None):
    now = now or time.time()
    d = load_pending(host)
    d[rec["slug"]] = {"slug": rec["slug"], "plat": plat, "record": os.path.relpath(R.record_path(rec), R.WS),
                      "items": sorted(set(norm(bad))), "left_at": now, "due": now + RECHECK_MINUTES * 60}
    save_pending(host, d)
    rec["leftovers"]["recheck"] = (f"{len(bad)} finding-kind item(s) left; rechecked from "
                                   f"{time.strftime('%H:%M', time.localtime(now + RECHECK_MINUTES * 60))} before reporting")


def retried(first, second):
    """A retry's record supersedes the first run's: point a pending recheck that still names the first at the second
    (the retry's own leftover check didn't run, or found nothing new to save)."""
    host = first["host"]
    d = load_pending(host)
    e = d.get(first["slug"])
    if e and first.get("record") and second.get("record") and \
            os.path.join(R.WS, e["record"]) == first["record"]:
        e["record"] = os.path.relpath(second["record"], R.WS)
        save_pending(host, d)


def note(e, recheck, still=()):
    """Write the recheck's result into the original cycle record."""
    p = os.path.join(R.WS, e["record"])
    try:
        r = json.load(open(p))
    except (OSError, ValueError):
        print(f"leftover recheck: record {e['record']} not found, result dropped: {recheck}")
        return None
    r.setdefault("leftovers", {})["recheck"] = recheck
    if still:
        r.setdefault("findings", []).append({"shape": "leftover", "msg": message(list(still), recheck["minutes"])})
        o = str(r.get("outcome"))
        if o == "pass" or o.startswith("flaky"):
            r["outcome"] = "findings"
    json.dump(r, open(p, "w"), indent=1)
    print(f"leftover recheck {e['slug']} on {r.get('host')}: {recheck['result']} -> {e['record']}")
    return r


def app_present(host, slug):
    try:
        q = R.catalog_manifest(slug)["versions"][0]["queries"]["exists"]
    except Exception:
        return None
    return R.present(host, q)


def recheck(host, slug=None, snap=snapshot, present=app_present, now=None):
    """Recheck this host's due leftovers (and `slug`'s, due or not: its cycle is about to reinstall it)."""
    d = load_pending(host)
    now = now or time.time()
    due = [k for k, e in d.items() if e["due"] <= now or k == slug]
    if not due:
        return
    s = snap(host, d[due[0]]["plat"])
    fresh = set(norm(s)) if s is not None else None
    for k in due:
        e = d[k]
        minutes = round((now - e["left_at"]) / 60)
        base = {"at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)), "minutes": minutes}
        if fresh is None:
            if now - e["left_at"] < RECHECK_MAX_HOURS * 3600:
                continue  # try again next time
            note(e, {**base, "result": f"dropped: the host didn't answer the live query for {RECHECK_MAX_HOURS} h"})
        elif present(host, e["slug"]) is True:
            note(e, {**base, "result": "inconclusive: the app was on the host again at the recheck"})
        else:
            still = [i for i in e["items"] if i in fresh]
            gone = [i for i in e["items"] if i not in fresh]
            res = (f"still there: {len(still)}" + (f", cleared: {len(gone)}" if gone else "")) if still else \
                f"cleared: all {len(gone)} gone {minutes} min after the uninstall"
            note(e, {**base, "result": res, "still": still[:MAX_ITEMS], "cleared": gone[:MAX_ITEMS]}, still)
        del d[k]
    save_pending(host, d)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="delayed recheck of uninstall leftovers (pass.sh, every pass)")
    ap.add_argument("--recheck", action="store_true", required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--host", type=int)
    g.add_argument("--platform", choices=["darwin", "windows"], help="the platform's primary host")
    a = ap.parse_args()
    recheck(a.host or R.CFG["hosts"][a.platform][0])


def carry(first, host):
    """Before a retry: hand the first run's finding-kind leftovers (unscrubbed) to the second run."""
    key = f"{first['slug']}@{host}"
    items = RAW.pop(key, [])
    if items:
        CARRY[key] = items
