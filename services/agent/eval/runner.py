"""
eval/runner.py — orchestrate a bake-off run.

Public entry points:
  - run_fixture(fixture_id, model_ids=None, batch_id=None) → list of eval_run row ids
  - run_stage(task_type, model_ids=None, batch_id=None) → list of eval_run row ids

Everything is:
  1. Parallel across models for a given fixture (they're independent)
  2. Sequential across fixtures within a stage (keeps output-log noise bounded)
  3. Failure-isolated — one model's exception never stops the others
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any

import db
from cost.context import platform_attributed

from . import bedrock_client, fixtures, models

_log = logging.getLogger(__name__)


def new_batch_id() -> str:
    return "batch_" + secrets.token_hex(6) + "_" + str(int(time.time()))


@platform_attributed("eval")
async def run_fixture(
    fixture_id: str,
    *,
    model_ids: list[str] | None = None,
    batch_id: str | None = None,
) -> list[int]:
    """Run `fixture_id` against every candidate model. Returns the eval_run row
    ids (insertion order = model registry order)."""
    fx = fixtures.get(fixture_id)
    if fx is None:
        raise ValueError(f"unknown fixture {fixture_id!r}")

    candidates = models.for_task(fx.task_type, only_ids=model_ids)
    if not candidates:
        raise ValueError(f"no candidate models for task_type={fx.task_type!r}")

    batch_id = batch_id or new_batch_id()

    # Spawn one task per model. Keep results in original order.
    async def _run_one(entry: models.ModelEntry) -> int:
        return await _invoke_and_persist(fx=fx, entry=entry, batch_id=batch_id)

    row_ids = await asyncio.gather(*(_run_one(m) for m in candidates))
    return list(row_ids)


@platform_attributed("eval")
async def run_adhoc(
    *,
    task_type: str,
    system: str | None,
    user: str,
    max_tokens: int = 4000,
    temperature: float = 0.0,
    model_ids: list[str] | None = None,
    batch_id: str | None = None,
    inject_example_workspace: bool = False,
) -> tuple[str, list[int]]:
    """Run an operator-authored prompt (no registered fixture) against every
    candidate model for `task_type`. The synthesized Fixture gets an
    `adhoc.<batch-suffix>` id so the UI / later queries can still filter by
    fixture. Returns (fixture_id, row_ids)."""
    batch_id = batch_id or new_batch_id()
    adhoc_id = "adhoc." + batch_id.split("_", 2)[1]
    fx = fixtures.Fixture(
        id=adhoc_id,
        task_type=task_type,
        description="Operator-authored input",
        system=(system or ""),
        user=user,
        expectation_hint="",
        max_tokens=max_tokens,
        temperature=temperature,
        inject_example_workspace=inject_example_workspace,
    )
    candidates = models.for_task(task_type, only_ids=model_ids)
    if not candidates:
        raise ValueError(f"no candidate models for task_type={task_type!r}")

    async def _run_one(entry: models.ModelEntry) -> int:
        return await _invoke_and_persist(fx=fx, entry=entry, batch_id=batch_id)

    row_ids = await asyncio.gather(*(_run_one(m) for m in candidates))
    return adhoc_id, list(row_ids)


@platform_attributed("eval")
async def run_stage(
    task_type: str,
    *,
    model_ids: list[str] | None = None,
    batch_id: str | None = None,
    fixture_ids: list[str] | None = None,
) -> list[int]:
    """Run every fixture for `task_type` against every candidate model."""
    batch_id = batch_id or new_batch_id()
    fxs = fixtures.for_stage(task_type)
    if fixture_ids:
        whitelist = set(fixture_ids)
        fxs = [f for f in fxs if f.id in whitelist]
    if not fxs:
        raise ValueError(f"no fixtures for task_type={task_type!r}")

    all_ids: list[int] = []
    for fx in fxs:
        ids = await run_fixture(fx.id, model_ids=model_ids, batch_id=batch_id)
        all_ids.extend(ids)
    return all_ids


async def _invoke_and_persist(
    *,
    fx: fixtures.Fixture,
    entry: models.ModelEntry,
    batch_id: str,
) -> int:
    # Render the user prompt with any lazy context (e.g. Example workspace
    # state from the DB). Done here so every model in the batch sees
    # identical context — if we rendered per-caller in run_fixture, a
    # project rename mid-batch could desync the rows.
    try:
        rendered_user = fx.rendered_user()
    except Exception as e:
        _log.exception("failed to render fixture %s user prompt", fx.id)
        row_id = _persist_pending(fx=fx, entry=entry, batch_id=batch_id)
        _persist_error(row_id, f"render: {type(e).__name__}: {e}")
        return row_id

    row_id = _persist_pending(fx=fx, entry=entry, batch_id=batch_id, rendered_user=rendered_user)
    try:
        result = await asyncio.to_thread(
            bedrock_client.converse,
            model_id=entry.model_id,
            system=fx.system,
            user=rendered_user,
            max_tokens=fx.max_tokens,
            temperature=fx.temperature,
            enable_thinking=entry.supports_thinking,
        )
    except Exception as e:
        _log.exception("bake-off run crashed: fixture=%s model=%s", fx.id, entry.model_id)
        _persist_error(row_id, f"harness crash: {type(e).__name__}: {e}")
        return row_id

    _persist_result(row_id, result)
    return row_id


def _persist_pending(
    *,
    fx: fixtures.Fixture,
    entry: models.ModelEntry,
    batch_id: str,
    rendered_user: str | None = None,
) -> int:
    """Record the pending eval_run row. `rendered_user` is the final
    prompt sent to the model (with any lazy context already injected),
    separate from the fixture's raw `user` template."""
    with db.get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO eval_runs (batch_id, fixture_id, task_type, model_id,
                                   provider, raw_input, raw_output, tokens_in,
                                   tokens_out, latency_ms, timed_out)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb, '', 0, 0, 0, FALSE)
            RETURNING id
            """,
            (
                batch_id,
                fx.id,
                fx.task_type,
                entry.model_id,
                entry.provider,
                json.dumps({
                    "system": fx.system,
                    "user_template": fx.user,
                    "user_rendered": rendered_user if rendered_user is not None else fx.user,
                    "max_tokens": fx.max_tokens,
                    "temperature": fx.temperature,
                    "inject_example_workspace": fx.inject_example_workspace,
                }),
            ),
        )
        return int(cur.fetchone()["id"])


def _persist_result(row_id: int, result: bedrock_client.ConverseResult) -> None:
    with db.get_cursor() as cur:
        cur.execute(
            """
            UPDATE eval_runs
            SET raw_output = %s,
                parsed_output = %s::jsonb,
                tokens_in = %s,
                tokens_out = %s,
                latency_ms = %s,
                timed_out = %s,
                error = %s
            WHERE id = %s
            """,
            (
                result.raw_output,
                json.dumps(result.parsed_output) if result.parsed_output is not None else None,
                result.tokens_in,
                result.tokens_out,
                result.latency_ms,
                result.timed_out,
                result.error,
                row_id,
            ),
        )


def _persist_error(row_id: int, error: str) -> None:
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE eval_runs SET error = %s WHERE id = %s",
            (error[:2000], row_id),
        )


def fetch_results(fixture_id: str, *, batch_id: str | None = None) -> list[dict[str, Any]]:
    """Return results for a fixture (optionally within a specific batch) so the
    admin UI can render side-by-side."""
    where = ["fixture_id = %s"]
    values: list[Any] = [fixture_id]
    if batch_id:
        where.append("batch_id = %s")
        values.append(batch_id)
    sql = f"""
        SELECT id, batch_id, fixture_id, task_type, model_id, provider,
               raw_input, raw_output, parsed_output, tokens_in, tokens_out,
               latency_ms, timed_out, error, human_rating, human_notes,
               ran_at, rated_at
        FROM eval_runs
        WHERE {' AND '.join(where)}
        ORDER BY model_id, ran_at DESC
    """
    with db.get_cursor() as cur:
        cur.execute(sql, tuple(values))
        return [dict(r) for r in cur.fetchall()]


def rate(row_id: int, *, rating: int, notes: str | None = None) -> dict[str, Any]:
    if not 1 <= rating <= 5:
        raise ValueError(f"rating must be 1..5, got {rating}")
    with db.get_cursor() as cur:
        cur.execute(
            """
            UPDATE eval_runs
            SET human_rating = %s, human_notes = %s, rated_at = NOW()
            WHERE id = %s
            RETURNING id, human_rating, human_notes, rated_at
            """,
            (rating, (notes or "")[:4000], row_id),
        )
        row = cur.fetchone()
    if not row:
        raise LookupError(f"eval_runs id={row_id} not found")
    return dict(row)
