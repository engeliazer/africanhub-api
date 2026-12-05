"""Add SMS batch queue tables.

Revision ID: gp6e7f8a9b0c
Revises: go5d6e7f8a9b
Create Date: 2026-12-05
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "gp6e7f8a9b0c"
down_revision = "go5d6e7f8a9b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = inspect(conn)
    if inspector.has_table("sms_batches"):
        return

    op.create_table(
        "sms_batches",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("batch_name", sa.String(length=255), nullable=True),
        sa.Column("sender_id", sa.String(length=100), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="processing"),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sms_batches_id", "sms_batches", ["id"])
    op.create_index("ix_sms_batches_batch_name", "sms_batches", ["batch_name"])
    op.create_index("ix_sms_batches_status", "sms_batches", ["status"])

    op.create_table(
        "sms_batch_recipients",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("batch_id", sa.BigInteger(), nullable=False),
        sa.Column("phone", sa.String(length=32), nullable=False),
        sa.Column("recipient_name", sa.String(length=255), nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("sender_id", sa.String(length=100), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("processed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["batch_id"], ["sms_batches.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sms_batch_recipients_id", "sms_batch_recipients", ["id"])
    op.create_index("ix_sms_batch_recipients_batch_id", "sms_batch_recipients", ["batch_id"])
    op.create_index("ix_sms_batch_recipients_status", "sms_batch_recipients", ["status"])


def downgrade() -> None:
    conn = op.get_bind()
    if not inspect(conn).has_table("sms_batches"):
        return
    op.drop_index("ix_sms_batch_recipients_status", table_name="sms_batch_recipients")
    op.drop_index("ix_sms_batch_recipients_batch_id", table_name="sms_batch_recipients")
    op.drop_index("ix_sms_batch_recipients_id", table_name="sms_batch_recipients")
    op.drop_table("sms_batch_recipients")
    op.drop_index("ix_sms_batches_status", table_name="sms_batches")
    op.drop_index("ix_sms_batches_batch_name", table_name="sms_batches")
    op.drop_index("ix_sms_batches_id", table_name="sms_batches")
    op.drop_table("sms_batches")
