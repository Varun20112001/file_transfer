"""Add scoped public file shares.

Revision ID: c7f4a9b2d361
Revises: a14c8f22d611
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa


revision = "c7f4a9b2d361"
down_revision = "a14c8f22d611"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "share",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("owner_user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("public_base_url", sa.String(length=512), nullable=False),
        sa.Column("passcode_hash", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["owner_user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    for column in ("owner_user_id", "created_at", "expires_at", "revoked_at"):
        op.create_index(f"ix_share_{column}", "share", [column], unique=False)

    op.create_table(
        "share_entry",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("share_id", sa.Integer(), nullable=False),
        sa.Column("drive", sa.String(length=3), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("item_type", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.ForeignKeyConstraint(["share_id"], ["share.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_share_entry_share_id", "share_entry", ["share_id"], unique=False)

    op.create_table(
        "share_access_event",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("share_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=24), nullable=False),
        sa.Column("drive", sa.String(length=3), nullable=True),
        sa.Column("path", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["share_id"], ["share.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in ("share_id", "action", "created_at"):
        op.create_index(f"ix_share_access_event_{column}", "share_access_event", [column], unique=False)


def downgrade():
    op.drop_table("share_access_event")
    op.drop_table("share_entry")
    op.drop_table("share")
