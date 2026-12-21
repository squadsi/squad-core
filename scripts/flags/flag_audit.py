#!/usr/bin/env python3
"""flag_audit.py — inventory every SQ_* flag in services/agent/flags/registry.py.

For each flag: where production code reads it (file:line; the registry, tests,
docs and generated files excluded), its type/default, how it is read (env only /
env_or_flag with a feature_flags DB override / flags.is_on|get) and how many
test references set or mention it.

    python3 scripts/flags/flag_audit.py --json     # machine-readable dump on stdout
    python3 scripts/flags/flag_audit.py            # CSV on stdout

Read-only over the source tree.
"""
from __future__ import annotations

import csv
import io
import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
AGENT = ROOT / "services" / "agent"


def _load_registry() -> dict[str, dict]:
    """flags/registry.json since the cleanup; the pre-cleanup python dict as a fallback."""
    j = AGENT / "flags" / "registry.json"
    if j.exists():
        return json.loads(j.read_text())
    ns: dict = {}
    exec(compile((AGENT / "flags" / "registry.py").read_text(), "registry.py", "exec"), ns)  # noqa: S102
    return ns["FLAGS"]


FLAGS = _load_registry()

NAME_RE = re.compile(r"SQ_[A-Z0-9_]+")
_SKIP_PREFIXES = (
    "services/agent/flags/registry.py",
    "services/agent/flags/registry.json",
    "docs-site/",
    "docs/",
    "scripts/flags/",
    "THIRD_PARTY_NOTICES.md",
    "STATUS.md",
)
_TEXT_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".mjs", ".sh", ".yml", ".yaml", ".json",
                  ".toml", ".env", ".example", ".ini", ".conf", ".md", ""}


def _git_files() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return [p for p in out.stdout.splitlines() if p]


def _is_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    test_named = (name.startswith("test_") or name.endswith("_test.py")) and not path.startswith("services/agent/")
    return ("/tests/" in path or path.startswith("tests/") or test_named or "/e2e/" in path or "docker-compose.e2e" in path
            or "/bench/" in path or "conftest" in name or ".test." in name)


def _read_kind(line: str, flag: str) -> str:
    if f'env_or_flag("{flag}"' in line or f"env_or_flag('{flag}'" in line:
        return "env+db"
    if re.search(rf"(is_on|flags\.get|_flags\.get|flag_service\.get)\(\s*[\"']{flag}", line):
        return "db"
    if "getenv" in line or "environ" in line:
        return "env"
    return "ref"


def scan() -> dict[str, dict]:
    readers: dict[str, list[str]] = {k: [] for k in FLAGS}
    kinds: dict[str, set[str]] = {k: set() for k in FLAGS}
    tests: dict[str, list[str]] = {k: [] for k in FLAGS}
    for path in _git_files():
        if path.startswith(_SKIP_PREFIXES) or "node_modules" in path:
            continue
        suffix = pathlib.Path(path).suffix
        if suffix not in _TEXT_SUFFIXES:
            continue
        try:
            text = (ROOT / path).read_text()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        if "SQ_" not in text:
            continue
        test = _is_test(path)
        for i, line in enumerate(text.splitlines(), 1):
            for m in NAME_RE.finditer(line):
                name = m.group(0)
                if name not in FLAGS:
                    continue
                if test:
                    tests[name].append(f"{path}:{i}")
                else:
                    readers[name].append(f"{path}:{i}")
                    kinds[name].add(_read_kind(line, name))
    out = {}
    for k, meta in FLAGS.items():
        out[k] = {
            "flag": k,
            "type": meta.get("type"),
            "default": meta.get("default"),
            "category": meta.get("category", ""),
            "readers": readers[k],
            "reader_files": sorted({r.rsplit(":", 1)[0] for r in readers[k]}),
            "read_kind": ",".join(sorted(kinds[k])) or "-",
            "test_refs": tests[k],
        }
    return out


# ── classification of the INHERITED registry (snapshot audit, step 1) ─────────
# HOSTED-ONLY: the hosted Squad's AWS / CodeBuild / S3 / Coolify / billing / chat-vendor /
# self-improvement plumbing — squad-core never runs it (no cloud account, no billing, no
# vendor bots in core).
HOSTED_ONLY = {
    "SQ_CODEBUILD_SERVICE_ROLE_ARN", "SQ_CODEBUILD_SOURCE_BUCKET", "SQ_JOURNEY_CODEBUILD",
    "SQ_JOURNEY_CODEBUILD_CAP_MIN", "SQ_VISUAL_REVIEW_CODEBUILD", "SQ_BUILD_OOM_OFFLOAD",
    "SQ_EF_TIMEOUT_OFFLOAD", "SQ_GOAL_RUN_S3_BUCKET", "SQ_PUSH_MANIFEST_BUCKET",
    "SQ_PUSH_MANIFEST_ENABLED", "SQ_COOLIFY_NATIVE", "SQ_JOURNEY_AWS_REGION", "SQ_SISA",
    "SQ_SISA_BRANCH", "SQ_SISA_DISPATCH_TOKEN", "SQ_SISA_EXECUTE", "SQ_SISA_REPO",
    "SQ_SISA_SEND_RECEIPT", "SQ_SISA_SKIP_UNDIAGNOSABLE", "SQ_SISA_WORKFLOW", "SQ_SELF_DEV",
    "SQ_SINGLE_AGENT_ROLE_ARN", "SQ_BILLING_FAIL_OPEN", "SQ_PRICING_V2", "SQ_WAITLIST_ENABLED",
    "SQ_PLATFORM_TENANT_ID", "SQ_BAILEYS_BOT_PHONES", "SQ_ALLOW_EMPTY_WA_SECRET",
    "SQ_SLACK_SOCKET_MODE", "SQ_SLACK_TENANT_ALLOWLIST", "SQ_APPROVER_SLACK_DM", "SQ_OPS_PHONE",
    "SQ_SQUAD_BOT_LOGIN", "SQ_TENANT_PAT_WRITES", "SQ_CHAT_BUTTONS_WA", "SQ_PROJECT_PING_CLEANUP",
}
# OPERATOR: settings a squad-core operator legitimately sets (.env.example + the self-host
# settings added by squad-core + security switches an operator must be able to see).
OPERATOR = {
    "SQ_CHANNELS", "SQ_CHANNEL_WEBHOOK_SECRET", "SQ_CHANNEL_WEBHOOK_URL", "SQ_DEFAULT_MODEL",
    "SQ_DEFAULT_MODEL_PROVIDER", "SQ_DIRECT_ONLY_FAMILIES", "SQ_EMBEDDINGS_API_KEY",
    "SQ_EMBEDDINGS_BASE_URL", "SQ_EMBEDDINGS_MODEL", "SQ_EMBEDDINGS_PROVIDER", "SQ_EMBEDDINGS_DIM",
    "SQ_ENTITLEMENTS_MODULE", "SQ_EXTRA_ROUTERS", "SQ_MODEL_FALLBACK", "SQ_MODEL_FAMILY_ROUTING",
    "SQ_CROSS_MODEL_RETRY", "SQ_OPS_NOTIFY_TO", "SQ_WEB_OUTBOX_SIZE", "SQ_WEB_OUTBOX_REDIS",
    "SQ_OPERATOR_EMAIL", "SQ_OPERATOR_NAME", "SQ_DEFAULT_TENANT_ID", "SQ_GIT_HOST",
    "SQ_LOCAL_GIT_ROOT", "SQ_MODELS_FILE", "SQ_MODEL_CAPS_UNKNOWN", "SQ_TELEMETRY",
    "SQ_TELEMETRY_ENDPOINT", "SQ_BUILDER_TOKEN", "SQ_BROWSER_TOKEN", "SQ_BROWSER_TOKEN_FILE",
    "SQ_SUPER_ADMIN_EMAILS", "SQ_METRICS_TOKEN", "SQ_GRAFANA_WEBHOOK_TOKEN",
    "SQ_INTEGRATION_SECRET_KEY", "SQ_GITHUB_INSTALL_STATE_SECRET", "SQ_STREAM_SECRET",
    "SQ_ALLOW_UNSIGNED_WEBHOOKS", "SQ_ALLOW_INSECURE_ADMIN_JWT", "SQ_USER_DISPLAY_TZ",
    "SQ_VISUAL_REVIEW_MODEL", "SQ_ENFORCE_COST_CAP", "SQ_BUILDER_LOCAL_FALLBACK",
    "SQ_BUILDER_ALLOW_ROOT_RUN", "SQ_ENABLE_DANGEROUS_OPS", "SQ_DISABLE_STATIC_ADMIN_TOKEN",
    "SQ_VERBOSE_LLM",
}
_SWITCH_VALUES = {"on", "off", "true", "false", "1", "0", "yes", "no", "shadow", "enforce", "apply", "strict"}


def classify(d: dict) -> str:
    k = d["flag"]
    if not d["readers"]:
        return "DEAD"
    if k in HOSTED_ONLY:
        return "HOSTED-ONLY"
    if k in OPERATOR:
        return "OPERATOR"
    dv = d["default"]
    if isinstance(dv, bool) or (isinstance(dv, str) and dv.strip().lower() in _SWITCH_VALUES):
        return "SETTLED"
    return "INTERNAL-TUNING"


_OFF_WORDS = re.compile(r"[\"'](off|0|false|no)[\"']|\bFalse\b", re.I)
_ON_WORDS = re.compile(r"[\"'](on|1|true|yes)[\"']|\bTrue\b", re.I)


def alt_exercised(d: dict) -> bool:
    """Does any test line mentioning the flag set a non-default value? (heuristic)"""
    dv = str(d["default"]).lower()
    want = _OFF_WORDS if dv in ("on", "true", "1", "yes") else _ON_WORDS if dv in ("off", "false", "0", "no") else None
    if want is None:
        return bool(d["test_refs"])
    for ref in d["test_refs"]:
        path, line = ref.rsplit(":", 1)
        try:
            text = (ROOT / path).read_text().splitlines()[int(line) - 1]
        except (OSError, IndexError):
            continue
        if want.search(text):
            return True
    return False


_GATED = re.compile(r"codebuild|coolify|sisa|s3|aws|bedrock|billing|pricing|waitlist|slack|telegram|whatsapp|baileys", re.I)


def write_reports(data: dict, md_path: pathlib.Path, csv_path: pathlib.Path, rev: str) -> dict:
    rows = []
    for k in sorted(data):
        d = data[k]
        cls = classify(d)
        gated = sorted({f for f in d["reader_files"] if _GATED.search(f)} | ({k} if _GATED.search(k) else set()))
        rows.append({
            "flag": k, "class": cls, "type": d["type"], "default": "" if d["default"] is None else str(d["default"]),
            "read_kind": d["read_kind"], "db_override": "yes" if ("db" in d["read_kind"]) else "no",
            "readers": len(d["readers"]),
            "reader_locations": " ".join(d["readers"][:6]) + (" …" if len(d["readers"]) > 6 else ""),
            "test_refs": len(d["test_refs"]), "alt_value_in_tests": "yes" if alt_exercised(d) else "no",
            "hosted_signal": " ".join(gated),
        })
    with csv_path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["class"]] = counts.get(r["class"], 0) + 1
    order = ["DEAD", "HOSTED-ONLY", "SETTLED", "OPERATOR", "INTERNAL-TUNING"]
    md = [f"# SQ_* flag audit — inherited registry (snapshot of main @ {rev})", "",
          "Generated by `scripts/flags/flag_audit.py --write` (read-only scan). Full per-flag data:",
          f"[`{csv_path.name}`]({csv_path.name}) (readers as file:line, read kind, test references).", "",
          f"**{len(rows)} flags** in `services/agent/flags/registry.py`, **0** with a description, **0** with an expiry.", "",
          "| Class | Count | Meaning | Action (step 2) |", "|---|---|---|---|"]
    meaning = {
        "DEAD": ("no production code reads it (registry, tests and docs excluded)", "delete the entry"),
        "HOSTED-ONLY": ("read only by the hosted Squad's cloud / billing / vendor plumbing (CodeBuild, S3, Coolify, "
                        "SISA, billing, Slack/WhatsApp specifics)", "delete the flag AND the code path it gates"),
        "SETTLED": ("kill switch / rollout toggle (on/off/shadow/apply…); squad-core only ever runs the default",
                    "inline the default branch, delete the other branch, the flag and its legacy tests"),
        "OPERATOR": ("a setting a self-hosting operator legitimately sets",
                     "keep; document with description + allowed values"),
        "INTERNAL-TUNING": ("threshold / timeout / budget / path / model knob developers may tune",
                            "keep as internal; one-line description"),
    }
    for c in order:
        md.append(f"| {c} | {counts.get(c, 0)} | {meaning[c][0]} | {meaning[c][1]} |")
    md += ["", "CSV columns: `read_kind` = env (os.getenv) / env+db (`env_or_flag`: env, then a",
           "`feature_flags` row, user/tenant/global) / db (`flags.is_on` / `flags.get`) / ref (named via a constant);",
           "`db_override` = a `feature_flags` row can change it at runtime; `alt_value_in_tests` = some test sets a",
           "non-default value (heuristic) — for SETTLED flags those are the legacy-branch tests removed with the flag;",
           "`hosted_signal` = reader paths / names pointing at hosted-only infrastructure.", ""]
    for c in order:
        names = [r for r in rows if r["class"] == c]
        md += [f"## {c} ({len(names)})", ""]
        if c in ("DEAD", "HOSTED-ONLY", "OPERATOR"):
            md += [f"- `{r['flag']}` (default `{r['default'] or '—'}`; readers: {r['readers']})" for r in names]
        else:
            md.append(", ".join(f"`{r['flag']}`" for r in names))
        md.append("")
    md_path.write_text("\n".join(md) + "\n")
    return counts


def main() -> int:
    data = scan()
    if "--json" in sys.argv:
        json.dump(data, sys.stdout, indent=1, default=str)
        return 0
    if "--write" in sys.argv:
        rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                             text=True).stdout.strip()
        out = ROOT / "docs" / "status"
        print(json.dumps(write_reports(data, out / "flags-audit.md", out / "flags-audit.csv", rev)))
        return 0
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["flag", "type", "default", "read_kind", "reader_count", "reader_files", "test_refs"])
    for k in sorted(data):
        d = data[k]
        w.writerow([k, d["type"], d["default"], d["read_kind"], len(d["readers"]),
                    " ".join(d["reader_files"]), len(d["test_refs"])])
    sys.stdout.write(buf.getvalue())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
