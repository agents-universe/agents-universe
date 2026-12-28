"""add conversation_continuations

Revision ID: d1a2b3c4e5f6
Revises: 9bd9054602e2
Create Date: 2026-12-28

In-conversation auto-continuation rows for /loop and /goal: one active row
per conversation, driven by the in-process engine in
services/continuation.py (single-replica, same assumption as the cron
scheduler). Client-side String(36) PK — no IDENTITY, portable across all
four dialects.
"""
from alembic import op
import sqlalchemy as sa

revision = 'd1a2b3c4e5f6'
down_revision = '9bd9054602e2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "conversation_continuations",
        sa.Column("continuation_id", sa.String(36), primary_key=True),
        sa.Column("conversation_id", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("prompt", sa.UnicodeText(), nullable=False),
        sa.Column("interval_seconds", sa.Integer(), nullable=True),
        sa.Column("max_iterations", sa.Integer(), nullable=False),
        sa.Column("iterations_done", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("last_run_at", sa.DateTime(), nullable=True),
        sa.Column("next_run_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.String(100), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversations.conversation_id"],
        ),
    )
    op.create_index(
        "ix_conversation_continuations_conv_status",
        "conversation_continuations",
        ["conversation_id", "status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_conversation_continuations_conv_status",
        table_name="conversation_continuations",
    )
    op.drop_table("conversation_continuations")
