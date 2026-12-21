"""Unit tests for security/secret_purge.py (synthetic data, fake DB)."""
import json
import random
import string

from security import secret_purge as sp

_r = random.Random(5)
SK = "sk" + "_live_" + "".join(_r.choice(string.ascii_letters + string.digits) for _ in range(24))


def _spec(name):
    return next(s for s in sp.SPECS if s["table"] == name)


def test_every_guarded_table_has_a_purge_spec():
    from tests.test_secret_redaction_guard import GUARDED
    assert set(GUARDED) <= set(sp.TABLES) | {"code_index"}
    for name, cols in GUARDED.items():
        s = _spec(name)
        have = set(s["text"]) | set(s["json"]) | set(s.get("nopath", []))
        missing = cols - have - {"value"}       # jev_calls.value is numeric
        assert not missing, (name, missing)


def test_redact_row_atlas_config_and_counts():
    row = {"id": 1, "tenant_id": "t", "file_path": "src/appsettings.json", "name": "AiService",
           "signature": 'appsettings.json.AiService = {"ApiKey": "' + "Q" * 3 + SK[3:18],
           "description": None, "body_snippet": None, "attrs_json": {"file": "appsettings.json"}}
    new, counts = sp._redact_row(_spec("project_atlas"), row)
    assert "signature" in new and SK[3:18] not in new["signature"]
    assert counts and "name" not in new


def test_redact_row_unchanged_when_clean():
    row = {"id": 1, "tenant_id": "t", "evidence_json": {"line": "x = 1"}}
    assert sp._redact_row(_spec("project_atlas_links"), row) == ({}, {})


def test_report_never_holds_values():
    rep = sp.Report()
    spec = _spec("llm_decisions")
    row = {"id": 9, "tenant_id": "t1", "prompt_preview": "use " + SK, "response_raw": "",
           "error": "", "decision": {}}
    new, counts = sp._redact_row(spec, row)
    rep.table("llm_decisions")["scanned"] += 1
    rep.hit("llm_decisions", "t1", counts)
    blob = json.dumps(rep.as_dict()) + json.dumps(rep.by_tenant_totals())
    assert SK not in blob
    assert rep.by_tenant_totals()["t1"]["types"] == {"stripe_key": 1}


class _Cur:
    def __init__(self, log, batches):
        self.log, self.batches, self.rowcount = log, batches, 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append(sql)
        self._last = sql

    def fetchall(self):
        return self.batches.pop(0) if self.batches else []


class _Conn:
    def __init__(self, batches):
        self.log, self.batches, self.commits = [], batches, 0

    def cursor(self, cursor_factory=None):
        return _Cur(self.log, self.batches)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def test_process_table_is_batched_lock_safe_and_compare_and_set():
    rows = [{"id": i, "tenant_id": "t", "title": ("plan " + SK) if i == 2 else "plan",
             "body": None, "outcome": None, "jev_evidence": None,
             "title__md5": "m", "body__md5": None, "outcome__md5": None, "jev_evidence__md5": None}
            for i in range(1, 4)]
    conn = _Conn([rows])
    rep = sp.Report()
    changed = []
    sp.process_table(conn, _spec("decision_log"), rep, apply=True, sleep_s=0,
                     on_changed=lambda *a: changed.append(a[1]["id"]))
    sql = "\n".join(conn.log)
    assert "lock_timeout" in sql and "statement_timeout" in sql
    upd = [s for s in conn.log if s.startswith("UPDATE decision_log")]
    assert len(upd) == 1 and "md5(title::text) IS NOT DISTINCT FROM" in upd[0]
    assert "ORDER BY id LIMIT" in sql
    assert changed == [2]
    t = rep.as_dict()["tables"]["decision_log"]
    assert (t["scanned"], t["with_secrets"], t["changed"]) == (3, 1, 1)


def test_dry_run_never_writes():
    rows = [{"id": 1, "tenant_id": "t", "situation": SK, "correction": "",
             "situation__md5": "m", "correction__md5": "n"}]
    conn = _Conn([rows])
    rep = sp.Report()
    sp.process_table(conn, _spec("lesson_events"), rep, apply=False, sleep_s=0)
    assert not [s for s in conn.log if s.startswith("UPDATE")]
    assert rep.as_dict()["tables"]["lesson_events"]["with_secrets"] == 1
