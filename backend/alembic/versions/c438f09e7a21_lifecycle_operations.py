"""Durable node lifecycle operations (#438)

Revision ID: c438f09e7a21
Revises: b7c41e9a438d
Create Date: 2026-11-30 09:00:00.000000

History and idempotency records for background start/stop operations. No
credential is stored. The rows cascade from ``users``.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c438f09e7a21"
down_revision: Union[str, None] = "b7c41e9a438d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "lifecycle_operations",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column(
            "owner", sa.String(length=64),
            sa.ForeignKey("users.username", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("principal_key", sa.String(length=64), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("request_digest", sa.String(length=64), nullable=False),
        sa.Column("credential_kind", sa.String(length=8), nullable=False),
        sa.Column("token_id", sa.Uuid(), nullable=True),
        sa.Column("credential_label", sa.String(length=32), nullable=True),
        sa.Column("credential_proof", sa.String(length=64), nullable=True),
        sa.Column("credential_expires_at", sa.BigInteger(), nullable=True),
        sa.Column("lab_path", sa.String(length=1024), nullable=False),
        sa.Column("lab_id", sa.String(length=64), nullable=False),
        sa.Column("lab_name", sa.String(length=255), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("operation", sa.String(length=8), nullable=False),
        sa.Column("scope", sa.String(length=8), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("cancel_reason", sa.String(length=32), nullable=True),
        sa.Column("targets", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("started_at", sa.BigInteger(), nullable=True),
        sa.Column("finished_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("owner", "principal_key", "key_hash", name="uq_lifecycle_operations_idempotency"),
    )
    op.create_index(op.f("ix_lifecycle_operations_owner"), "lifecycle_operations", ["owner"])


def downgrade() -> None:
    op.drop_index(op.f("ix_lifecycle_operations_owner"), table_name="lifecycle_operations")
    op.drop_table("lifecycle_operations")
