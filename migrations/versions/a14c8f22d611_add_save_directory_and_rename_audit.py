"""Add configurable destination and rename audit details.

Revision ID: a14c8f22d611
Revises: 89ac72f0d1b4
Create Date: 2026-11-16
"""
from alembic import op
import sqlalchemy as sa


revision = "a14c8f22d611"
down_revision = "89ac72f0d1b4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "app_setting",
        sa.Column("key", sa.String(length=80), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
    with op.batch_alter_table("audit_event", schema=None) as batch_op:
        batch_op.add_column(sa.Column("new_path", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("audit_event", schema=None) as batch_op:
        batch_op.drop_column("new_path")
    op.drop_table("app_setting")
