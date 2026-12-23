"""First-run admin bootstrap (squad-core).

    python -m tools.first_run admin-token [--name NAME] [--scope super_admin]
        Generates a per-tool admin service token, stores ONLY its SHA-256 in
        the database (admin_service_tokens) and prints the token once. Send it
        as the X-Admin-Token header (CLI / scripts / the admin UI login).

    python -m tools.first_run use-model --provider PROVIDER_ID --model MODEL [--stages all|s1,s2]
        Point every stage (or the listed ones) at ONE model of a provider you
        configured (e.g. --provider openai_direct --model gpt-4.1-mini). Replaces
        the stage chains (single entry, no fallback). Shows the old rows first.

    python -m tools.first_run preset list | show NAME | apply NAME
        Model presets (model_presets/presets.json): cheapest, best-quality,
        all-chinese, fully-local, deepseek-pro, claude, claude-plan-deepseek-code,
        claude-opus-plan. apply points every stage at the preset's
        models; it exits 1 (setup NOT finished) while any stage is unusable
        (provider key missing, provider disabled) and lists those stages.
        It then makes ONE tiny live call per preset model (sent like the stages
        send it) and exits 1 when a model rejects it; --no-smoke skips that.

    python -m tools.first_run operator --email you@example.com [--name NAME]
        Creates the first operator (role owner, conversation web:<id>) - same
        as "squad admin create" / SQ_OPERATOR_EMAIL.

    python -m tools.first_run github-install [--installation-id N]
        Lists the installations of YOUR GitHub App (authenticated as the App with
        GITHUB_APP_ID + the private key) and, with --installation-id, binds that
        installation to the workspace. Use it when the App was installed before
        (or without OAuth): the browser connect flow cannot prove ownership of a
        pre-existing installation, but whoever holds the App's private key owns it.

    python -m tools.first_run check
        Prints the setup checklist (same as GET /api/setup/status); exits 1
        until every step is done - including a usable model for every stage.

Super-admins who log in with OAuth are configured with SQ_SUPER_ADMIN_EMAILS
(comma-separated). There is no default — nobody is a super-admin until you
set it.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys


def _admin_token(name: str, scope: str, days: int | None) -> int:
    from security import admin_credentials as ac

    tok = ac.SERVICE_PREFIX + secrets.token_urlsafe(32)
    argv = ["register", "--name", name, "--scope", scope, "--sha256", ac.token_sha256(tok)]
    if days:
        argv += ["--expires-days", str(days)]
    rc = ac._cli(argv)
    if rc != 0:
        print("could not register the token (is the database reachable and migrated?)", file=sys.stderr)
        return rc
    print(tok)
    print("^ store this now; it is shown only once (send it as X-Admin-Token).", file=sys.stderr)
    return 0


def _use_model(provider: str, model: str, stages: str) -> int:
    import db

    with db.get_cursor() as cur:
        cur.execute("SELECT provider_id, kind, enabled FROM llm_providers WHERE provider_id = %s", (provider,))
        row = cur.fetchone()
        if not row:
            print(f"unknown provider_id {provider!r} (see Admin -> Models -> Providers)", file=sys.stderr)
            return 2
        if stages == "all":
            import model_setup

            cur.execute("SELECT DISTINCT stage FROM stage_model_config ORDER BY stage")
            names = sorted(set(model_setup.all_stages()) | {r["stage"] for r in cur.fetchall()})
        else:
            names = [s.strip() for s in stages.split(",") if s.strip()]
        for st in names:
            cur.execute("DELETE FROM stage_model_config WHERE stage = %s", (st,))
            cur.execute(
                "INSERT INTO stage_model_config (stage, priority, model_id, provider, provider_id, enabled, notes) "
                "VALUES (%s, 1, %s, %s, %s, TRUE, 'tools.first_run use-model')",
                (st, model, row["kind"], provider))
    try:
        from v2 import stage_models

        stage_models.invalidate_cache() if hasattr(stage_models, "invalidate_cache") else None
    except Exception as e:  # noqa: BLE001 - the 60 s cache expires anyway
        print(f"(stage cache not invalidated: {type(e).__name__})", file=sys.stderr)
    print(f"{len(names)} stages -> {provider}:{model}")
    return 0


def _print_coverage(cov: dict) -> None:
    for st, v in cov["stages"].items():
        mark = "ok " if v["usable"] else "-- "
        print(f"  {mark}{st:26s} {v['model'] or v['error']}")
    if cov["missing"]:
        print(f"{len(cov['missing'])} stage(s) have no usable model: {', '.join(cov['missing'])}", file=sys.stderr)
        print("setup is NOT finished - pick a preset (python -m tools.first_run preset apply cheapest) "
              "or set the missing API key(s) in .env", file=sys.stderr)


def _preset(action: str, name: str, smoke: bool = True) -> int:
    import model_setup as ms

    if action == "list":
        for n, p in ms.presets().items():
            print(f"{n:14s} {p['description']}  keys: {', '.join(p['keys']) or 'none'}")
        return 0
    if action == "show":
        for stage, pid, model in ms.preset_rows(name):
            pr = ms.price(f"{pid}/{model}")
            print(f"  {stage:26s} {pid}/{model}  USD {pr.get('input')}/{pr.get('output')} per 1M")
        return 0
    res = ms.apply_preset(name)
    print(f"preset {name}: {res['stages']} stages -> {', '.join(res['providers'])}")
    if res["missing_keys"]:
        print(f"missing API key env: {', '.join(res['missing_keys'])}", file=sys.stderr)
    cov = ms.coverage()
    _print_coverage(cov)
    if not smoke or not cov["complete"]:
        return 0 if cov["complete"] else 1
    # «ok» above only means the model RESOLVES; one tiny live call per model proves it answers
    # the way the stages call it (a model that rejects temperature=0 used to pass here).
    failed = 0
    for r in ms.smoke_check(name):
        if r["ok"]:
            print(f"  smoke ok   {r['ref']}  ({len(r['stages'])} stage(s))")
        else:
            failed += 1
            print(f"  smoke FAIL {r['ref']}  stages: {', '.join(r['stages'])}  - {r['error']}", file=sys.stderr)
    if failed:
        print(f"{failed} model(s) of preset {name} failed the smoke call - those stages will fail; "
              "fix the provider / model (or skip the check with --no-smoke)", file=sys.stderr)
        return 1
    return 0


def _app_installations() -> list[dict]:
    """GET /app/installations as the App (JWT from GITHUB_APP_ID + private key)."""
    import httpx

    from api.github_app import generate_app_jwt

    resp = httpx.get(
        "https://api.github.com/app/installations",
        params={"per_page": 100},
        headers={
            "Authorization": f"Bearer {generate_app_jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"GitHub answered {resp.status_code}: {resp.text[:200]}")
    return list(resp.json() or [])


def _github_install(installation_id: int | None) -> int:
    from datetime import datetime, timezone

    import operators
    from api.github_app import _save_installation

    try:
        items = _app_installations()
    except Exception as e:  # noqa: BLE001 - shown to the operator, exit 2
        detail = getattr(e, "detail", "") or str(e)
        print(f"cannot list the App's installations: {type(e).__name__}: {str(detail)[:200]} "
              "(check GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_FILE)", file=sys.stderr)
        return 2
    if not items:
        print("the App has no installations - install it on your repositories first "
              "(https://github.com/apps/<GITHUB_APP_NAME>/installations/new)", file=sys.stderr)
        return 1
    for it in items:
        acc = it.get("account") or {}
        print(f"  {it.get('id')}  {acc.get('login')} ({acc.get('type')})  repositories: "
              f"{it.get('repository_selection')}")
    if installation_id is None:
        print("bind one with: python -m tools.first_run github-install --installation-id N", file=sys.stderr)
        return 0
    match = next((it for it in items if int(it.get("id") or 0) == int(installation_id)), None)
    if not match:
        print(f"{installation_id} is not an installation of this App (listed above)", file=sys.stderr)
        return 2
    acc = match.get("account") or {}
    tenant_id = operators._tenant_id()
    _save_installation(tenant_id, {
        "installation_id": int(installation_id),
        "account_login": acc.get("login", "unknown"),
        "account_type": acc.get("type", "User"),
        "installed_at": datetime.now(timezone.utc).isoformat(),
    })
    print(f"installation {installation_id} ({acc.get('login')}) bound to {tenant_id}")
    # the repos are clonable now: the first code index of every registered project starts at once
    from indexer import first_index
    n = asyncio.run(first_index.kick_unindexed())
    if n:
        print(f"first code index queued for {n} project(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m tools.first_run")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("admin-token")
    a.add_argument("--name", default="first-admin")
    a.add_argument("--scope", default="super_admin", choices=["read", "super_admin", "webhook"])
    a.add_argument("--expires-days", type=int, default=None)
    u = sub.add_parser("use-model")
    u.add_argument("--provider", required=True)
    u.add_argument("--model", required=True)
    u.add_argument("--stages", default="all")
    pr = sub.add_parser("preset")
    pr.add_argument("action", choices=["list", "show", "apply"])
    pr.add_argument("name", nargs="?", default="")
    pr.add_argument("--no-smoke", action="store_true",
                    help="apply: skip the one-call smoke check per preset model")
    o = sub.add_parser("operator")
    o.add_argument("--email", required=True)
    o.add_argument("--name", default="")
    g = sub.add_parser("github-install")
    g.add_argument("--installation-id", type=int, default=None)
    sub.add_parser("check")
    args = p.parse_args(argv)
    if args.cmd == "github-install":
        return _github_install(args.installation_id)
    if args.cmd == "use-model":
        return _use_model(args.provider, args.model, args.stages)
    if args.cmd == "admin-token":
        return _admin_token(args.name, args.scope, args.expires_days)
    if args.cmd == "preset":
        if args.action != "list" and not args.name:
            p.error("preset show/apply needs a NAME")
        return _preset(args.action, args.name, smoke=not args.no_smoke)
    if args.cmd == "operator":
        import operators

        user, created = operators.ensure_operator(args.email, args.name)
        print(f"operator {user.get('email')} ({user['id']}) {'created' if created else 'already exists'}")
        return 0
    # `check` prints machine-readable JSON on stdout: every log line / print() of the checks goes to stderr
    import contextlib

    out = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        from api.setup import setup_status

        st = asyncio.run(setup_status())
    print(json.dumps(st, indent=2), file=out)
    return 0 if st.get("complete") else 1


if __name__ == "__main__":
    raise SystemExit(main())
