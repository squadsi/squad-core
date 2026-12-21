"""Surface OUT-OF-REPO requirements Squad can't perform (2026-08-06).

Incident (SCORM, spec_f453 → Studyportal #153): Squad's own delivered code
carried a comment — "A CloudFront behavior on the Studyportal distribution MUST
forward /api/scorm/proxy/* to the v1.example-academy.test origin" — i.e. the fix
DEPENDS on a manual AWS/CloudFront change Squad can't make. But that requirement
was BURIED in a `//` comment, the spec reported "completed", and the bug stayed
live; the next spec then spun for an hour + asked a dumb clarify. Founder: "لو
قرأ سكواد الملفات صح راح يبين" — the clue was in the repo (its own comment,
environment.ts, deploy.yml).

This scans the DELIVERED diff for external-dependency language so finalize can
SURFACE it to the customer ("⚠️ Action required on your side — I can't do this,
it's outside the code") instead of hiding it. A fix that's only half-completable
in-repo is not silently "completed". Pure; never raises.

Flag `external_action_surface`: off | shadow
(log) | on (the customer block). Default **on** since 2026-11-09 (flagship3, Alex) — after
the precision pass below; rollback = off / shadow (env or flag store, no restart).

Precision (flagship3 2026-11-09; 14-day shadow replay: 5 detections, ~half noise —
ACA.Services.Tests/...IntegrationTests.cs, tools/FunnelPagesCheck/Program.cs). A finding
reaches the customer ONLY when (qualify()):
  1. its file is real product code: not a test file / test project (v2.test_policy),
     not under tools/ / samples / examples, not a sample or dev-only config
     (appsettings.Development.json, launchSettings.json, .env.example, docker-compose.override
     …), AND
  2. there is EVIDENCE: the delivered diff READS a new config key in code (C# Configuration[..]
     / GetSection / GetValue / Configure<XSettings> / SectionName, os.getenv / os.environ /
     config(..), process.env / import.meta.env …) that the finding is linked to (the key is
     named on the finding's line or in that file, or the file declares <Key>Settings/Options),
     AND that key is NOT set in the repo's own config files at the PR head (a non-empty,
     non-placeholder value; dev-only/sample files don't count) nor referenced from a secret
     store (GitHub Actions secrets.X, .ebextensions option_settings, secretsmanager /
     ssm / Key Vault references).
The customer block (final_block): composed in English, one line per action
(`file` · why), rendered in the request's stored language (card_sentences slots),
inside the ONE result card in the request thread.
"""
from __future__ import annotations

import os as _os
import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.external_action")

DEFAULT_STATE = "on"

# Out-of-repo dependency markers. Each: (label, compiled regex). Matched against
# ADDED diff lines (comments + strings) — the place Squad documents "you must …".
_PATTERNS: list[tuple[str, "re.Pattern"]] = [
    ("CloudFront/CDN routing", re.compile(
        r"cloudfront|cdn\b|cache behavior|distribution.*(origin|behavior)|"
        r"must forward|forward .*/api|origin request policy", re.I)),
    ("DNS", re.compile(r"\bdns\b|route ?53|cname|a record|nameserver", re.I)),
    ("IAM / cloud permissions", re.compile(
        r"\biam\b|instance profile|ec2:[A-Za-z]|s3:[A-Za-z]|grant .*permission|"
        r"assume ?role|policy .*(attach|grant)", re.I)),
    ("environment / secret / config", re.compile(
        r"environment variable|env var|set .*secret|add .*to appsettings|"
        r"configure .*(in|on) (aws|the console|cloudfront|eb|beanstalk)|"
        r"allocation ?id|api key .*must", re.I)),
    ("explicit manual step", re.compile(
        r"action required|manual step|you must (add|set|configure|grant|create)|"
        r"must be (configured|set|added|granted) (manually|in|on)|"
        r"requires? (a )?manual|ops must|operator must", re.I)),
]

# Only added lines (`+`), and skip pure code churn — we want the human-language
# clauses (comments / doc strings / messages), not every line that says "cdn".
_COMMENT_OR_TEXT = re.compile(r"""(//|#|\*|<!--|"|')""")

# Documentation files are entirely prose — every added line is fair game (a
# README/*.md often states the manual AWS/IAM step in plain sentences with no
# comment marker). Code files keep the comment/string gate above.
_PROSE_SUFFIXES = (".md", ".markdown", ".txt", ".rst", ".adoc")


def _is_prose_file(path: str) -> bool:
    return isinstance(path, str) and path.lower().endswith(_PROSE_SUFFIXES)


def scan(diff_per_file: dict) -> list[dict]:
    """Return external-action findings across a {path: unified_diff} map:
    [{file, label, line}]. Pure; never raises."""
    out: list[dict] = []
    if not isinstance(diff_per_file, dict):
        return out
    seen: set[str] = set()
    for path, diff in diff_per_file.items():
        if not isinstance(diff, str):
            continue
        prose_file = _is_prose_file(path)
        for raw in diff.splitlines():
            if not raw.startswith("+") or raw.startswith("+++"):
                continue
            line = raw[1:].strip()
            # Doc/markdown/text files are ALL prose — scan every added line. For
            # CODE files, only comments/strings (a manual-step note lives in a
            # comment, never in a `const path = …` statement).
            if len(line) < 12:
                continue
            if not prose_file and not _COMMENT_OR_TEXT.search(line):
                continue
            for label, rx in _PATTERNS:
                if rx.search(line):
                    key = f"{label}:{line[:80]}"
                    if key in seen:
                        break
                    seen.add(key)
                    out.append({"file": path, "label": label, "line": line[:200]})
                    break
    return out


def _state() -> str:
    """'off' | 'shadow' | 'on'. wins; else flag
    external_action_surface. Default 'on'. Never raises."""
    try:
        from flags import get as _fget
        v = str(_fget("external_action_surface", default="") or "").strip().lower()
        if v not in {"off", "shadow", "on"}:
            v = ""
        return v if v in {"off", "shadow", "on"} else DEFAULT_STATE
    except Exception as e:
        _log.debug("external_action flag read failed: %s", e)
        return DEFAULT_STATE


def customer_block(findings: list[dict]) -> str:
    """Render the customer-facing 'action required' section (empty when none)."""
    if not findings:
        return ""
    by_label: dict[str, list[str]] = {}
    for f in findings:
        by_label.setdefault(f["label"], []).append(f["line"])
    lines = ["", "⚠️ *Action required on your side* — part of this fix is OUTSIDE "
             "the code (I can't do it; it needs a change in your infrastructure):"]
    for label, items in by_label.items():
        lines.append(f"• *{label}* — e.g. “{items[0]}”")
    lines.append("Until that's done, the change won't fully take effect.")
    return "\n".join(lines)


def surface(diff_per_file: dict, *, spec_id: str = "") -> dict | None:
    """Finalize hook: scan + (shadow) log / (on) return a customer block. Returns
    {findings, state, block} or None when off/clean. Never raises."""
    try:
        state = _state()
        if state == "off":
            return None
        findings = scan(diff_per_file)
        if not findings:
            return None
        _log.warning(
            "external_action_surface %s: %s out-of-repo requirement(s) in the "
            "delivered fix | spec=%s | %s", state, len(findings),
            (spec_id or "")[:16],
            "; ".join(f"{f['label']}:{f['file']}" for f in findings[:5]))
        # the customer block now comes from final_block() (precision-checked, any language,
        # v2 finalize); this legacy summary hook only logs.
        return {"findings": findings, "state": state, "block": ""}
    except Exception as e:
        _log.debug("external_action surface failed: %s", e)
        return None


# ── precision (flagship3 2026-11-09) ─────────────────────────────────────

_TOOLS_DIR = re.compile(r"(^|/)(tools?|samples?|examples?|demos?|sandbox|playground)/", re.I)
_DEV_CONFIG = re.compile(
    r"(^|/)appsettings\.(development|local|test|testing|dev)\.json$|(^|/)launchsettings\.json$|"
    r"(^|/)\.env\.(example|sample|template|dist|local|development|dev|test)$|(^|/)\.env\.?(example|sample)$|"
    r"(^|/)docker-compose\.(override|dev|local|test)\.ya?ml$|(^|/)environment\.(development|dev|local)\.ts$|"
    r"(^|/)(local_settings|settings_(dev|local|test))\.py$|\.(example|sample|template)\.[a-z0-9]+$", re.I)

# config keys READ in code (added lines)
_READS = [
    re.compile(r"(?:Configuration|configuration|_config|_configuration|config|cfg|Config)\s*\[\s*\"([A-Za-z_][\w:.\-]{1,80})\"\s*\]"),
    re.compile(r"\bGetSection\(\s*\"([A-Za-z_][\w:.\-]{1,80})\"\s*\)"),
    re.compile(r"\bGetValue<[^>]{1,40}>\(\s*\"([A-Za-z_][\w:.\-]{1,80})\""),
    re.compile(r"\bGetConnectionString\(\s*\"([A-Za-z_][\w.\-]{1,80})\"\s*\)"),
    re.compile(r"\bGetEnvironmentVariable\(\s*\"([A-Za-z_][\w.\-]{1,80})\""),
    re.compile(r"\bSectionName\s*=\s*\"([A-Za-z_][\w:.\-]{1,80})\""),
    re.compile(r"\bos\.getenv\(\s*['\"]([A-Za-z_][\w.\-]{1,80})['\"]"),
    re.compile(r"\bos\.environ(?:\.get)?\s*[\[(]\s*['\"]([A-Za-z_][\w.\-]{1,80})['\"]"),
    re.compile(r"\b(?:config|env(?:\.(?:str|int|bool|list|url))?)\(\s*['\"]([A-Z][A-Z0-9_]{2,80})['\"]"),
    re.compile(r"\bprocess\.env\.([A-Za-z_][A-Za-z0-9_]{1,80})"),
    re.compile(r"\bprocess\.env\[\s*['\"]([A-Za-z_][\w.\-]{1,80})['\"]"),
    re.compile(r"\bimport\.meta\.env\.([A-Za-z_][A-Za-z0-9_]{1,80})"),
]
_CONFIGURE = re.compile(r"\b(?:Configure|AddOptions|Bind)<\s*(\w+?)(?:Settings|Options|Config)\s*>")
_SETTINGS_FILE = re.compile(r"(Settings|Options|Config)\.\w+$")
_SETTINGS_CLASS = re.compile(r"\bclass\s+(\w+?)(?:Settings|Options|Config)\b")
_IGNORE_KEYS = {"ASPNETCORE_ENVIRONMENT", "NODE_ENV", "PATH", "HOME", "PORT", "DEBUG", "ENV", "ENVIRONMENT",
                "Logging", "AllowedHosts", "ConnectionStrings", "Kestrel", "PWD", "TZ"}
_PLACEHOLDER = re.compile(r"^\s*$|^(?:x+|\*+|\.+|-+|null|none|todo|tbd|changeme|change[-_ ]?me|your[-_ \w]*|"
                          r"<[^>]*>|\$\{[^}]*\}|\{\{[^}]*\}\}|replace[-_ \w]*|placeholder|secret|xxx+)$", re.I)
_SECRET_REF = re.compile(r"secrets\.(\w+)|resolve:(?:secretsmanager|ssm(?:-secure)?):[^}\s]*|"
                         r"@Microsoft\.KeyVault\(|aws_secretsmanager|valueFrom", re.I)
CONFIG_GLOBS = ("appsettings*.json", "*/appsettings*.json", "*/*/appsettings*.json", ".env", ".env.*",
                "*/.env", "*.config", "*/*.config", "environment*.ts", "src/environments/environment*.ts",
                "*/src/environments/environment*.ts", "settings*.py", "*/settings*.py", "*/*/settings*.py",
                "docker-compose*.yml", "docker-compose*.yaml", ".ebextensions/*.config",
                ".github/workflows/*.yml", ".github/workflows/*.yaml", "Dockerfile", "*/Dockerfile",
                "*.tf", "infra/**/*.tf", "k8s/*.yaml", "deploy/*.yaml", "*.env")
_MAX_CFG_BYTES = 200_000


def excluded_path(path: str) -> str:
    """'' = a real product file; else why it is not one (test / tools / dev-only config)."""
    p = str(path or "").replace("\\", "/").strip()
    try:
        from v2.test_policy import is_test_path  # noqa: PLC0415
        if is_test_path(p):
            return "test_file"
    except Exception as e:  # noqa: BLE001
        _log.debug("external_action test_policy unavailable: %s", e)
    if _TOOLS_DIR.search(p):
        return "tools_or_sample"
    if _DEV_CONFIG.search(p):
        return "dev_only_config"
    return ""


def keys_read(diff_per_file: dict) -> dict:
    """{key: [files]} — config keys the ADDED lines of real product files read in code."""
    out: dict = {}
    for path, diff in (diff_per_file or {}).items():
        if not isinstance(diff, str) or excluded_path(path):
            continue
        for raw in diff.splitlines():
            if not raw.startswith("+") or raw.startswith("+++"):
                continue
            line = raw[1:]
            for rx in _READS:
                for m in rx.finditer(line):
                    k = m.group(1)
                    if k and k not in _IGNORE_KEYS and k.split(":")[0] not in _IGNORE_KEYS:
                        out.setdefault(k, [])
                        if path not in out[k]:
                            out[k].append(path)
            for m in _CONFIGURE.finditer(line):
                out.setdefault(m.group(1), [])
                if path not in out[m.group(1)]:
                    out[m.group(1)].append(path)
    return out


def _segments(key: str) -> list:
    parts = [x for x in re.split(r"[:._\-]+", key or "") if x]
    return [key] + ([parts[0]] if parts and len(parts[0]) >= 3 else []) + (
        [parts[-1]] if len(parts) > 1 and len(parts[-1]) >= 4 else [])


def _added(diff: str) -> str:
    return "\n".join(r[1:] for r in (diff or "").splitlines() if r.startswith("+") and not r.startswith("+++"))


def linked_keys(finding: dict, keys: dict, diff_per_file: dict) -> list:
    """The new keys this finding is about (named on its line, read in its file, or its file
    declares <Key>Settings / Options)."""
    f = str(finding.get("file") or "")
    line = str(finding.get("line") or "")
    added = _added((diff_per_file or {}).get(f) or "")
    classes = {m.group(1) for m in _SETTINGS_CLASS.finditer(added)}
    out = []
    for k, files in (keys or {}).items():
        segs = _segments(k)
        if f in files or k in classes or any(re.search(r"(?<![\w])" + re.escape(s) + r"(?![\w])", line)
                                             for s in segs):
            out.append(k)
        elif classes and segs[0].split(":")[0] in classes:
            out.append(k)
    return out


def _json_leaf_set(text: str, key: str) -> Optional[bool]:
    """True = key (A:B or section A) has a real value in this JSON text, False = present but
    empty / placeholder, None = absent."""
    try:
        import json as _json  # noqa: PLC0415
        data = _json.loads(re.sub(r"^\s*//.*$", "", text or "", flags=re.M) or "{}")
    except (ValueError, TypeError) as e:
        _log.debug("external_action config json unparsable: %s", type(e).__name__)
        return None
    cur = data
    for part in [p for p in re.split(r"[:]", key) if p]:
        if not isinstance(cur, dict):
            return None
        hit = next((v for k2, v in cur.items() if str(k2).lower() == part.lower()), _MISSING)
        if hit is _MISSING:
            return None
        cur = hit

    def real(v) -> bool:
        if isinstance(v, dict):
            return bool(v) and all(real(x) for x in v.values())
        if isinstance(v, (list, tuple)):
            return bool(v)
        if isinstance(v, bool) or isinstance(v, (int, float)):
            return True
        return not _PLACEHOLDER.match(str(v or ""))
    return real(cur)


_MISSING = object()


def configured(key: str, config_texts: dict) -> str:
    """'' = NOT configured anywhere (an action for the customer); else where it is."""
    env_form = key.replace(":", "__")
    leaf_rx = [re.escape(s) for s in _segments(key) if s] + [re.escape(env_form)] + [
        re.escape(key) + r"(?:__|:)\w+", re.escape(env_form) + r"__\w+"]
    for path, text in sorted((config_texts or {}).items()):
        if not isinstance(text, str) or _DEV_CONFIG.search(path):
            continue
        low = path.lower()
        if low.endswith(".json"):
            v = _json_leaf_set(text, key)
            if v:
                return f"config:{path}"
            continue
        for m in _SECRET_REF.finditer(text):
            ctx = text[max(0, m.start() - 200): m.end() + 200]
            if any(re.search(r"(?<![\w])" + r + r"(?![\w])", ctx) for r in leaf_rx):
                return f"secret_ref:{path}"
        env_key = key.replace(":", "__")
        code_cfg = low.endswith((".py", ".ts", ".js", ".mjs", ".cjs"))
        for cand in {key, env_key, key.split(":")[-1]}:
            c = re.escape(cand)
            if code_cfg:
                # a literal value, or an env read WITH a real default (works without any action)
                m = re.search(r"(?m)\b" + c + r"\s*[:=]\s*['\"]([^'\"\n]*)['\"]", text)
                d = re.search(r"(?:getenv|environ\.get|config|env(?:\.\w+)?)\(\s*['\"]" + c +
                              r"['\"]\s*,\s*(?:default\s*=\s*)?['\"]([^'\"\n]*)['\"]", text)
                d2 = re.search(r"process\.env\.?\[?['\"]?" + c + r"['\"]?\]?\s*(?:\|\||\?\?)\s*['\"]([^'\"\n]*)['\"]",
                               text)
                for mm in (m, d, d2):
                    if mm and not _PLACEHOLDER.match(mm.group(1).strip()):
                        return f"{'default' if mm is not m else 'config'}:{path}"
                continue
            m = re.search(r"(?m)^\s*(?:-\s*)?(?:export\s+|ENV\s+)?['\"]?" + c +
                          r"['\"]?\s*[:= ]\s*['\"]?([^'\"\n#]*)", text)
            if m and not _PLACEHOLDER.match(m.group(1).strip()) and not re.match(r"\$\{\{?\s*secrets\.", m.group(1)):
                return f"config:{path}"
            if re.search(r"option_name:\s*" + c + r"\b", text):
                return f"secret_ref:{path}"
    return ""


def qualify(findings: list, diff_per_file: dict, config_texts: Optional[dict] = None) -> list:
    """PURE. Every finding with {keep, why, keys}: keep only real, evidenced, unconfigured
    out-of-repo requirements (see the module docstring)."""
    keys = keys_read(diff_per_file)
    cfg = dict(config_texts or {})
    for path, diff in (diff_per_file or {}).items():       # config the PR itself adds counts too
        if isinstance(diff, str) and re.search(r"(appsettings[^/]*\.json|\.env[^/]*|\.config|\.ya?ml|environment[^/]*\.ts|settings[^/]*\.py)$", path, re.I):
            cfg.setdefault(path, _added(diff))
    out = []
    for f in findings or []:
        r = dict(f)
        ex = excluded_path(r.get("file") or "")
        if ex:
            r.update(keep=False, why=ex, keys=[])
            out.append(r)
            continue
        linked = linked_keys(r, keys, diff_per_file)
        if not linked:
            r.update(keep=False, why="no_new_config_read", keys=[])
            out.append(r)
            continue
        missing = [k for k in linked if not configured(k, cfg)]
        if not missing:
            r.update(keep=False, why="already_configured", keys=linked)
        else:
            r.update(keep=True, why="new_key_not_configured", keys=missing)
        out.append(r)
    return out


def action_lines(qualified: list, *, slot: Optional[Callable] = None) -> list:
    """One line per action: `file` · why (English; the why in a card_sentences slot for a
    non-English reader). Deduped per key."""
    lines, groups = [], {}
    for q in qualified or []:
        if not q.get("keep"):
            continue
        ks = [k for k in q.get("keys") or [] if k]
        # a section that a more specific key of the same action already names ("Tap" vs "Tap:SecretKey")
        ks = [k for k in ks if not any(o != k and o.startswith(k + ":") for o in ks)]
        g = groups.setdefault(tuple(sorted(ks)), {"files": [], "label": q.get("label") or "", "keys": ks})
        if q.get("file") and q["file"] not in g["files"]:
            g["files"].append(q["file"])
    for g in groups.values():
        ks = g["keys"]
        if not ks:
            continue
        q = {"label": g["label"]}
        files = sorted(g["files"], key=lambda f: (0 if _SETTINGS_FILE.search(f) else 1, f))[:2]
        names = ", ".join(f"“{k}”" for k in ks[:3])
        what = {"DNS": "a DNS change", "CloudFront/CDN routing": "a CDN / CloudFront change",
                "IAM / cloud permissions": "a cloud permission"}.get(q.get("label") or "", "")
        why = (f"the new code reads the setting{'s' if len(ks) > 1 else ''} {names}, which "
               f"{'are' if len(ks) > 1 else 'is'} not set in your repo's config or secret store — add "
               f"{'them' if len(ks) > 1 else 'it'} in your environment before you deploy"
               + (f" (also {what})" if what else "") + ".")
        lines.append("• " + ", ".join(f"`{f}`" for f in files) + " · " + (slot(why) if slot else why))
    return lines


def final_block(results: list, *, lang: str = "en", spec_id: str = "",
                config_texts_for: Optional[Callable] = None) -> str:
    """v2 finalize: the precision-checked customer block ('' when off / shadow / nothing
    qualifies). Logs ONE decision line. Never raises."""
    try:
        state = _state()
        if state == "off":
            return ""
        agg: dict = {}
        pids: list = []
        for r in results or []:
            d = r.get("diff_per_file") if isinstance(r, dict) else None
            if isinstance(d, dict):
                agg.update(d)
            pid = str((r or {}).get("project_id") or "") if isinstance(r, dict) else ""
            if pid and pid not in pids:
                pids.append(pid)
        findings = scan(agg)
        if not findings:
            return ""
        cfg = (config_texts_for or config_texts)(pids, spec_id)
        q = qualify(findings, agg, cfg)
        kept = [x for x in q if x.get("keep")]
        _log.warning("external_action_precision state=%s spec=%s found=%s kept=%s | %s", state,
                     (spec_id or "")[:16], len(q), len(kept),
                     "; ".join(f"{x['file']}:{x['why']}" for x in q[:8]))
        if state != "on" or not kept:
            return ""
        from v2 import card_sentences as _cs  # noqa: PLC0415
        slot = _cs.slot if _cs.wants(lang) else None
        lines = action_lines(kept, slot=slot)
        if not lines:
            return ""
        head = ("Action needed on your side: part of this change depends on settings outside the code, "
                "and it won't work until they are set.")
        return "\n".join([f"⚠️ *{_cs.slot(head) if slot else head}*"] + lines)
    except Exception as e:  # noqa: BLE001
        _log.warning("external_action final_block failed: %s", type(e).__name__)
        return ""


def config_texts(project_ids: list, spec_id: str = "") -> dict:
    """{relpath: text} of the config / deploy files in the request's checkouts (PR head)."""
    import glob  # noqa: PLC0415
    out: dict = {}
    try:
        from v2.contracts.target_service import roots_for_project  # noqa: PLC0415
        for pid in project_ids or []:
            for root in roots_for_project(pid, spec_id)[:4]:
                for pat in CONFIG_GLOBS:
                    for path in sorted(glob.glob(_os.path.join(root, pat), recursive=True))[:20]:
                        try:
                            if _os.path.getsize(path) > _MAX_CFG_BYTES:
                                continue
                            with open(path, encoding="utf-8", errors="replace") as fh:
                                out.setdefault(_os.path.relpath(path, root), fh.read())
                        except OSError as e:
                            _log.debug("external_action config unreadable: %s", type(e).__name__)
                            continue
    except Exception as e:  # noqa: BLE001
        _log.debug("external_action config_texts failed: %s", e)
    return out


def add(card: str, results: list, session: Optional[dict], spec_id: str = "") -> str:
    """spec_pipeline_v2 finalize: the out-of-repo actions block above the card's tail (in the request's
    stored language via the card's slot localisation, localize_card right after). Never raises."""
    try:
        from v2 import closed_note_i18n as _cni  # noqa: PLC0415
        block = final_block(results, lang=_cni.stored_lang(session or {}), spec_id=str(spec_id or ""))
        if not block:
            return card
        from v2.orchestration.manual_steps import insert_before_tail  # noqa: PLC0415
        return insert_before_tail(card, block)
    except Exception as e:  # noqa: BLE001
        _log.warning("external_action add failed: %s", type(e).__name__)
        return card
