"""Restart on demand: a Windows installer that needs a restart blocks the app on that host until it gets one.

Google Drive's uninstall leaves a restart pending (3010), and every later install on that host fails with 1610 until
the host restarts. The soak VMs never restart on their own, so Google Drive failed 64 times on all five Windows hosts
2026-11-15..20, and a handful of apps (SQL Server Management Studio, Omnissa Horizon, Visual Studio, PreForm,
MindManager) ended their installs with 3010 too.

After a cycle whose install or uninstall output says a restart is needed (runner.restart_needed):
  1. on a host listed in restart.hosts with restarts left today (restart.max_per_day), wait for its queue to empty,
     restart it through MDM (stuck.restart: RebootNow), wait until its own uptime shows the restart plus
     loop.settle_minutes, and return True so the sampler reruns the app once (uninstall, restart, reinstall is what
     a customer does);
  2. otherwise (host not listed, no restarts left, or it didn't come back as restarted), block the app on this host
     until Fleet shows a restart after the block (blocked()).

In the cycle itself (after_uninstall, from runner.cycle): an uninstall that ends with a restart pending (Google
Drive's always does) restarts the host right away, before the second round and after the last uninstall, so the
second install isn't refused with 1610 and the next app starts on a clean host. Before 2026-11-29 the restart came
only after the cycle and the rerun hit the same 3010, so Google Drive stayed blocked on every Windows host.

State per host in results/state/restart-<host>.json, written only by the job that cycles that host:
  {"history": [ISO UTC restart times], "blocked": {slug: ISO UTC since}}
"""
import datetime, json, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import runner as R


def path(host):
    return os.path.join(R.WS, "results", "state", f"restart-{host}.json")


def load(host):
    try:
        return json.load(open(path(host)))
    except (OSError, ValueError):
        return {"history": [], "blocked": {}}


def save(host, s):
    os.makedirs(os.path.dirname(path(host)), exist_ok=True)
    json.dump(s, open(path(host), "w"), indent=1)


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def cfg():
    return R.CFG.get("restart", {})


def restarts_today(s, now=None):
    today = (now or now_utc()).date().isoformat()
    return sum(1 for t in s.get("history", []) if t[:10] == today)


def uptime(host):
    st, d = R.api("POST", f"/hosts/{host}/query", {"query": "SELECT total_seconds FROM uptime;"}, timeout=120)
    rows = d.get("rows") or [] if st == 200 and not d.get("error") else []
    v = str(rows[0].get("total_seconds", "")) if rows else ""
    return int(v) if v.isdigit() else None


def blocked(host, now=None):
    """Slugs blocked on this host by a restart it hasn't had yet. A block ends once Fleet's last_restarted_at is
    after it (that field lags up to ~1 h behind a real restart, which only delays the unblock)."""
    s = load(host)
    if not s.get("blocked"):
        return set()
    st, d = R.api("GET", f"/hosts/{host}")
    last = R.utc(((d.get("host") or {}).get("last_restarted_at")) if st == 200 else None)
    # restart.unblock {slug: ISO UTC}: blocks set before that time end (the harness learned to handle the app)
    unblock = {k: R.utc(v) for k, v in cfg().get("unblock", {}).items()}
    keep = {k: v for k, v in s["blocked"].items()
            if not (last and last > R.utc(v)) and not (k in unblock and R.utc(v) < unblock[k])}
    if keep != s["blocked"]:
        s["blocked"] = keep
        save(host, s)
    return set(keep)


def block(host, slug, why):
    s = load(host)
    s.setdefault("blocked", {})[slug] = now_utc().isoformat(timespec="seconds")
    save(host, s)
    print(f"   {slug}: blocked on {host} until it restarts ({why})")


def restart(host, why, now=None):
    """Restart a Windows soak host through MDM and wait until it is back and settled. Returns "restarted" or why
    it wasn't (host not in restart.hosts, no restarts left today, restart not sent, no restart seen)."""
    c = cfg()
    if host not in c.get("hosts", []):
        return "host not in restart.hosts"
    s = load(host)
    if restarts_today(s, now) >= c.get("max_per_day", 2):
        return f"already restarted {restarts_today(s, now)} times today (restart.max_per_day)"
    import stuck
    R.queue_idle(host)
    before = uptime(host)
    sent = stuck.restart(host)
    print(f"   {why}: MDM restart of {host}: {sent} (uptime before {before}s)")
    if sent != "sent":
        return f"restart not sent: {sent}"
    s["history"] = (s.get("history", []) + [now_utc().isoformat(timespec="seconds")])[-50:]
    save(host, s)
    # restarted = it answers with an uptime smaller than before (or, without a before, under 15 min)
    end, up = time.time() + c.get("wait_minutes", 25) * 60, None
    time.sleep(120)
    while time.time() < end:
        up = uptime(host)
        if up is not None and (up < before if before else up < 900):
            break
        time.sleep(60)
    else:
        return f"no restart seen within {c.get('wait_minutes', 25)} min (uptime {up})"
    need = R.CFG.get("loop", {}).get("settle_minutes", 10) * 60
    if up < need:
        print(f"   {host} restarted (up {up // 60} min): waiting {(need - up) // 60 + 1} min for it to settle")
        time.sleep(need - up)
    return "restarted" if R.wait_online(host) else "restarted, but the host didn't come back online"


# an uninstall that finished but left a restart pending (Google Drive: "Uninstall exit code: 3010 ... Restart the
# host before installing Google Drive again"); 1610 is not here: that is an install refused by a pending restart
PENDING = re.compile(r"exit code: (1641|3010)\b|restart the host", re.I)


def after_uninstall(host, plat, rec, label, restart=restart):
    """In-cycle: when an uninstall's output says a restart is pending, restart the host right away, so the next
    install (the cycle's second round, or the next app) isn't refused with 1610. Restarts done here are listed in
    rec["restarted_after"], and runner.restart_needed ignores those outputs. Returns True when it restarted."""
    tail = str(rec.get(f"{label}_output_tail") or "")
    if plat != "windows" or not PENDING.search(tail):
        return False
    r = restart(host, f"{label} left a restart pending")
    rec.setdefault("restarts_in_cycle", []).append({"after": label, "result": r,
                                                    "at": now_utc().isoformat(timespec="seconds")})
    if r == "restarted":
        rec.setdefault("restarted_after", []).append(label)
        return True
    print(f"   {label} left a restart pending on {host}; not restarted: {r}")
    return False


def handle(host, slug, plat):
    """After a cycle that needs a restart: True when the host was restarted and is settled (rerun the app),
    False when the app was blocked on the host instead."""
    if plat != "windows":
        block(host, slug, "not a Windows host")
        return False
    r = restart(host, f"{slug} needs a restart")
    if r != "restarted":
        block(host, slug, r)
        return False
    return True
