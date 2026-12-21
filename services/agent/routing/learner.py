"""
routing/learner.py — Learning Router backed by PostgreSQL.

Learns from user manual corrections.
When user selects X and manually corrects the workspace/project
-> saves the pattern and uses it for future messages.
"""
import re
from datetime import datetime, timezone
from typing import Optional

from psycopg2.extras import Json

import db

MAX_PATTERNS_PER_USER = 20
MIN_SCORE = 0.35


def _keywords(text: str) -> set:
    stop = {"the","a","an","is","in","on","at","to","for","of","and","or","not",
            "it","this","that","was","are","be","has","have","with","from"}
    words = re.findall(r'[\w\u0600-\u06FF]{3,}', text.lower())
    return {w for w in words if w not in stop}


def _similarity(kw1: set, kw2: set) -> float:
    if not kw1 or not kw2:
        return 0.0
    intersection = len(kw1 & kw2)
    union = len(kw1 | kw2)
    shorter = min(len(kw1), len(kw2))
    coverage = intersection / shorter if shorter > 0 else 0
    jaccard = intersection / union if union > 0 else 0
    return (coverage * 0.7 + jaccard * 0.3)


def _load(phone: str) -> list:
    with db.get_cursor() as cur:
        cur.execute("SELECT patterns FROM routing_preferences WHERE phone=%s", (phone,))
        row = cur.fetchone()
        return list(row["patterns"]) if row else []


def _save(phone: str, patterns: list):
    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO routing_preferences (phone, patterns, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (phone) DO UPDATE SET patterns=EXCLUDED.patterns, updated_at=EXCLUDED.updated_at
        """, (phone, Json(patterns), datetime.now(timezone.utc)))


def learn(phone: str, message: str, project_id: str, workspace_id: str):
    patterns = _load(phone)
    keywords = list(_keywords(message))
    if not keywords:
        return

    for p in patterns:
        if p["project"] == project_id and set(p["kw"]) == set(keywords):
            return

    patterns.append({"kw": keywords, "project": project_id, "workspace": workspace_id, "count": 1})

    if len(patterns) > MAX_PATTERNS_PER_USER:
        patterns = patterns[-MAX_PATTERNS_PER_USER:]

    _save(phone, patterns)
    print(f"[learner] learned: {phone} -> {project_id} | kw={keywords[:5]}")


def lookup(phone: str, message: str) -> Optional[tuple[str, str]]:
    patterns = _load(phone)
    if not patterns:
        return None

    msg_kw = _keywords(message)
    if not msg_kw:
        return None

    best_score = 0.0
    best_match = None
    best_idx = -1

    for i, p in enumerate(patterns):
        stored_kw = set(p.get("kw", []))
        score = _similarity(msg_kw, stored_kw) + min(p.get("count", 1) * 0.02, 0.1)
        if score > best_score:
            best_score = score
            best_match = p
            best_idx = i

    if best_score >= MIN_SCORE and best_match:
        print(f"[learner] matched: {phone} -> {best_match['project']} (score={best_score:.2f})")
        patterns[best_idx]["count"] = best_match.get("count", 1) + 1
        _save(phone, patterns)
        return best_match["project"], best_match["workspace"]

    return None


def increment_correct(phone: str, project_id: str, message: str):
    patterns = _load(phone)
    msg_kw = _keywords(message)
    updated = False
    for p in patterns:
        if p["project"] == project_id:
            score = _similarity(msg_kw, set(p.get("kw", [])))
            if score >= MIN_SCORE * 0.8:
                p["count"] = p.get("count", 1) + 1
                updated = True
                break
    if updated:
        _save(phone, patterns)


def get_stats(phone: str) -> dict:
    patterns = _load(phone)
    by_project = {}
    for p in patterns:
        pid = p["project"]
        by_project[pid] = by_project.get(pid, 0) + p.get("count", 1)
    return {
        "patterns": len(patterns),
        "by_project": by_project,
        "total_corrections": sum(p.get("count", 1) for p in patterns),
    }
