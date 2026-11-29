"""Durable desired-state revisions for cross-host networks (#436)

Revision ID: a436d2c68fa1
Revises: a436c1b57e90
Create Date: 2026-11-29 01:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a436d2c68fa1"
down_revision: Union[str, None] = "a436c1b57e90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "cluster_network_revisions",
        sa.Column("network_uid", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("hosts", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("network_uid"),
    )


def downgrade() -> None:
    op.drop_table("cluster_network_revisions")
