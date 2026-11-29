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
  host cycle   install -> exists query -> uninstall -> leftovers on one host per platform, from the PR's own installer
               and scripts uploaded as a custom package (qa.fleetdm.com reads manifests from maintained-apps.fleetdm.com
               for every fleet, so a PR's manifest can't reach it as an FMA). Step 2: not built yet, shown as pending.

Nothing is posted anywhere. The verdict is a draft (results/prs/<PR>.md) for a person to read and paste or not; a
head commit already checked is skipped until the PR gets a new one (results/state/prs.json).

  python3 prcheck.py run                      every open PR with manifest changes
  python3 prcheck.py run --pr 60108 --force   one PR, again even if its head was checked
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


def check_app(slug, old, new, dl=download, do_download=True):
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
    rows.append(row("host cycle", None, "pending: phase 5 step 2"))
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
    head = {"fail": f"{fails} of {len(apps)} app(s) fail", "warn": "passes with notes", "pass": "static checks pass"}[v]
    out = [f"<!-- DRAFT, not posted. fma-soak prcheck {datetime.datetime.now().isoformat(timespec='minutes')}, "
           f"head {pr['head'][:10]}{', instance ' + build if build else ''} -->",
           f"## FMA soak: #{pr['number']} {TITLE[v]} {head}", "",
           f"Checked each changed manifest at the PR head (`{pr['head'][:10]}`) against its merge base. "
           "Host cycle (install → detect → uninstall on a real host) is not run yet.", ""]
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


def check_pr(pr, do_download=True, dl=download, get=fetch, base_of=merge_base):
    mb = base_of(pr["base"], pr["head"])
    apps = []
    for f in sorted(pr["files"], key=lambda f: f["path"]):
        app, plat = MANIFEST.match(f["path"]).groups()
        old = get(mb, f["path"]) if f["status"] != "added" else None
        new = get(pr["head"], f["path"]) if f["status"] != "removed" else None
        apps.append(check_app(f"{app}/{plat}", old, new, dl, do_download))
    return apps


def run(numbers=None, force=False, do_download=True):
    st = load_state()
    prs = open_prs(numbers)
    print(f"{len(prs)} open PR(s) with manifest changes")
    for pr in prs:
        key = str(pr["number"])
        if not force and st.get(key, {}).get("head") == pr["head"]:
            print(f"#{pr['number']}: head {pr['head'][:10]} already checked ({st[key]['verdict']})")
            continue
        apps = check_pr(pr, do_download)
        v = pr_verdict(apps)
        os.makedirs(DRAFTS, exist_ok=True)
        p = os.path.join(DRAFTS, f"{pr['number']}.md")
        open(p, "w").write(draft(pr, apps, R.build()))
        st[key] = {"head": pr["head"], "verdict": v, "checked": datetime.datetime.now().isoformat(timespec="seconds"),
                   "title": pr["title"], "author": pr["author"], "association": pr["association"],
                   "apps": {a["slug"]: a["verdict"] for a in apps}}
        print(f"#{pr['number']} {pr['title'][:60]}: {v} ({len(apps)} app(s)) -> {os.path.relpath(p, R.WS)}")
    open_now = {str(p["number"]) for p in prs}
    if not numbers:  # closed or merged PRs leave the state; their drafts stay
        st = {k: v for k, v in st.items() if k in open_now}
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(st, open(STATE, "w"), indent=1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--pr", type=int, action="append")
    r.add_argument("--force", action="store_true")
    r.add_argument("--no-download", action="store_true")
    a = ap.parse_args()
    run(a.pr, a.force, not a.no_download)
