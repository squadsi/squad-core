"""057_todo_announcements — per-todo channel message handle (2026-05-31)

Stores the channel-native message handle of the per-todo announcement
sent to Slack/WhatsApp/Telegram. The pipeline then `reactions.add`s
(Slack) or `POST /messages type=reaction` (WhatsApp/Telegram) to that
handle as the todo advances through analyze → plan → run → done.

**Why a table** instead of `session.data`:
  - The pipeline restarts mid-spec from time to time (eb deploy, OOM,
    instance rotation). A dict on `session.data` is lost on restart;
    a row in this table survives and reactions can resume.
  - The row is keyed `(spec_id, todo_idx, channel)` so re-sends of the
    same todo (revise flow) upsert cleanly.

**Shape:**
  - `spec_id`   text — the SquadCode spec id ("spec_xxx").
  - `todo_idx` int  — zero-based index inside the spec's todo list.
  - `channel`  text — "slack" | "whatsapp" | "telegram".
  - `chat_id`  text — Slack channel id / WA phone / Telegram chat_id.
  - `message_handle` text — Slack ts / WA wamid / Telegram message_id.
  - `sent_at`  timestamptz — for cleanup heuristics.

Nullable + indexed for the only access pattern: lookup by
(spec_id, todo_idx) to fetch the handle when a stage transitions.
"""
from alembic import op

revision = "057"
down_revision = "056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS todo_announcements (
            spec_id        TEXT NOT NULL,
            todo_idx       INTEGER NOT NULL,
            channel        TEXT NOT NULL,
            chat_id        TEXT NOT NULL,
            message_handle TEXT NOT NULL,
            sent_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (spec_id, todo_idx, channel)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_todo_announcements_spec "
        "ON todo_announcements(spec_id)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS todo_announcements")
