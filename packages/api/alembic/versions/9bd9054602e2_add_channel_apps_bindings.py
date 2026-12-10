"""add channel_apps + channel_bindings

Revision ID: 9bd9054602e2
Revises: ff963c767f62
Create Date: 2026-12-03

QQ / WeCom group-channel integration. channel_apps holds one row per
platform application (multi-field secrets AES-256-GCM encrypted in
encrypted_credentials, key_hint only in clear); channel_bindings maps an
external group to a sticky conversation (no FK on conversation_id, same
rationale as conversations.publish_id). Client-side String(36) PK — no
IDENTITY, portable across all four dialects.
"""
from alembic import op
import sqlalchemy as sa

revision = '9bd9054602e2'
down_revision = 'ff963c767f62'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_apps",
        sa.Column("channel_app_id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(100), nullable=False),
        sa.Column("platform", sa.String(16), nullable=False),
        sa.Column("slug", sa.String(100), nullable=False),
        sa.Column("display_name", sa.Unicode(255), nullable=True),
        sa.Column("app_id", sa.String(100), nullable=True),
        sa.Column("external_agent_id", sa.String(100), nullable=True),
        sa.Column("path_secret", sa.String(64), nullable=False),
        sa.Column("encrypted_credentials", sa.String(4000), nullable=False),
        sa.Column("key_hint", sa.String(10), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("user_id", "slug", name="uq_channel_apps_user_slug"),
    )
    op.create_index("ix_channel_apps_user_id", "channel_apps", ["user_id"])
    op.create_index("ix_channel_apps_path_secret", "channel_apps", ["path_secret"])

    op.create_table(
        "channel_bindings",
        sa.Column("channel_binding_id", sa.String(36), primary_key=True),
        sa.Column("channel_app_id", sa.String(36), nullable=False),
        sa.Column("user_id", sa.String(100), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("external_group_id", sa.String(100), nullable=False),
        sa.Column("display_name", sa.Unicode(255), nullable=True),
        sa.Column("agent_slug", sa.String(100), nullable=True),
        sa.Column("conversation_id", sa.String(36), nullable=True),
        sa.Column("inbound_enabled", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("trigger_on_mention", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["channel_app_id"], ["channel_apps.channel_app_id"],
            name="fk_channel_bindings_channel_app_id",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("channel_app_id", "external_group_id", name="uq_channel_binding_group"),
    )
    op.create_index("ix_channel_bindings_channel_app_id", "channel_bindings", ["channel_app_id"])
    op.create_index("ix_channel_bindings_user_id", "channel_bindings", ["user_id"])
    op.create_index("ix_channel_bindings_project_id", "channel_bindings", ["project_id"])
    op.create_index("ix_channel_bindings_conversation_id", "channel_bindings", ["conversation_id"])


def downgrade() -> None:
    op.drop_index("ix_channel_bindings_conversation_id", table_name="channel_bindings")
    op.drop_index("ix_channel_bindings_project_id", table_name="channel_bindings")
    op.drop_index("ix_channel_bindings_user_id", table_name="channel_bindings")
    op.drop_index("ix_channel_bindings_channel_app_id", table_name="channel_bindings")
    op.drop_table("channel_bindings")
    op.drop_index("ix_channel_apps_path_secret", table_name="channel_apps")
    op.drop_index("ix_channel_apps_user_id", table_name="channel_apps")
    op.drop_table("channel_apps")
