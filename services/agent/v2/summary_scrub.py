"""v2/summary_scrub.py — deterministic customer_summary scrub.

The customer_summary jargon gate was failing WHOLE specs (no PR opened) when the
planner's summary named an internal token — most often a DB table the customer
LITERALLY asked about — and the LLM rewrite couldn't converge (the model keeps
re-emitting the token the request is about). Per the codebase's "never fail the
customer's task on an internal verdict" invariant (I1), we instead
DETERMINISTICALLY strip the forbidden tokens and ship the (correct) plan.

Pure string op — always converges, never re-introduces a flagged token.
Live incident: spec_8f028efc984c46cd (db_table_name 'MAS_TRA_Courses'; the
request was "add the trainee's courses to the courses table too").
"""
from __future__ import annotations

# Plain product-language replacement per violation label (see
# find_customer_summary_violations for the label vocabulary).
_LABEL_PHRASE = {
    "db_table_name": "the relevant data",
    "dotted_namespace": "the relevant module",
    "file_path": "the relevant file",
    "ef_migration_filename": "a database update",
    "ef_designer_file": "a database update",
    "migrations_folder": "the database updates",
    "sql_column_type": "a data field",
    "sdk_cli_command": "the build step",
}
_DEFAULT_PHRASE = "the relevant part"


def scrub_summary_tokens(summary: str, violations) -> str:
    """Replace each (label, token) occurrence in `summary` with plain product
    language. Deterministic — the result never contains the flagged tokens."""
    out = summary or ""
    for pair in (violations or []):
        try:
            label, token = pair[0], pair[1]
        except (TypeError, IndexError, KeyError):
            continue
        if not token:
            continue
        out = out.replace(token, _LABEL_PHRASE.get(label, _DEFAULT_PHRASE))
    return out
