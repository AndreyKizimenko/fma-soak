"""Host cycle for catalog PRs (fma-soak plan, phase 5 step 2): the soak's own lifecycle cycle (runner.cycle: install
twice, detect, inventory, patched query, uninstall, leftovers, retry on findings) on a PR head's manifest.

qa.fleetdm.com reads manifests from maintained-apps.fleetdm.com for every fleet, so a PR's manifest can't reach it as
an FMA. Two routes:

  darwin   a throwaway Fleet on the GitHub macOS runner itself (pipeline/prserver.sh), whose maintained-apps source
           is a local origin (pipeline/origin.py) serving the PR head's manifest: the app is added as a real FMA,
           every installer type (.dmg/.zip/.pkg) and Fleet's own FMA flow. The runner enrolls into it with fleetd.
           A real macOS VM, but not MDM-enrolled and with GitHub's preinstalled tools (the pool runners' caveats).
  windows  the PR's installer added as a custom package to the PR-checks fleet on qa.fleetdm.com, with the
           manifest's install and uninstall scripts, and cycled on that fleet's Windows host (629, Windows 11 ARM).
           Fleet downloads the installer from the manifest's URL itself (POST /software/batch) and the scripts are
           set base64-encoded (add_package): Cloudflare in front of qa.fleetdm.com refuses bodies over 100 MB and
           its WAF blocks a plain "${env:INSTALLER_PATH}", which every Windows install script has.
           Custom packages take .exe/.msi only; anything else is "not run" with the reason.

Each app's result goes to results/prs/host/<pr>-<head10>-<app>_<platform>.json, which prcheck.py turns into the
draft's "host cycle" row. The cycle's own records and state live under results/prs/ws/ (R.WS points there), apart
from the soak's: the soak's digest, ledger and trends never see a PR run.

  python3 prhost.py darwin  --plan plan.json --host 1 --origin pipeline/state/origin --ctl ... --ctl-config ...
  python3 prhost.py windows --plan plan.json --host 629
"""
import argparse, datetime, json, os, re, subprocess, sys, tempfile, time, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import runner as R  # noqa: E402
import prcheck as P  # noqa: E402

HARNESS = R.WS  # before it's pointed at the PR workspace
HOST_DIR = os.path.join(HARNESS, "results", "prs", "host")
PR_WS = os.path.join(HARNESS, "results", "prs", "ws")
CFG = R.CFG.get("prcheck", {})
CUSTOM_TYPES = ("msi", "exe")


def result_path(item):
    app, plat = item["slug"].split("/")
    return os.path.join(HOST_DIR, f"{item['pr']}-{item['head'][:10]}-{app}_{plat}.json")


def load_result(item):
    try:
        return json.load(open(result_path(item)))
    except (OSError, ValueError):
        return None


def save_result(item, **kw):
    os.makedirs(HOST_DIR, exist_ok=True)
    r = {"pr": item["pr"], "head": item["head"], "slug": item["slug"], **kw,
         "at": datetime.datetime.now().isoformat(timespec="seconds")}
    json.dump(r, open(result_path(item), "w"), indent=1)
    return r


def summarize(rec, where):
    """The draft needs the outcome, the findings and where it ran; the full record stays under results/prs/ws/."""
    return {"outcome": rec.get("outcome"), "findings": [f"[{f['shape']}] {f['msg']}" for f in rec.get("findings", [])][:6],
            "record": os.path.relpath(rec["record"], HARNESS) if rec.get("record") else None,
            "build": rec.get("build"), "where": where}


def guard():
    """Never the soak fleet: the PR runs must stay out of fleet 65's titles and hosts."""
    soak = CFG.get("soak_fleet_id", 65)
    if R.FID == soak:
        sys.exit(f"FMA_SOAK_FLEET_ID is the soak fleet ({soak}): prhost runs only in a PR-checks fleet")


def isolate():
    """Point the harness's records and state at results/prs/ws/ (record_path, state_path and leftovers all read
    R.WS when they run)."""
    os.makedirs(os.path.join(PR_WS, "results", "state"), exist_ok=True)
    R.WS = PR_WS


def drop_title(slug):
    """A title this fleet already has for the slug (an earlier PR's run of the same app): removed, so the cycle
    starts from the PR's manifest. Only in the PR-checks fleet (guard())."""
    st, d = R.api("GET", f"/software/fleet_maintained_apps?fleet_id={R.FID}&per_page=2000")
    row = next((a for a in d.get("fleet_maintained_apps", []) if a["slug"] == slug), None) if st == 200 else None
    if row and row.get("software_title_id"):
        R.api("DELETE", f"/software/titles/{row['software_title_id']}/available_for_install?fleet_id={R.FID}")


def past_deadline(until, budget_min):
    return until and datetime.datetime.now() >= until - datetime.timedelta(minutes=budget_min)


def items_for(plan, plat):
    return [i for i in plan.get(plat, []) if i["slug"].endswith("/" + plat)]


# ---- darwin: throwaway Fleet on the runner ----

def publish(origin, item, manifest, apps_entry):
    """Serve the PR head's manifest from the local origin, list the app in its apps.json, and sync Fleet's catalog."""
    app, plat = item["slug"].split("/")
    cat = os.path.join(origin, "catalog")
    os.makedirs(os.path.join(cat, app), exist_ok=True)
    json.dump(manifest, open(os.path.join(cat, app, f"{plat}.json"), "w"), indent=1)
    p = os.path.join(cat, "apps.json")
    apps = json.load(open(p)) if os.path.exists(p) else {"version": 2, "apps": []}
    apps["apps"] = [a for a in apps["apps"] if a.get("slug") != item["slug"]] + [apps_entry]
    json.dump(apps, open(p, "w"), indent=1)
    return cat


def apps_entry(head, slug):
    """The app's apps.json entry at the PR head (a new app's is only there)."""
    apps = P.fetch(head, P.OUTPUTS + "apps.json") or {}
    e = next((a for a in apps.get("apps", []) if a.get("slug") == slug), None)
    if e:
        return e
    app, plat = slug.split("/")
    return {"name": app, "slug": slug, "platform": plat, "unique_identifier": app, "description": ""}


def sync(ctl, ctl_config, timeout=600):
    """Run the maintained_apps cron once, so Fleet lists what the origin now serves."""
    subprocess.run([ctl, "trigger", "--config", ctl_config, "--name", "maintained_apps"], check=True,
                   capture_output=True, timeout=120)
    time.sleep(20)


def darwin(plan, host, origin, ctl, ctl_config, until=None):
    guard(); isolate()
    where = f"GitHub macOS runner (throwaway Fleet {R.build()}), not MDM-enrolled"
    for item in items_for(plan, "darwin"):
        if past_deadline(until, R.CFG["loop"].get("cycle_budget_minutes", 30)):
            print(f"#{item['pr']} {item['slug']}: deferred, the job's deadline is near")
            continue
        prev = load_result(item) or {}
        save_result(item, outcome="running", attempt=prev.get("attempt", 0) + 1)
        try:
            manifest = P.fetch(item["head"], item["path"])
            os.environ["FMA_CATALOG_DIR"] = publish(origin, item, manifest, apps_entry(item["head"], item["slug"]))
            drop_title(item["slug"])
            sync(ctl, ctl_config)
            rec = R.run(R.cycle, item["slug"], host)
            r = save_result(item, **summarize(rec, where), attempt=prev.get("attempt", 0) + 1)
            drop_title(item["slug"])
        except Exception as e:
            r = save_result(item, outcome=f"error: {type(e).__name__}: {str(e)[:200]}", where=where,
                            attempt=prev.get("attempt", 0) + 1)
        print(f"#{item['pr']} {item['slug']}: {r['outcome']}")


# ---- windows: custom package on qa.fleetdm.com ----

def installer_type(url):
    m = re.search(r"\.(msi|exe|msix|appx|msixbundle|zip)$", url.split("?")[0].lower())
    return m.group(1) if m else None


def fleet_name():
    """POST /software/batch takes the fleet's name, not its id."""
    st, d = R.api("GET", f"/fleets/{R.FID}")
    name = (d.get("fleet") or d.get("team") or {}).get("name") if st == 200 else None
    if not name:
        raise RuntimeError(f"can't read the PR-checks fleet's name: {st} {d.get('message')}")
    return name


# Stands in for the PR's scripts between the add and the PATCH that sets them; fails if anything ran it.
PLACEHOLDER = "# prhost.py replaces this with the PR's script right after the add\nexit 1\n"


def add_package(url, sha256, install_script, uninstall_script, timeout=R.STEP_TIMEOUT):
    """The installer as a custom package in the PR-checks fleet with the PR's scripts. (title id, None) or (None, why).
    Two steps, both clear of Cloudflare in front of qa.fleetdm.com: POST /software/batch with the manifest's URL, so
    Fleet downloads the installer itself (Cloudflare refuses bodies over 100 MB), with placeholder scripts; then the
    PR's scripts by PATCH, base64-encoded (Cloudflare's WAF blocks "${env:", and the batch call can't take encoded
    scripts). The batch call sets the fleet's whole package list, which is safe here: the fleet holds only this job's
    package (drop_custom_titles, and the workflow runs one prcheck at a time)."""
    scripts = {k: v for k, v in (("install_script", install_script), ("uninstall_script", uninstall_script)) if v}
    pkg = {"url": url, **{k: PLACEHOLDER for k in scripts}}
    if sha256 and sha256 != "no_check":
        pkg["sha256"] = sha256
    q = urllib.parse.urlencode({"fleet_name": fleet_name()})
    st, d = R.api("POST", f"/software/batch?{q}", {"software": [pkg]})
    uid = d.get("request_uuid") if st in (200, 202) else None
    if not uid:
        return None, f"add refused {st}: {d.get('message')}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(R.POLL)
        st, d = R.api("GET", f"/software/batch/{uid}?{q}")
        if st == 404:
            return None, "Fleet lost track of the add (request not found)"
        if st != 200 or d.get("status") == "processing":
            continue
        if d.get("status") == "failed":
            return None, f"Fleet couldn't add it: {str(d.get('message'))[:200]}"
        got = next((p for p in d.get("packages") or [] if p.get("title_id")), None)
        if not got:
            return None, f"add finished without a title: {str(d)[:200]}"
        tid = got["title_id"]
        why = None
        if "sha256" in pkg and got.get("hash_sha256") and got["hash_sha256"] != pkg["sha256"]:
            why = "SHA-256 mismatch (see the installer row)"
        elif scripts:
            st = R.patch_pkg(tid, scripts, encode_scripts=True)
            if st != 200:
                why = f"setting the PR's scripts failed: {st}"
        if why:
            R.api("DELETE", f"/software/titles/{tid}/available_for_install?fleet_id={R.FID}")
            return None, why
        return tid, None
    return None, f"Fleet was still adding it after {timeout // 60} min"


def drop_custom_titles():
    """Custom packages an earlier run left in the PR-checks fleet (a killed job): all of them go. Only this fleet
    (guard()) and only titles with a package."""
    st, d = R.api("GET", f"/software/titles?fleet_id={R.FID}&available_for_install=true&per_page=500")
    for t in d.get("software_titles", []) if st == 200 else []:
        if t.get("software_package"):
            R.api("DELETE", f"/software/titles/{t['id']}/available_for_install?fleet_id={R.FID}")


def windows(plan, host, until=None):
    guard(); isolate()
    where = f"host {host} (Windows 11 ARM) in the PR-checks fleet on qa.fleetdm.com, custom package"
    drop_custom_titles()
    for item in items_for(plan, "windows"):
        if past_deadline(until, R.CFG["loop"].get("cycle_budget_minutes", 30)):
            print(f"#{item['pr']} {item['slug']}: deferred, the job's deadline is near")
            continue
        prev = load_result(item) or {}
        attempt = prev.get("attempt", 0) + 1
        save_result(item, outcome="running", attempt=attempt)
        tmp = tempfile.mkdtemp()
        tid = None
        try:
            manifest = P.fetch(item["head"], item["path"])
            v = P.first(manifest)
            kind = installer_type(v.get("installer_url", ""))
            if kind not in CUSTOM_TYPES:
                r = save_result(item, outcome=f"not run: {kind or 'this'} installer can't be a custom package "
                                              f"(qa.fleetdm.com takes .exe/.msi)", where=where, attempt=attempt)
                print(f"#{item['pr']} {item['slug']}: {r['outcome']}")
                continue
            refs = manifest.get("refs") or {}
            tid, why = add_package(v["installer_url"], v.get("sha256"), refs.get(v.get("install_script_ref"), ""),
                                   refs.get(v.get("uninstall_script_ref"), ""))
            if not tid:
                r = save_result(item, outcome=f"not run: {why}", where=where, attempt=attempt)
                print(f"#{item['pr']} {item['slug']}: {r['outcome']}")
                continue
            cat = os.path.join(tmp, "catalog")
            app, plat = item["slug"].split("/")
            os.makedirs(os.path.join(cat, app))
            json.dump(manifest, open(os.path.join(cat, app, f"{plat}.json"), "w"))
            os.environ["FMA_CATALOG_DIR"] = cat
            R.TITLE_OVERRIDE[item["slug"]] = tid
            rec = R.run(R.cycle, item["slug"], host)
            r = save_result(item, **summarize(rec, where), attempt=attempt)
        except Exception as e:
            r = save_result(item, outcome=f"error: {type(e).__name__}: {str(e)[:200]}", where=where, attempt=attempt)
        finally:
            R.TITLE_OVERRIDE.pop(item["slug"], None)
            if tid:
                R.api("DELETE", f"/software/titles/{tid}/available_for_install?fleet_id={R.FID}")
            for f in os.listdir(tmp):
                p = os.path.join(tmp, f)
                if os.path.isfile(p):
                    os.remove(p)
        print(f"#{item['pr']} {item['slug']}: {r['outcome']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("platform", choices=["darwin", "windows"])
    ap.add_argument("--plan", required=True)
    ap.add_argument("--host", type=int, required=True)
    ap.add_argument("--origin", help="darwin: the local origin's state dir (pipeline/origin.py)")
    ap.add_argument("--ctl", help="darwin: fleetctl for the throwaway server")
    ap.add_argument("--ctl-config", help="darwin: its fleetctl config")
    ap.add_argument("--until", type=datetime.datetime.fromisoformat)
    a = ap.parse_args()
    plan = json.load(open(a.plan))
    if a.platform == "darwin":
        darwin(plan, a.host, a.origin, a.ctl, a.ctl_config, a.until)
    else:
        windows(plan, a.host, a.until)


if __name__ == "__main__":
    main()
