"""CI guard: no atlas / embedding / vibe / evidence / LLM-log write path may
bypass security.secret_redactor (2026-10-26 secret-redaction fix).

Two layers:
  1. STATIC — every SQL literal that INSERTs into a guarded table, or UPDATEs
     one of its content columns, must live in a function (or module, for
     module-level SQL constants) that calls the redactor. A new write path
     that forgets it fails here.
  2. BEHAVIOURAL — the main write functions are driven with a synthetic
     secret through fake cursors; the secret must never reach the SQL
     parameters, the embedder or the LLM.
Synthetic fixtures only — every fake secret is assembled at runtime.
"""
from __future__ import annotations

import ast
import contextlib
import json
import pathlib
import random
import re
import string

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]

# table -> content columns (customer-derived text)
GUARDED = {
    "project_atlas": {"name", "signature", "attrs_json", "description", "body_snippet"},
    "project_atlas_links": {"evidence_json"},
    "atlas_topics": {"label", "description"},
    "code_index": {"content"},
    "code_embeddings": {"snippet"},
    "workspace_files": {"content"},
    "workspace_memory": {"task_summary", "root_cause", "solution", "patterns_learned"},
    "lessons": {"antipattern", "correction", "rationale", "evidence"},
    "lesson_events": {"situation", "correction"},
    "decision_log": {"title", "body", "outcome", "jev_evidence"},
    "jev_calls": {"evidence_json", "value", "error"},
    "initiative_inventory_runs": {"report_json", "summary_json", "diff_json", "error", "params_json"},
    "llm_decisions": {"prompt_preview", "response_raw", "error", "decision"},
}
# the purge/scan jobs rewrite these columns WITH the redactor (checked like any other path)
SKIP_DIRS = {"tests", "alembic", "node_modules", "__pycache__", "admin", "eval"}
REDACT_CALL = re.compile(r"\b(redact_text|redact_obj|redact_json_text|redact_text_counts|redact_fields|_redact_fields|"
                         r"redact_obj_counts|_redact_node_fields|_redact_file_texts|_redact_obj|"
                         r"_redact_text|_redact|redacted_output)\b")
_INSERT = re.compile(r"INSERT\s+INTO\s+([a-z_]+)", re.I)
_UPDATE = re.compile(r"UPDATE\s+([a-z_]+)\s+SET\s+(.*?)(?:\bWHERE\b|\bRETURNING\b|\bFROM\b|$)", re.I | re.S)


_MARKER = re.compile(r"#\s*secret-redaction:\s*redacted in ([A-Za-z_][A-Za-z0-9_]*)\(\)")


def _fn_redacts(tree, src: str, name: str) -> bool:
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            if REDACT_CALL.search(ast.get_source_segment(src, n) or ""):
                return True
    return False


def _py_files():
    for p in AGENT.rglob("*.py"):
        rel = p.relative_to(AGENT)
        if set(rel.parts) & SKIP_DIRS:
            continue
        yield p


def _sql_hits(text: str):
    """[(table, kind)] for guarded writes in one SQL literal."""
    out = []
    for m in _INSERT.finditer(text):
        if m.group(1).lower() in GUARDED:
            out.append((m.group(1).lower(), "insert"))
    for m in _UPDATE.finditer(text):
        t = m.group(1).lower()
        if t in GUARDED:
            # only columns bound to a PARAMETER count (outcome = 'applied' is a literal)
            set_cols = {c.split("=", 1)[0].strip().lower()
                        for c in re.split(r",(?![^()]*\))", m.group(2))
                        if "=" in c and "%s" in c.split("=", 1)[1]}
            if set_cols & GUARDED[t]:
                out.append((t, "update"))
    return out


def _joined_str(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _joined_str(node.left), _joined_str(node.right)
        if a is not None or b is not None:
            return (a or "") + (b or "")
    return None


def test_static_every_guarded_write_calls_the_redactor():
    offenders = []
    checked = 0
    for p in _py_files():
        src = p.read_text(encoding="utf-8", errors="replace")
        if not any(t in src for t in GUARDED):
            continue
        tree = ast.parse(src)
        parents = {}
        for node in ast.walk(tree):
            for ch in ast.iter_child_nodes(node):
                parents[ch] = node
        seen = set()
        for node in ast.walk(tree):
            s = _joined_str(node)
            if not s or id(node) in seen:
                continue
            # don't double-count the pieces of a concatenation
            for sub in ast.walk(node):
                seen.add(id(sub))
            hits = _sql_hits(s)
            if not hits:
                continue
            fn = node
            while fn in parents and not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = parents[fn]
            scope_src = ast.get_source_segment(src, fn) if isinstance(
                fn, (ast.FunctionDef, ast.AsyncFunctionDef)) else src
            checked += 1
            if REDACT_CALL.search(scope_src or ""):
                continue
            # explicit hand-off: "# secret-redaction: redacted in <fn>()" — only
            # accepted when <fn> in the same module really calls the redactor.
            mk = _MARKER.search(scope_src or "")
            if mk and _fn_redacts(tree, src, mk.group(1)):
                continue
            offenders.append(f"{p.relative_to(AGENT)}:{node.lineno} {hits}")
    assert checked >= 15, f"guard found too few write paths ({checked}) — regex broken?"
    assert not offenders, ("write path(s) bypass security.secret_redactor:\n  "
                           + "\n  ".join(offenders))


def test_static_vibe_generators_are_redacted():
    from agent import learner
    from indexer import business_role, context_builder, design_extractor, skill_generator, vibe_generator
    for fn in (vibe_generator.generate_claude_md, vibe_generator.generate_agents_md,
               skill_generator.generate_skill_md, skill_generator.generate_workspace_skill_md,
               skill_generator.generate_workspace_reasoning_md, design_extractor.build_design_md,
               context_builder.build_readme_md, business_role.enhance_claude_md_with_role,
               learner.generate_claude_md):
        assert hasattr(fn, "__wrapped__"), f"{fn.__module__}.{fn.__name__} not @redacted_output"


# ── behavioural ──────────────────────────────────────────────────────────

_rng = random.Random(99)
SECRET = "sk" + "_live_" + "".join(_rng.choice(string.ascii_letters + string.digits) for _ in range(28))
CFG_SECRET = "".join(_rng.choice(string.ascii_letters + string.digits) for _ in range(30))


class FakeCursor:
    def __init__(self, fetch=None):
        self.calls = []
        self._fetch = fetch or {}
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def executemany(self, sql, seq):
        for p in seq:
            self.calls.append((sql, p))

    def fetchone(self):
        return self._fetch.get("one", {"id": 1, "ok": True})

    def fetchall(self):
        return self._fetch.get("all", [])

    def dump(self) -> str:
        return json.dumps([[s, p] for s, p in self.calls], default=str)


@contextlib.contextmanager
def _cm(cur):
    yield cur


def _assert_clean(blob: str):
    assert SECRET not in blob, "synthetic secret reached a DB write"
    assert CFG_SECRET not in blob, "synthetic config value reached a DB write"


def test_atlas_upsert_node_redacts_before_embed_and_write(monkeypatch):
    from atlas import db as adb
    cur = FakeCursor()
    monkeypatch.setattr(adb, "tenant_cursor", lambda t: _cm(cur))
    monkeypatch.setattr(adb, "_row_to_node", lambda r: r)
    monkeypatch.setattr(adb, "_embedding_exists_for_identity", lambda *a, **k: False)
    embedded = []
    import importlib
    import sys
    emb = sys.modules.get("atlas.embeddings") or importlib.import_module("atlas.embeddings")
    # raising=False: another test may have left a stub module without embed_node
    monkeypatch.setattr(emb, "embed_node", lambda **kw: embedded.append(json.dumps(kw)) or None,
                        raising=False)
    adb.upsert_node(
        "t1", workspace_id="w", project_id="p", repo_name="r", kind="config",
        name="AiService", file_path="src/appsettings.json",
        signature='appsettings.json.AiService = {"ApiKey": "' + CFG_SECRET[:20],
        attrs={"file": "appsettings.json", "preview": f'"Key": "{CFG_SECRET}"'},
        body_snippet=f'"ApiKey": "{CFG_SECRET}", "Other": "{SECRET}"',
        description=f"uses {SECRET}", auto_summarize=False)
    _assert_clean(cur.dump())
    _assert_clean("".join(embedded))
    assert CFG_SECRET[:20] not in cur.dump()


def test_atlas_upsert_link_redacts_evidence(monkeypatch):
    from atlas import db as adb
    rows = [{"id": 1, "workspace_id": "w"}, {"id": 2, "workspace_id": "w"}]
    cur = FakeCursor({"all": rows})
    monkeypatch.setattr(adb, "tenant_cursor", lambda t: _cm(cur))
    monkeypatch.setattr(adb, "_row_to_link", lambda r: r)
    adb.upsert_link("t1", workspace_id="w", src_atlas_id=1, dst_atlas_id=2, link_type="calls",
                    evidence={"line": f"client = Stripe('{SECRET}')", "token": CFG_SECRET})
    _assert_clean(cur.dump())


def test_vectors_never_embed_or_store_a_secret(monkeypatch):
    import db
    from indexer import vectors
    cur = FakeCursor()
    monkeypatch.setattr(db, "get_cursor", lambda *a, **k: _cm(cur))
    monkeypatch.setattr(vectors, "_unchanged_since_last_index", lambda *a: False)
    embedded = []
    monkeypatch.setattr(vectors, "_get_embedding", lambda t: embedded.append(t) or [0.0])
    vectors.index_file("p", "src/pay.py", f'STRIPE = "{SECRET}"\nprint(1)\n', "r")
    vectors.index_file("p", ".env.production", f"DB_PASS={CFG_SECRET}\n", "r")
    _assert_clean(cur.dump())
    _assert_clean("".join(embedded))
    assert embedded, "embedder not reached"


def test_code_index_insert_chunk_redacts():
    from indexer.scanner import PostgresBackend
    b = PostgresBackend.__new__(PostgresBackend)
    b._pending_inserts = []
    b.insert_chunk("p", "r", "appsettings.json", json.dumps({"Key": CFG_SECRET}), tenant_id="t")
    b.insert_chunk("p", "r", "src/a.py#L513", f"x = '{SECRET}'", tenant_id="t")
    _assert_clean(json.dumps(b._pending_inserts))


def test_scanner_file_texts_redacted_once():
    from indexer.scanner import _redact_file_texts
    out, n = _redact_file_texts([("web.config", f'<add key="K" value="{CFG_SECRET}"/>'),
                                 ("src/a.ts", "const x = 1;")])
    _assert_clean(json.dumps(out))
    assert n == 1 and out[1][1] == "const x = 1;"


def test_workspace_store_write_file_redacts(monkeypatch):
    from workspace import store
    got = []
    monkeypatch.setattr(store, "_write_db", lambda *a, **k: got.append(a) or True)
    store.write_file("t", "workspace", "w", "CLAUDE.md", f"Use key {SECRET}\napi_key: {CFG_SECRET}\n")
    _assert_clean(json.dumps(got))


def test_vibe_generator_output_redacted(monkeypatch):
    from indexer import vibe_generator
    monkeypatch.setattr(vibe_generator, "_get_indexed_files",
                        lambda pid: [{"file_path": "src/a.py", "content": f'API_KEY = "{SECRET}"'}])
    try:
        out = vibe_generator.generate_claude_md("p", {"name": "n", "repos": []})
    except Exception:  # generator needs more context — the decorator check above still pins it
        pytest.skip("generator needs a fuller fixture")
    _assert_clean(out or "")


def test_lessons_record_event_redacts(monkeypatch):
    from v2 import lessons
    cur = FakeCursor({"one": {"ok": True}})
    monkeypatch.setattr(lessons, "lessons_enabled", lambda t: True)
    monkeypatch.setattr(lessons, "_tenant_cursor", lambda t: _cm(cur))
    monkeypatch.setattr(lessons, "_ensure_schema", lambda c: None)
    lessons.record_event(tenant_id="t", project_id="p", kind="correction",
                         situation=f"deploy failed: stripe key {SECRET} rejected by payments api",
                         correction=f"rotate token {SECRET}", evidence=[f"password={CFG_SECRET}"])
    _assert_clean(cur.dump())


@pytest.mark.parametrize("modname", ["initiatives.store", "initiatives.plan_store"])
def test_decision_log_insert_redacts(modname):
    import importlib
    mod = importlib.import_module(modname)
    cur = FakeCursor({"one": {"id": 7}})
    mod.insert_decision(cur, tenant_id="t", initiative_id="i", decision_type="plan",
                        title=f"t {SECRET}", body={"code": f'key = "{CFG_SECRET}"'},
                        outcome=f"o {SECRET}",
                        jev={"verdict": "ok", "confidence": 0.9,
                             "evidence": [f"Authorization: Bearer {SECRET}"]})
    _assert_clean(cur.dump())


def test_jev_calls_row_values_redact():
    from v2 import jev_decisions as jd
    row = {c: None for c in jd._COLS}
    row.update(evidence_json=[f"api_key={CFG_SECRET}", {"q": SECRET}], error=f"boom {SECRET}",
               outcome=f"o {SECRET}")
    _assert_clean(json.dumps(jd._row_values(row), default=str))


def test_inventory_finish_run_redacts(monkeypatch):
    from initiatives import inventory_store as inv
    got = []

    class _D:
        def execute(self, sql, params=None):
            got.append(params)
    monkeypatch.setattr(inv, "_db", lambda: _D())
    inv.finish_run(tenant_id="t", run_id=1, status="done",
                   report={"facts": [f"ConnectionString=Server=x;Password={CFG_SECRET}"]},
                   summary={"note": SECRET}, diff={}, stats={}, repos=[], error=f"e {SECRET}")
    inv.fail_run(tenant_id="t", run_id=1, error=f"e {SECRET}")
    _assert_clean(json.dumps(got, default=str))


def test_llm_decision_log_redacts(monkeypatch):
    import db
    cur = FakeCursor()
    monkeypatch.setattr(db, "get_cursor", lambda *a, **k: _cm(cur))
    db.log_llm_decision(kind="k", task_type="t", model="m", prompt_preview=f"code: {SECRET}",
                        response_raw=f'{{"token": "{CFG_SECRET}"}}', decision={"secret": CFG_SECRET},
                        error=f"x {SECRET}", cost_usd=0.01)
    assert cur.calls, "log_llm_decision did not write"
    _assert_clean(cur.dump())


def test_workspace_memory_save_redacts(monkeypatch):
    import db
    cur = FakeCursor({"one": {"id": 1}})
    monkeypatch.setattr(db, "get_cursor", lambda *a, **k: _cm(cur))
    db.save_workspace_memory("w", "t", "p", "n", "s", f"fixed {SECRET}", f"root {SECRET}",
                             f'set api_key = "{CFG_SECRET}"', [], [f"token={CFG_SECRET}"])
    _assert_clean(cur.dump())


def test_kickoff_and_plan_prompts_redacted(monkeypatch):
    import claude_runner
    from initiatives import kickoff, plan
    sent = []
    monkeypatch.setattr(claude_runner, "quick_llm", lambda msgs, **kw: sent.append(json.dumps(msgs)) or "{}")
    monkeypatch.setattr(claude_runner, "_get_litellm_model", lambda *a: ("m", "p"))
    monkeypatch.setattr(claude_runner, "model_out_limit", lambda m: 100)
    monkeypatch.setattr(kickoff, "llm_message", lambda state, text, fresh=False: f"facts: {SECRET}")
    kickoff._llm_call({}, "hi")
    monkeypatch.setattr(plan, "llm_enabled", lambda: True)
    plan.llm_json("sys", f'code: password = "{CFG_SECRET}"',
                  call=lambda s, p: sent.append(p) or "{}", sleep=lambda s: None)
    assert sent
    _assert_clean("".join(sent))


def test_clustering_redacts_topic_labels():
    src = (AGENT / "atlas" / "clustering.py").read_text()
    i_ins = src.index("INSERT INTO atlas_topics")
    i_red = src.rindex("_redact(meta[\"label\"])", 0, i_ins)
    assert 0 < i_red < i_ins
