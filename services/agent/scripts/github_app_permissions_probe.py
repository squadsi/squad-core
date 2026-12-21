"""scripts/github_app_permissions_probe.py — READ-ONLY GitHub App permission probe.

Lists every installation of the Squad GitHub App and, for each one, what
it is allowed to do — so an operator can see at a glance whether the owner of
an org (e.g. Acme) has accepted the Checks / Statuses permissions the
contract check posts with (docs/ops/github-app-permissions.md). Squad does
not request Administration and never touches branch protection.

For each installation it prints: account, installation id, repository
selection, permissions (checks / statuses highlighted), and
the PENDING permission update — the permissions the App requests (GET /app)
that this installation has not accepted yet. Then, for each managed repo
(repos of Squad projects in the DB, plus any --repo given), it reads the
repo and its default-branch summary (GET only) — informational.

It NEVER writes to GitHub or the DB. The only non-GET call is minting a
short-lived installation token (POST /app/installations/{id}/access_tokens),
which is how a GitHub App reads repo data at all; it changes nothing.

Usage (inside the agent container — needs GITHUB_APP_ID + private key env):

    python /app/scripts/github_app_permissions_probe.py
    python /app/scripts/github_app_permissions_probe.py --repo Acme/backend --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

API = "https://api.github.com"
FOCUS = ("checks", "statuses", "contents", "pull_requests", "metadata")
_RANK = {"none": 0, "read": 1, "write": 2, "admin": 3}


def _h(auth: str) -> dict:
    return {"Authorization": auth, "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def pending_update(requested: dict, granted: dict) -> dict:
    """PURE: permissions the App requests above what the installation granted
    (= the update the account owner still has to accept)."""
    out = {}
    for k, want in (requested or {}).items():
        have = (granted or {}).get(k, "none")
        if _RANK.get(str(want), 0) > _RANK.get(str(have), 0):
            out[k] = {"requested": want, "granted": have}
    return out


def managed_repos_from_db() -> list:
    """owner/repo of every Squad project (read-only SELECT). [] without a DB."""
    if not os.getenv("DATABASE_URL"):
        return []
    try:
        import db  # noqa: PLC0415
        from v2.contracts.app_permissions import normalize_repo  # noqa: PLC0415
        out = set()
        for row in db.fetch_all("SELECT repos FROM projects") or []:
            repos = row.get("repos")
            if isinstance(repos, str):
                repos = json.loads(repos)
            for v in (repos or {}).values() if isinstance(repos, dict) else []:
                if normalize_repo(v):
                    out.add(normalize_repo(v))
        return sorted(out)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("db lookup failed: %s\n" % e)
        return []


def _paged(client, url: str, headers: dict, key: str = "") -> list:
    items, page = [], 1
    while True:
        r = client.get(url, headers=headers, params={"per_page": 100, "page": page})
        if r.status_code != 200:
            raise RuntimeError("GET %s -> %s %s" % (url, r.status_code, r.text[:200]))
        data = r.json()
        chunk = data.get(key, []) if key else data
        items.extend(chunk)
        if len(chunk) < 100:
            return items
        page += 1


def probe_repo(client, repo: str, token_headers: dict) -> dict:
    """GET repo + GET default-branch summary (no protection API). Never writes."""
    r = client.get(API + "/repos/" + repo, headers=token_headers)
    if r.status_code != 200:
        return {"repo": repo, "repo_read": r.status_code}
    branch = r.json().get("default_branch") or "main"
    b = client.get("%s/repos/%s/branches/%s" % (API, repo, branch), headers=token_headers)
    contexts = []
    if b.status_code == 200:
        rsc = ((b.json() or {}).get("protection") or {}).get("required_status_checks") or {}
        contexts = rsc.get("contexts") or [c.get("context") for c in rsc.get("checks") or []]
    return {"repo": repo, "default_branch": branch, "branch_read": b.status_code,
            "required_contexts": contexts}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", action="append", default=[], help="owner/repo to probe (repeatable)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)

    import httpx  # noqa: PLC0415

    from api.github_app import generate_app_jwt  # noqa: PLC0415

    app_h = _h("Bearer " + generate_app_jwt())
    report = {"app": {}, "installations": []}
    wanted = sorted({r.strip().lower() for r in args.repo if r.strip()} | set(managed_repos_from_db()))
    with httpx.Client(timeout=20) as client:
        a = client.get(API + "/app", headers=app_h)
        app = a.json() if a.status_code == 200 else {}
        report["app"] = {"id": app.get("id"), "slug": app.get("slug"), "name": app.get("name"),
                         "owner": (app.get("owner") or {}).get("login"),
                         "requested_permissions": app.get("permissions") or {}}
        for inst in _paged(client, API + "/app/installations", app_h):
            acct = (inst.get("account") or {}).get("login", "")
            perms = inst.get("permissions") or {}
            row = {"account": acct, "account_type": (inst.get("account") or {}).get("type"),
                   "installation_id": inst.get("id"),
                   "repository_selection": inst.get("repository_selection"),
                   "suspended_at": inst.get("suspended_at"),
                   "permissions": perms,
                   "focus": {k: perms.get(k, "none") for k in FOCUS},
                   "pending_permission_update": pending_update(report["app"]["requested_permissions"], perms),
                   "repos": []}
            mine = [r for r in wanted if r.split("/")[0] == acct.lower()]
            if mine:
                t = client.post("%s/app/installations/%s/access_tokens" % (API, inst.get("id")), headers=app_h)
                if t.status_code == 201:
                    th = _h("token " + t.json()["token"])
                    row["repos"] = [probe_repo(client, r, th) for r in mine]
                else:
                    row["repos"] = [{"repo": r, "error": "token %s" % t.status_code} for r in mine]
            report["installations"].append(row)

    if args.json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 0
    w = sys.stdout.write
    ap_ = report["app"]
    w("App: %s (slug=%s, id=%s, owner=%s)\n" % (ap_["name"], ap_["slug"], ap_["id"], ap_["owner"]))
    w("App requests: %s\n\n" % json.dumps(ap_["requested_permissions"], sort_keys=True))
    for row in report["installations"]:
        w("== %s (%s) installation=%s selection=%s%s\n" % (
            row["account"], row["account_type"], row["installation_id"], row["repository_selection"],
            " SUSPENDED" if row["suspended_at"] else ""))
        w("   " + "  ".join("%s=%s" % kv for kv in row["focus"].items()) + "\n")
        pend = row["pending_permission_update"]
        w("   pending update: %s\n" % (json.dumps(pend, sort_keys=True) if pend else "none (all requested permissions granted)"))
        for r in row["repos"]:
            w("   - %s\n" % json.dumps(r, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
