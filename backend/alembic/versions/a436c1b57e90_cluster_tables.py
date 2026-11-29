"""Cluster hosts, enrollment, placement and network identity (#436)

Revision ID: a436c1b57e90
Revises: d739ecadacf3
Create Date: 2026-11-29 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a436c1b57e90"
down_revision: Union[str, None] = "d739ecadacf3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "cluster_hosts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("is_local", sa.Boolean(), nullable=False),
        sa.Column("address", sa.String(length=255), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("tunnel_port", sa.Integer(), nullable=False),
        sa.Column("underlay_interface", sa.String(length=32), nullable=False),
        sa.Column("drained", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("last_seen", sa.BigInteger(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("report", sa.JSON(), nullable=False),
        sa.Column("checks", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    # At most one local host row, whatever races on first use.
    op.create_index(
        "uq_cluster_hosts_local", "cluster_hosts", ["is_local"], unique=True,
        postgresql_where=sa.text("is_local"), sqlite_where=sa.text("is_local"),
    )
    op.create_table(
        "cluster_enrollments",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("used_at", sa.BigInteger(), nullable=True),
        sa.Column("host_id", sa.String(length=36), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "cluster_placements",
        sa.Column("lab_id", sa.String(length=64), nullable=False),
        sa.Column("node_id", sa.Integer(), nullable=False),
        sa.Column("lab_path", sa.Text(), nullable=False),
        sa.Column("owner", sa.String(length=64), nullable=True),
        sa.Column("host_id", sa.String(length=36), nullable=False),
        sa.Column("data_host_id", sa.String(length=36), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("cpu", sa.Float(), nullable=True),
        sa.Column("ram_mb", sa.Integer(), nullable=True),
        sa.Column("operation_id", sa.String(length=36), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("link_digest", sa.String(length=64), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("networks", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("lab_id", "node_id"),
    )
    op.create_index(op.f("ix_cluster_placements_owner"), "cluster_placements", ["owner"])
    op.create_index(op.f("ix_cluster_placements_host_id"), "cluster_placements", ["host_id"])
    op.create_table(
        "cluster_networks",
        sa.Column("network_uid", sa.String(length=64), nullable=False),
        sa.Column("lab_id", sa.String(length=64), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("bridge", sa.String(length=32), nullable=False),
        sa.Column("vni", sa.Integer(), nullable=False),
        sa.Column("mtu", sa.Integer(), nullable=False),
        sa.Column("service_host_id", sa.String(length=36), nullable=True),
        sa.Column("intent", sa.JSON(), nullable=False),
        sa.Column("service_runtime", sa.JSON(), nullable=False),
        sa.Column("participants", sa.JSON(), nullable=False),
        sa.Column("observed", sa.JSON(), nullable=False),
        sa.Column("deleting", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("network_uid"),
        sa.UniqueConstraint("vni"),
    )
    op.create_index(op.f("ix_cluster_networks_lab_id"), "cluster_networks", ["lab_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_cluster_networks_lab_id"), table_name="cluster_networks")
    op.drop_table("cluster_networks")
    op.drop_index(op.f("ix_cluster_placements_host_id"), table_name="cluster_placements")
    op.drop_index(op.f("ix_cluster_placements_owner"), table_name="cluster_placements")
    op.drop_table("cluster_placements")
    op.drop_table("cluster_enrollments")
    op.drop_index("uq_cluster_hosts_local", table_name="cluster_hosts")
    op.drop_table("cluster_hosts")
