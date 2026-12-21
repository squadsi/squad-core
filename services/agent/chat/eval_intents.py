"""chat/eval_intents.py — labelled eval of the intent router (CHAT-UX P3).

    python -m chat.eval_intents            # rules only (what CI checks)
    python -m chat.eval_intents --stub-llm # + a stub second opinion that
                                           #   always abstains (= Jev/LLM down)

Eval set: tests/chat_intent_eval.jsonl — {text, label, lang}; labels are the
router intents (project_* / task / other), Arabic (incl. Levantine) and
English. Prediction = the ROUTED intent (decision 'route'), 'ask' (medium
confidence → "Start a project, or is this a task?") or 'none' (the message
continues to the spec flow = today's behaviour).

Targets (CHAT-UX-PLAN §5 P3): precision on routed project intents >= 0.95,
recall >= 0.85, ZERO task/other messages routed to a project flow.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
from collections import Counter

from chat import intents

EVAL_PATH = pathlib.Path(__file__).resolve().parents[1] / "tests" / "chat_intent_eval.jsonl"
EVIDENCE = {"names": ["Notes search & export", "Payments refunds", "Billing v2",
                      "Onboarding emails"],
            "context": True, "open_cards": [{"kind": "plan"}]}
COARSE = {"task": "task", "other": "other"}


def load(path=None) -> list:
    p = pathlib.Path(path or EVAL_PATH)
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


async def _predict(text: str, llm=None) -> tuple:
    v = await intents.classify(text, evidence=EVIDENCE, deep=llm is not None, llm=llm)
    d = intents.decision(v, has_context=True)
    return (v.intent if d == "route" else ("ask" if d == "ask" else "none")), v


def run(path=None, llm=None) -> dict:
    rows = load(path)

    async def _all():
        return [await _predict(r["text"], llm) for r in rows]
    preds = asyncio.run(_all())
    fine: Counter = Counter()
    coarse: Counter = Counter()
    errors = []
    for r, (pred, v) in zip(rows, preds):
        lab = r["label"]
        fine[(lab, pred)] += 1
        cl = "project" if lab in intents.PROJECT_INTENTS else COARSE.get(lab, lab)
        cp = "project" if pred in intents.PROJECT_INTENTS else pred
        coarse[(cl, cp)] += 1
        if pred != lab and not (pred == "none" and lab in ("task", "other")):
            errors.append({"text": r["text"], "label": lab, "pred": pred,
                           "conf": round(v.confidence, 2)})
    routed = [(r["label"], p) for r, (p, _v) in zip(rows, preds) if p in intents.PROJECT_INTENTS]
    correct = sum(1 for lab, p in routed if lab == p)
    n_proj = sum(1 for r in rows if r["label"] in intents.PROJECT_INTENTS)
    by_lang = {}
    for lang in ("en", "ar"):
        sub = [(r, p) for r, (p, _v) in zip(rows, preds) if r.get("lang") == lang]
        rt = [(r["label"], p) for r, p in sub if p in intents.PROJECT_INTENTS]
        by_lang[lang] = {
            "n": len(sub),
            "precision": round(sum(1 for lab, p in rt if lab == p) / len(rt), 4) if rt else 1.0,
            "recall": round(sum(1 for lab, p in rt if lab == p) / max(1, sum(
                1 for r, _p in sub if r["label"] in intents.PROJECT_INTENTS)), 4)}
    return {
        "n": len(rows), "n_project": n_proj,
        "routed_project": len(routed), "correct": correct,
        "precision": round(correct / len(routed), 4) if routed else 1.0,
        "recall": round(correct / n_proj, 4) if n_proj else 1.0,
        "task_regressions": sum(1 for lab, p in routed if lab in ("task", "other")),
        "asked": sum(1 for _r, (p, _v) in zip(rows, preds) if p == "ask"),
        "by_lang": by_lang, "fine": fine, "coarse": coarse, "errors": errors}


def table(counter: Counter, rows: list, cols: list) -> str:
    w = max(len(x) for x in rows + cols) + 1
    out = ["".ljust(w) + "".join(c[:10].rjust(11) for c in cols)]
    for r in rows:
        out.append(r.ljust(w) + "".join(str(counter.get((r, c), 0)).rjust(11) for c in cols))
    return "\n".join(out)


def _out(*parts) -> None:
    sys.stdout.write(" ".join(str(p) for p in parts) + "\n")


def main(argv=None) -> int:
    argv = argv or sys.argv[1:]
    llm = (lambda text, ev: {}) if "--stub-llm" in argv else None
    res = run(llm=llm)
    labels = list(intents.PROJECT_INTENTS) + ["task", "other"]
    _out(f"n={res['n']} project={res['n_project']} routed={res['routed_project']} "
          f"correct={res['correct']} precision={res['precision']} recall={res['recall']} "
          f"task_regressions={res['task_regressions']} asked={res['asked']}")
    _out("by language:", json.dumps(res["by_lang"]))
    _out("\ncoarse (label → prediction):")
    _out(table(res["coarse"], ["project", "task", "other"], ["project", "ask", "none"]))
    _out("\nfine:")
    _out(table(res["fine"], labels, list(intents.PROJECT_INTENTS) + ["ask", "none"]))
    if res["errors"]:
        _out("\nmisses / asks:")
        for e in res["errors"]:
            _out(f"  [{e['label']} → {e['pred']} {e['conf']}] {e['text'][:90]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
