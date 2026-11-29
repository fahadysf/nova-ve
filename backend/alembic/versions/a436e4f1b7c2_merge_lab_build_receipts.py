"""Merge the cluster and lab build receipt migration branches (#436)

Revision ID: a436e4f1b7c2
Revises: a436d2c68fa1, c3a4b8129439
Create Date: 2026-11-29 19:30:00.000000

"""
from typing import Sequence, Union


revision: str = "a436e4f1b7c2"
down_revision: Union[str, Sequence[str], None] = ("a436d2c68fa1", "c3a4b8129439")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
