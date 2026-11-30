"""Soak on catalog PRs (fma-soak plan, phase 5): check a Fleet-maintained app change before it merges.

The soak cycles an entry only after it lands in the catalog, so a broken one reaches customers first. This reads the
open fleetdm/fleet PRs that touch ee/maintained-apps/outputs/<app>/<platform>.json and checks each changed manifest as
of the PR's head commit, against the same file at the PR's merge base:

  static (this module, no hosts)
    refs       install_script_ref / uninstall_script_ref resolve to non-empty scripts in `refs`
    queries    exists and patched are there and are SELECTs
    version    a changed version doesn't go backwards (warning: a rollback can be on purpose)
    installer  installer_url downloads and its SHA-256 is the manifest's (sha256 "no_check": downloads, hash not
               pinned, said so; 138 catalog entries 2026-11-29)
  host cycle   the soak's lifecycle cycle on a real host per platform (prhost.py): macOS on a throwaway Fleet on a
               GitHub macOS runner serving the PR's manifest as an FMA; Windows as a custom package on 629 in the
               PR-checks fleet on qa.fleetdm.com. Only for PRs whose author is a fleetdm member or collaborator
               (author_association; the fleet-release bot is a member): an outside PR's installer and scripts never
               run on a host. At most prcheck.host_apps_per_run apps per platform per run, new apps and script or
               query changes first; the rest wait for the next run.

Nothing is posted anywhere. The verdict is a draft (results/prs/<PR>.md) for a person to read and paste or not; a
head commit already checked is skipped until the PR gets a new one (results/state/prs.json).

  python3 prcheck.py plan --out plan.json     static checks + drafts, and the host-cycle plan for prhost.py
  python3 prcheck.py run                      every open PR with manifest changes
  python3 prcheck.py run --pr 60108 --force   one PR, again even if its head was checked (static
                                               checks and host cycles)
  python3 prcheck.py plan --out p.json --pr 56315 --force --app cursorsense/darwin   one app's host cycle again
  python3 prcheck.py run --no-download        skip the installer download (static checks only)
"""
import argparse, datetime, hashlib, json, os, re, subprocess, sys, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import runner as R  # noqa: E402

REPO = "fleetdm/fleet"
OUTPUTS = "ee/maintained-apps/outputs/"
MANIFEST = re.compile(r"^ee/maintained-apps/outputs/([^/]+)/(darwin|windows)\.json$")
CFG = R.CFG.get("prcheck", {})
MAX_MB = CFG.get("max_download_mb", 4000)
DRAFTS = os.path.join(R.WS, "results", "prs")
STATE = os.path.join(R.WS, "results", "state", "prs.json")
UA = {"User-Agent": "fleet-qa-fma-soak"}
HOST_DIR = os.path.join(R.WS, "results", "prs", "host")
TRUSTED = set(CFG.get("trusted_associations", ["OWNER", "MEMBER", "COLLABORATOR"]))
PER_RUN = CFG.get("host_apps_per_run", {"darwin": 10, "windows": 6})
MAX_ATTEMPTS = 2
# platforms with a host-cycle route this run (the workflow drops windows while vars.FMA_PR_FLEET_ID is unset)
HOST_PLATFORMS = set(filter(None, os.environ.get("FMA_PR_HOST_PLATFORMS", "darwin,windows").split(",")))


# ---- GitHub ----

def gh(*args):
    """`gh api` JSON (gh is signed in locally; in CI it uses the job's token). Raises on failure."""
    out = subprocess.run(["gh", "api", *args], capture_output=True, text=True, timeout=120)
    if out.returncode:
        raise RuntimeError(f"gh api {' '.join(args)}: {out.stderr.strip()[:300]}")
    return json.loads(out.stdout or "null")


def open_prs(numbers=None):
    """Open PRs touching manifests: [{number, title, url, author, association, draft, head, base, files}]."""
    if numbers:
        pulls = [gh(f"repos/{REPO}/pulls/{n}") for n in numbers]
    else:
        pulls = gh("--paginate", f"repos/{REPO}/pulls?state=open&per_page=100")
    prs = []
    for p in pulls:
        if p.get("state") != "open":
            continue
        files = gh("--paginate", f"repos/{REPO}/pulls/{p['number']}/files?per_page=100")
        changed = [{"path": f["filename"], "status": f["status"]} for f in files if MANIFEST.match(f["filename"])]
        if not changed:
            continue
        prs.append({"number": p["number"], "title": p["title"], "url": p["html_url"], "author": p["user"]["login"],
                    "association": p.get("author_association"), "draft": p.get("draft", False),
                    "head": p["head"]["sha"], "base": p["base"]["sha"], "files": changed})
    return prs


def merge_base(base, head):
    return gh(f"repos/{REPO}/compare/{base}...{head}")["merge_base_commit"]["sha"]


def fetch(sha, path):
    """The file's JSON at that commit, or None when it isn't there (a new or removed app)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(
                f"https://raw.githubusercontent.com/{REPO}/{sha}/{path}", headers=UA), timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


# ---- checks ----

def first(m):
    return (m or {}).get("versions", [{}])[0] if m and m.get("versions") else {}


def changes(old, new):
    """What the PR changes in one manifest, as short labels."""
    if old is None:
        return ["new app"]
    if new is None:
        return ["removed"]
    a, b = first(old), first(new)
    out = []
    for k, label in (("version", "version"), ("installer_url", "installer URL"), ("sha256", "SHA-256"),
                     ("default_categories", "categories"), ("upgrade_code", "upgrade code")):
        if a.get(k) != b.get(k):
            out.append(f"{label} {a.get(k)} → {b.get(k)}" if k == "version" else label)
    for q in ("exists", "patched"):
        if (a.get("queries") or {}).get(q) != (b.get("queries") or {}).get(q):
            out.append(f"{q} query")
    for ref, label in (("install_script_ref", "install script"), ("uninstall_script_ref", "uninstall script")):
        if (old.get("refs") or {}).get(a.get(ref)) != (new.get("refs") or {}).get(b.get(ref)):
            out.append(label)
    return out or ["no change to the current version"]


def row(check, ok, detail=""):
    """ok: True pass, False fail, "warn", None not checked."""
    return {"check": check, "ok": ok, "detail": detail}


def static(old, new):
    v = first(new)
    refs = new.get("refs") or {}
    rows = []
    missing = [r for r in ("install_script_ref", "uninstall_script_ref") if not (refs.get(v.get(r)) or "").strip()]
    rows.append(row("refs", not missing, ("unresolved: " + ", ".join(missing)) if missing else "install + uninstall scripts"))
    q = v.get("queries") or {}
    bad = [k for k in ("exists", "patched") if not re.match(r"(?is)\s*select\b", q.get(k) or "")]
    rows.append(row("queries", not bad, ("missing or not a SELECT: " + ", ".join(bad)) if bad else "exists + patched"))
    ov = first(old).get("version")
    if ov and v.get("version") and ov != v["version"]:
        back = R.vcmp(v["version"], ov) < 0
        rows.append(row("version", "warn" if back else True,
                        f"{ov} → {v['version']}" + (" goes backwards" if back else "")))
    return rows


def download(url, want, max_mb=MAX_MB, unpinned_ok=False):
    """row for the installer: downloads (streamed, hashed) and compares with the manifest's sha256. unpinned_ok: the
    PR didn't add the app or change its installer URL, so a no_check hash is the catalog's, not the PR's."""
    h, n = hashlib.sha256(), 0
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
            size = r.headers.get("Content-Length")
            if size and int(size) > max_mb << 20:
                return row("installer", None, f"{int(size) >> 20} MB, over prcheck.max_download_mb {max_mb}: not downloaded")
            for chunk in iter(lambda: r.read(1 << 20), b""):
                h.update(chunk)
                n += len(chunk)
                if n > max_mb << 20:
                    return row("installer", None, f"over prcheck.max_download_mb {max_mb}: stopped")
    except urllib.error.HTTPError as e:
        return row("installer", False, f"download failed: HTTP {e.code}")
    except Exception as e:
        return row("installer", False, f"download failed: {type(e).__name__}: {str(e)[:120]}")
    got, mb = h.hexdigest(), f"{n / (1 << 20):.1f} MB"
    if want == "no_check":
        return row("installer", True if unpinned_ok else "warn",
                   f"downloads ({mb}); sha256 is no_check, so the hash isn't pinned"
                   + (" (unchanged by this PR)" if unpinned_ok else ""))
    if got != want:
        return row("installer", False, f"SHA-256 mismatch ({mb}): manifest {want[:12]}…, download {got[:12]}…")
    return row("installer", True, f"downloads, SHA-256 matches ({mb})")


HOST_PASS = re.compile(r"^pass")
HOST_WARN = re.compile(r"^(flaky|environment|skipped)")


def host_row(h):
    """The draft's host-cycle row from prhost.py's result (or why there is none)."""
    if h is None:
        return row("host cycle", None, "pending: queued for the next host run")
    if isinstance(h, str):
        return row("host cycle", None, h)
    out = str(h.get("outcome") or "")
    where = f" ({h['where']})" if h.get("where") else ""
    if out == "running":
        return row("host cycle", None, f"didn't finish (attempt {h.get('attempt', 1)} of {MAX_ATTEMPTS}){where}")
    if HOST_PASS.match(out):
        return row("host cycle", True, f"install ×2, detect, inventory, uninstall: pass{where}")
    if out.startswith("findings"):
        return row("host cycle", False, f"{out}: " + "; ".join(h.get("findings") or [])[:400] + where)
    if HOST_WARN.match(out):
        return row("host cycle", "warn", out + ("; " + "; ".join(h["findings"])[:300] if h.get("findings") else "") + where)
    return row("host cycle", None, out + where)


def check_app(slug, old, new, dl=download, do_download=True, host=None):
    """{slug, changes, rows, verdict} for one changed manifest."""
    ch = changes(old, new)
    if new is None:
        return {"slug": slug, "changes": ch, "rows": [], "verdict": "removed"}
    rows = static(old, new)
    v = first(new)
    if do_download:
        same_url = old is not None and first(old).get("installer_url") == v.get("installer_url")
        rows.append(dl(v.get("installer_url"), v.get("sha256"), unpinned_ok=same_url))
    else:
        rows.append(row("installer", None, "not downloaded (--no-download)"))
    rows.append(host_row(host))
    return {"slug": slug, "changes": ch, "rows": rows, "verdict": verdict(rows)}


def verdict(rows):
    oks = [r["ok"] for r in rows]
    if False in oks:
        return "fail"
    if "warn" in oks:
        return "warn"
    return "pass"


# ---- draft ----

MARK = {True: "✅ PASS", False: "❌ FAIL", "warn": "⚠️ CHECK", None: "⏭️ NOT RUN"}
TITLE = {"fail": "❌", "warn": "⚠️", "pass": "✅"}


def pr_verdict(apps):
    vs = [a["verdict"] for a in apps if a["verdict"] != "removed"]
    return "fail" if "fail" in vs else "warn" if "warn" in vs else "pass"


def draft(pr, apps, build=None):
    v = pr_verdict(apps)
    fails = sum(a["verdict"] == "fail" for a in apps)
    cycled = any(r["check"] == "host cycle" and r["ok"] is not None for a in apps for r in a["rows"])
    head = {"fail": f"{fails} of {len(apps)} app(s) fail", "warn": "passes with notes",
            "pass": "passes" if cycled else "static checks pass"}[v]
    out = [f"<!-- DRAFT, not posted. fma-soak prcheck {datetime.datetime.now().isoformat(timespec='minutes')}, "
           f"head {pr['head'][:10]}{', instance ' + build if build else ''} -->",
           f"## FMA soak: #{pr['number']} {TITLE[v]} {head}", "",
           f"Checked each changed manifest at the PR head (`{pr['head'][:10]}`) against its merge base. "
           "The host cycle is the soak's own install → detect → inventory → uninstall cycle on a real host.", ""]
    for a in apps:
        out.append(f"**{a['slug']}** — {', '.join(a['changes'])}")
        for r in a["rows"]:
            out.append(f"- {MARK[r['ok']]} {r['check']}" + (f" — {r['detail']}" if r["detail"] else ""))
        out.append("")
    return "\n".join(out).rstrip() + "\n"


# ---- run ----

def load_state():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def host_result(pr, slug):
    app, plat = slug.split("/")
    try:
        return json.load(open(os.path.join(HOST_DIR, f"{pr['number']}-{pr['head'][:10]}-{app}_{plat}.json")))
    except (OSError, ValueError):
        return None


def trusted(pr):
    return pr.get("association") in TRUSTED


def host_done(h):
    """A host result that is final: anything but a run that didn't finish, unless it already had its tries."""
    return h is not None and (h.get("outcome") != "running" or h.get("attempt", 1) >= MAX_ATTEMPTS)


def check_pr(pr, do_download=True, dl=download, get=fetch, base_of=merge_base, redo_host=False):
    """redo_host (--force): drop this head's earlier host results, so the cycle runs again from attempt 1. True for
    every app, or a set of slugs (--app) for only those."""
    mb = base_of(pr["base"], pr["head"])
    apps = []
    for f in sorted(pr["files"], key=lambda f: f["path"]):
        app, plat = MANIFEST.match(f["path"]).groups()
        old = get(mb, f["path"]) if f["status"] != "added" else None
        new = get(pr["head"], f["path"]) if f["status"] != "removed" else None
        slug = f"{app}/{plat}"
        if not trusted(pr):
            h = f"not run: the PR's author isn't a fleetdm member or collaborator ({pr.get('association')})"
        elif plat not in HOST_PLATFORMS:
            h = f"not run: no {plat} host for PR checks is set up"
        else:
            if redo_host is True or (redo_host and slug in redo_host):
                try:
                    os.remove(os.path.join(HOST_DIR, f"{pr['number']}-{pr['head'][:10]}-{app}_{plat}.json"))
                except FileNotFoundError:
                    pass
            h = host_result(pr, slug)
        a = check_app(slug, old, new, dl, do_download, host=h)
        a["path"] = f["path"]
        a["host_pending"] = not isinstance(h, str) and new is not None and not host_done(h)
        apps.append(a)
    return apps


def priority(a):
    """Host-cycle order: new apps, then script/query/installer changes, then version-only bumps."""
    ch = " ".join(a["changes"])
    return 0 if "new app" in ch else 1 if re.search(r"script|query|installer URL|SHA-256|upgrade code", ch) else 2


def plan_items(checked, only=None):
    """[(pr, apps)] -> {"darwin": [...], "windows": [...]} for prhost.py, PER_RUN per platform, by priority. only: a
    set of slugs (--app); other pending apps wait for a later run."""
    out = {"darwin": [], "windows": []}
    cands = sorted(((priority(a), pr["number"], pr, a) for pr, apps in checked for a in apps
                    if a["host_pending"] and (not only or a["slug"] in only)),
                   key=lambda t: t[:2])
    for _, _, pr, a in cands:
        plat = a["slug"].split("/")[1]
        if len(out[plat]) < PER_RUN.get(plat, 0):
            out[plat].append({"pr": pr["number"], "head": pr["head"], "slug": a["slug"], "path": a["path"]})
    return out


def run(numbers=None, force=False, do_download=True, plan_out=None, only=None):
    """Checks each PR head not yet final, writes its draft, and (plan_out) the host-cycle plan. A head is final once
    every app it can host-cycle has a final host result; until then each run re-renders its draft."""
    st = load_state()
    prs = open_prs(numbers)
    print(f"{len(prs)} open PR(s) with manifest changes")
    checked = []
    for pr in prs:
        key = str(pr["number"])
        if not force and st.get(key, {}).get("head") == pr["head"] and not st[key].get("host_pending"):
            print(f"#{pr['number']}: head {pr['head'][:10]} already checked ({st[key]['verdict']})")
            continue
        apps = check_pr(pr, do_download, redo_host=(set(only) if only else True) if force else False)
        checked.append((pr, apps))
        v = pr_verdict(apps)
        os.makedirs(DRAFTS, exist_ok=True)
        p = os.path.join(DRAFTS, f"{pr['number']}.md")
        open(p, "w").write(draft(pr, apps, R.build()))
        st[key] = {"head": pr["head"], "verdict": v, "checked": datetime.datetime.now().isoformat(timespec="seconds"),
                   "title": pr["title"], "author": pr["author"], "association": pr["association"],
                   "apps": {a["slug"]: a["verdict"] for a in apps},
                   "host_pending": sorted(a["slug"] for a in apps if a["host_pending"]),
                   "detail": {"pr": {k: pr[k] for k in ("number", "head", "association")}, "apps": apps}}
        print(f"#{pr['number']} {pr['title'][:60]}: {v} ({len(apps)} app(s)) -> {os.path.relpath(p, R.WS)}")
    open_now = {str(p["number"]) for p in prs}
    if not numbers:  # closed or merged PRs leave the state; their drafts stay
        st = {k: v for k, v in st.items() if k in open_now}
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(st, open(STATE, "w"), indent=1)
    if plan_out:
        plan = plan_items(checked, set(only) if only else None)
        json.dump(plan, open(plan_out, "w"), indent=1)
        print(f"host plan: {len(plan['darwin'])} macOS, {len(plan['windows'])} Windows -> {plan_out}")
        return plan


def refresh():
    """After the host jobs: re-render the drafts of heads that were waiting on a host cycle, with the host results
    now on disk, from the checks stored at plan time (no second download). Clears host_pending as results land."""
    st = load_state()
    for key, e in st.items():
        if not e.get("host_pending") or not e.get("detail"):
            continue
        pr, apps = e["detail"]["pr"], e["detail"]["apps"]
        for a in apps:
            if a["slug"] not in e["host_pending"]:
                continue
            h = host_result(pr, a["slug"])
            a["rows"] = [r for r in a["rows"] if r["check"] != "host cycle"] + [host_row(h)]
            a["verdict"] = verdict(a["rows"])
            a["host_pending"] = not host_done(h)
        full = {"number": pr["number"], "head": pr["head"]}
        open(os.path.join(DRAFTS, f"{key}.md"), "w").write(draft(full, apps, R.build()))
        e.update(verdict=pr_verdict(apps), apps={a["slug"]: a["verdict"] for a in apps},
                 host_pending=sorted(a["slug"] for a in apps if a["host_pending"]),
                 refreshed=datetime.datetime.now().isoformat(timespec="seconds"))
        print(f"#{key}: {e['verdict']}" + (f", still waiting on {e['host_pending']}" if e["host_pending"] else ""))
    json.dump(st, open(STATE, "w"), indent=1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("refresh")
    for name in ("run", "plan"):
        r = sub.add_parser(name)
        r.add_argument("--pr", type=int, action="append")
        r.add_argument("--force", action="store_true")
        r.add_argument("--no-download", action="store_true")
        r.add_argument("--app", action="append", help="only this app (slug like zoom/darwin): with --force, only its "
                       "host cycle is redone; the plan holds only it")
        if name == "plan":
            r.add_argument("--out", required=True)
            r.add_argument("--github-output", help="also write darwin=N / windows=N here ($GITHUB_OUTPUT)")
    a = ap.parse_args()
    if a.cmd == "refresh":
        refresh()
        sys.exit(0)
    if a.app and any(not re.fullmatch(r"[a-z0-9@._-]+/(darwin|windows)", x) for x in a.app):
        sys.exit("--app takes a slug like zoom/darwin")
    plan = run(a.pr, a.force, not a.no_download, getattr(a, "out", None), a.app)
    if plan and getattr(a, "github_output", None):
        with open(a.github_output, "a") as f:
            f.write(f"darwin={len(plan['darwin'])}\nwindows={len(plan['windows'])}\n")
