"""Durable create-only lab build receipts (#439)."""

from alembic import op
import sqlalchemy as sa

revision = "c3a4b8129439"
down_revision = "d739ecadacf3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lab_build_receipts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("lab_id", sa.Uuid(), sa.ForeignKey("labs.id", ondelete="CASCADE")),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("owner", sa.String(64), nullable=False),
        sa.Column("key_hash", sa.String(64)),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("response", sa.JSON(), nullable=False),
        sa.Column("registration", sa.JSON(), nullable=True),
    )
    op.create_index("ix_lab_build_receipts_filename", "lab_build_receipts", ["filename"])


def downgrade() -> None:
    op.drop_table("lab_build_receipts")
