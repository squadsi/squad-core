"""atlas/clustering.py — workspace-level topic discovery.

Phase 5B (2026-05-14). Walks all atlas node embeddings in a workspace,
runs k-means clustering, then asks an LLM to label each cluster with a
human-readable topic ("authentication", "billing", "reporting").

Stored in `atlas_topics` (one row per cluster, with RLS) and the
discovered topic id is written back to `project_atlas.topic_id` so
atlas_search can filter by topic.

Why k-means instead of HDBSCAN: scikit-learn ships with k-means built-in
and is already a dependency for pgvector ANN/ratchet. HDBSCAN is better
for natural-density clusters but needs an extra dep. K-means with a
heuristic k = sqrt(N/2) clamped to [8, 30] works well enough for our
scale (workspaces with <50K nodes).

Cost (per AWS pricing):
  - K-means: free (pure numpy)
  - LLM labeling: 1 Haiku call per cluster × ~20 clusters = ~$0.02 per
    workspace per re-cluster

NEVER raises — clustering failures log + skip; the next run retries.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

_log = logging.getLogger(__name__)


def cluster_workspace(
    tenant_id: str,
    workspace_id: str,
    *,
    k: Optional[int] = None,
    method: str = "kmeans",
) -> dict[str, Any]:
    """Cluster every embedded node in this workspace.

    Returns: {clusters, labeled, member_updates, duration_s, errors}.

    Idempotent. Re-running overwrites the topic_id on each node and
    UPSERTs the `atlas_topics` rows. Existing topic_ids that don't
    appear in the new clustering get dropped (their atlas_topics rows
    are deleted).
    """
    t0 = time.time()
    summary = {
        "clusters": 0, "labeled": 0, "member_updates": 0,
        "duration_s": 0.0, "errors": 0,
    }
    if not tenant_id or not workspace_id:
        raise ValueError("clustering: tenant_id + workspace_id required")

    try:
        import numpy as np
    except ImportError:
        _log.error("clustering: numpy not installed; skipping")
        return summary

    from . import db as adb

    # ── Pull embedded nodes ──────────────────────────────────────────
    # NOTE: db.get_cursor() uses RealDictCursor, so cur.fetchall()
    # returns dict-shaped rows directly. Don't re-zip column names
    # over them (that produced "could not convert 'embedding' to float"
    # because the value at r['embedding'] became the literal string
    # "embedding" — the column name from zipping cols with dict keys).
    rows: list[dict[str, Any]] = []
    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT id, kind, name, file_path, project_id, embedding
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s
              AND embedding IS NOT NULL
              -- Skip workspace_summary / project_summary themselves
              -- (they ARE topic-shaped already, no need to cluster).
              AND kind NOT IN ('workspace_summary', 'project_summary', 'topic')
            """,
            (tenant_id, workspace_id),
        )
        for r in cur.fetchall():
            rows.append(dict(r))
    if not rows:
        summary["duration_s"] = time.time() - t0
        return summary

    # Parse pgvector embeddings into numpy matrix.
    try:
        vecs = []
        keep_rows = []
        for r in rows:
            raw = r["embedding"]
            if raw is None:
                continue
            # pgvector returns as string '[v1,v2,...]' OR list — handle both. Parsed straight to float32
            # (audit 2026-11-23: python float lists of 5114 x 1024 values were ~200 MB of the 4.6 GB OOM).
            if isinstance(raw, str):
                parts = np.array(raw.strip().strip("[]").split(","), dtype=np.float32) if raw.strip("[] ")                     else np.zeros(0, dtype=np.float32)
            elif isinstance(raw, list):
                parts = np.asarray(raw, dtype=np.float32)
            else:
                continue
            if parts.shape[0] != 1024:
                continue
            vecs.append(parts)
            keep_rows.append(r)
            r["embedding"] = None          # the string copy is not needed any more
        if not vecs:
            summary["duration_s"] = time.time() - t0
            return summary
        X = np.stack(vecs).astype(np.float32, copy=False)
        del vecs
    except Exception as e:
        _log.warning("clustering: vector parse failed: %s", e)
        summary["errors"] += 1
        return summary

    # ── Pick k by heuristic if not provided ──────────────────────────
    if k is None:
        import math
        n = len(X)
        k = max(8, min(30, int(math.sqrt(n / 2))))

    # ── K-means via numpy (light implementation; no sklearn dep) ──────
    # Cosine-distance friendly — we L2-normalize first, then plain
    # Euclidean k-means on normalized vectors ≈ spherical k-means
    # (the gold-standard for embedding clustering).
    try:
        norms = np.linalg.norm(X, axis=1, keepdims=True) + 1e-12
        Xn = (X / norms).astype(np.float32, copy=False)
        del X
        labels, centroids = _kmeans(Xn, k)
    except Exception as e:
        _log.warning("clustering: kmeans failed: %s", e)
        summary["errors"] += 1
        return summary

    # Group nodes by cluster.
    by_cluster: dict[int, list[int]] = {}
    for idx, lab in enumerate(labels):
        by_cluster.setdefault(int(lab), []).append(idx)

    summary["clusters"] = len(by_cluster)

    # ── LLM-label each cluster ───────────────────────────────────────
    cluster_meta: dict[int, dict[str, Any]] = {}
    for cid, member_ixs in by_cluster.items():
        # Pick up to 8 representative members closest to the centroid
        # (high signal samples reduce LLM token usage + improve label quality).
        cent = centroids[cid]
        dists = np.linalg.norm(Xn[member_ixs] - cent, axis=1)
        top_ix_in_cluster = np.argsort(dists)[:8]
        samples = []
        for j in top_ix_in_cluster:
            r = keep_rows[member_ixs[j]]
            samples.append({
                "kind": r["kind"], "name": r["name"], "file": r["file_path"],
            })
        try:
            label, desc = _label_cluster(samples)
        except Exception:
            label, desc = "unknown", ""
        if label:
            summary["labeled"] += 1
        topic_id = f"topic_{cid:03d}_{workspace_id[-8:]}"
        # Convert centroid to pgvector string.
        cent_repr = "[" + ",".join(repr(float(x)) for x in centroids[cid].tolist()) + "]"
        top_node_ids = [keep_rows[member_ixs[j]]["id"] for j in top_ix_in_cluster]
        cluster_meta[cid] = {
            "topic_id":     topic_id,
            "label":        label or f"cluster_{cid}",
            "description":  desc,
            "centroid":     cent_repr,
            "top_node_ids": top_node_ids,
            "member_count": len(member_ixs),
        }

    # ── Persist topics + write topic_id onto each node ───────────────
    from security.secret_redactor import redact_text as _redact
    for meta in cluster_meta.values():   # LLM labels can echo node names/signatures
        meta["label"] = _redact(meta["label"])
        meta["description"] = _redact(meta["description"])
    with adb.tenant_cursor(tenant_id) as cur:
        # Wipe stale topics for this workspace; the new clustering replaces.
        cur.execute(
            "DELETE FROM atlas_topics WHERE tenant_id=%s AND workspace_id=%s",
            (tenant_id, workspace_id),
        )
        for cid, meta in cluster_meta.items():
            cur.execute(
                """
                INSERT INTO atlas_topics
                    (id, tenant_id, workspace_id, label, description,
                     member_count, centroid, top_node_ids, method, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s::vector, %s, %s, NOW())
                """,
                (
                    meta["topic_id"], tenant_id, workspace_id,
                    meta["label"], meta["description"],
                    meta["member_count"], meta["centroid"],
                    meta["top_node_ids"], method,
                ),
            )

        # Update topic_id on each node. Batch by cluster.
        for cid, member_ixs in by_cluster.items():
            ids_for_cluster = [keep_rows[i]["id"] for i in member_ixs]
            if not ids_for_cluster:
                continue
            cur.execute(
                "UPDATE project_atlas SET topic_id = %s "
                "WHERE tenant_id = %s AND id = ANY(%s)",
                (cluster_meta[cid]["topic_id"], tenant_id, ids_for_cluster),
            )
            summary["member_updates"] += cur.rowcount

    summary["duration_s"] = round(time.time() - t0, 2)
    print(
        f"[atlas.cluster] workspace={workspace_id} method=kmeans "
        f"clusters={summary['clusters']} labeled={summary['labeled']} "
        f"updated_nodes={summary['member_updates']} "
        f"duration={summary['duration_s']}s",
        flush=True,
    )
    return summary


# ── Helpers ──────────────────────────────────────────────────────────────


def _kmeans(Xn, k: int):
    """k-means of the normalized matrix — in a memory / CPU capped child process:
    a runaway dies alone instead of OOM-killing the worker (audit 2026-11-23 04:02:20). Off / child cannot start
    → in-process as before."""
    from utils import capped_proc as cp
    if cp.enabled():
        try:
            return cp.run_capped("atlas.clustering:_kmeans_job", {"X": Xn, "k": int(k)},
                                 mem_mb=1536, cpu_s=900,
                                 timeout_s=1200, label=f"atlas.kmeans n={Xn.shape[0]} k={k}")
        except cp.ChildImportError as e:
            _log.warning("clustering: capped child could not start (%s) — in-process", str(e)[:160])
    return _kmeans_numpy(Xn, k=k, max_iter=30, seed=42)


def _kmeans_job(payload: dict):
    """capped_proc target (child process)."""
    return _kmeans_numpy(payload["X"], k=int(payload["k"]), max_iter=30, seed=42)


def _kmeans_numpy(X, *, k: int, max_iter: int = 30, seed: int = 42, chunk: int = 4096):
    """Tiny k-means on L2-normalized vectors. No sklearn dep. Returns (labels, centroids).
    Memory O(n*k + chunk*k), never O(n*k*dim): for unit vectors ||x - c||^2 = 2 - 2 x.c, so distances come from
    one matrix product per chunk (audit 2026-11-23: the broadcast X[:, None, :] - C[None] built n x k x 1024
    floats — 5114 x 30 x 1024 x 4 B = 630 MB per temporary, twice — and the worker died at 4.6 GB)."""
    import numpy as np
    rng = np.random.default_rng(seed)
    X = np.asarray(X, dtype=np.float32)
    n = X.shape[0]
    k = min(k, n)
    # k-means++ init: the running min distance to the chosen centers (O(n) memory).
    init_idx = [int(rng.integers(0, n))]
    d2 = np.maximum(0.0, 2.0 - 2.0 * (X @ X[init_idx[0]])).astype(np.float64)
    for _ in range(1, k):
        tot = float(d2.sum())
        if tot <= 0:
            break
        nxt = int(rng.choice(n, p=d2 / tot))
        init_idx.append(nxt)
        d2 = np.minimum(d2, np.maximum(0.0, 2.0 - 2.0 * (X @ X[nxt])))
    centroids = X[init_idx].copy()
    k = centroids.shape[0]

    labels = np.zeros(n, dtype=np.int32)
    for it in range(max_iter):
        # Assign: the nearest centroid = the largest dot product (unit vectors), chunked.
        new_labels = np.zeros(n, dtype=np.int32)
        for s in range(0, n, chunk):
            e = min(n, s + chunk)
            new_labels[s:e] = np.argmax(X[s:e] @ centroids.T, axis=1)
        if it > 0 and (new_labels == labels).all():
            break
        labels = new_labels
        # Update centroids.
        new_centroids = np.zeros_like(centroids)
        for c in range(k):
            mask = labels == c
            if mask.any():
                new_centroids[c] = X[mask].mean(axis=0)
            else:
                # Re-seed empty clusters from a random point.
                new_centroids[c] = X[int(rng.integers(0, n))]
            # Re-normalize centroid (we're on the unit sphere).
            norm = np.linalg.norm(new_centroids[c]) + 1e-12
            new_centroids[c] /= norm
        centroids = new_centroids
    return labels, centroids


def _label_cluster(samples: list[dict[str, str]]) -> tuple[str, str]:
    """Generate a short topic label + 1-line description for a cluster.

    Model selection: driven by `stage_model_config` row `atlas_clustering`
    (seeded by migration 048). Primary is Nova Lite; falls back to
    Haiku 4.5 / Sonnet 4.6 if Nova throttled.

    Returns (label, description). Both empty on failure.
    """
    lines = []
    for s in samples[:8]:
        lines.append(f"  - {s['kind']}: {s['name']}  ({s['file']})")
    user_text = (
        "Below are 8 code artifacts that cluster together in vector "
        "space. Give them ONE 1-2 word lowercase topic label "
        "(e.g. 'authentication', 'billing', 'reporting', 'orm-models', "
        "'http-clients', 'data-migrations'). Then a 1-sentence "
        "description.\n\n"
        + "\n".join(lines)
        + "\n\nReturn ONLY JSON: {\"label\": \"...\", \"description\": \"...\"}"
    )

    from atlas.llm_client import invoke_text
    # max_tokens omitted — invoke_text uses model_out_limit(model) per-attempt.
    # 2026-06-10 (prompt re-audit): was system="" — Nova-tier models
    # drift without system framing (prose preambles around the JSON,
    # multi-word labels). Three lines + one example pins the contract.
    text, _usage = invoke_text(
        stage="atlas_clustering",
        system=(
            "You label clusters of code artifacts with concise topic "
            "names. Output ONLY a JSON object — no prose, no code "
            "fences, no preamble. Label is 1-2 lowercase words "
            "(hyphenate multi-word). Example output: "
            '{"label": "lead-scoring", "description": "Computes and '
            'stores per-lead engagement scores used by the funnel '
            'dashboard."}'
        ),
        user=user_text,
        temperature=0.0,
    )
    if not text:
        return "", ""

    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]

    import json as _j
    try:
        obj = _j.loads(text)
        return (
            (obj.get("label") or "").strip().lower().replace(" ", "-")[:40],
            (obj.get("description") or "").strip()[:200],
        )
    except Exception:
        return "", ""
