# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Controller-owned cluster state (#436). Agents never access the database."""

from sqlalchemy import JSON, BigInteger, Boolean, Column, Float, Index, Integer, String, Text, text

from app.database import Base


class ClusterHost(Base):
    __tablename__ = "cluster_hosts"
    __table_args__ = (
        Index(
            "uq_cluster_hosts_local", "is_local", unique=True,
            postgresql_where=text("is_local"), sqlite_where=text("is_local"),
        ),
    )

    id = Column(String(36), primary_key=True)
    name = Column(String(128), nullable=False)
    is_local = Column(Boolean, nullable=False, default=False)
    # Agent endpoint; empty for the in-process local host.
    address = Column(String(255), nullable=False, default="")
    port = Column(Integer, nullable=False, default=0)
    tunnel_port = Column(Integer, nullable=False, default=0)
    underlay_interface = Column(String(32), nullable=False, default="")
    drained = Column(Boolean, nullable=False, default=False)
    created_at = Column(BigInteger, nullable=False)
    last_seen = Column(BigInteger, nullable=True)
    last_error = Column(Text, nullable=True)
    # Last telemetry sample reported by the agent (version, capabilities, resources).
    report = Column(JSON, nullable=False, default=dict)
    checks = Column(JSON, nullable=False, default=list)


class ClusterEnrollment(Base):
    __tablename__ = "cluster_enrollments"

    id = Column(String(32), primary_key=True)
    # SHA-256 of the one-time secret. It is also the key of the enrollment MAC,
    # so it is as sensitive as the secret until the enrollment is used or expires.
    token_hash = Column(String(64), nullable=False)
    name = Column(String(128), nullable=False, default="")
    created_by = Column(String(64), nullable=False)
    created_at = Column(BigInteger, nullable=False)
    expires_at = Column(BigInteger, nullable=False)
    used_at = Column(BigInteger, nullable=True)
    host_id = Column(String(36), nullable=True)


class ClusterPlacement(Base):
    """One row per cluster-managed node: assignment, reservation and operation."""

    __tablename__ = "cluster_placements"

    lab_id = Column(String(64), primary_key=True)
    node_id = Column(Integer, primary_key=True)
    lab_path = Column(Text, nullable=False, default="")
    owner = Column(String(64), nullable=True, index=True)
    host_id = Column(String(36), nullable=False, index=True)
    # Host holding the node's writable disk / saved state; NULL when none exists.
    data_host_id = Column(String(36), nullable=True)
    # reserved | running | unknown | stopped | failed
    state = Column(String(16), nullable=False)
    kind = Column(String(16), nullable=False, default="")
    cpu = Column(Float, nullable=True)
    ram_mb = Column(Integer, nullable=True)
    operation_id = Column(String(36), nullable=False)
    revision = Column(BigInteger, nullable=False, default=1)
    # Digest of the interface attachments last applied by the agent.
    link_digest = Column(String(64), nullable=False, default="")
    error = Column(Text, nullable=True)
    # Cross-host network identities this node is attached to.
    networks = Column(JSON, nullable=False, default=list)
    updated_at = Column(BigInteger, nullable=False)


class ClusterNetworkRecord(Base):
    """Persistent identity of a cross-host logical network."""

    __tablename__ = "cluster_networks"

    network_uid = Column(String(64), primary_key=True)
    lab_id = Column(String(64), nullable=False, index=True)
    network_id = Column(Integer, nullable=False)
    bridge = Column(String(32), nullable=False)
    vni = Column(Integer, nullable=False, unique=True)
    mtu = Column(Integer, nullable=False)
    service_host_id = Column(String(36), nullable=True)
    # Last intent sent to agents (wire form) and per-host observations.
    intent = Column(JSON, nullable=False, default=dict)
    service_runtime = Column(JSON, nullable=False, default=dict)
    # Every host that may still hold host state for this network.
    participants = Column(JSON, nullable=False, default=list)
    observed = Column(JSON, nullable=False, default=dict)
    # Set when the network is no longer wanted; the row (and VNI) is released
    # only after every participant confirms removal.
    deleting = Column(Boolean, nullable=False, default=False)
    updated_at = Column(BigInteger, nullable=False)


class ClusterNetworkRevision(Base):
    """Desired-state counter of a network identity.

    The row outlives its :class:`ClusterNetworkRecord`: hosts remember the
    newest revision they accepted, so a re-created identity must count on.
    """

    __tablename__ = "cluster_network_revisions"

    network_uid = Column(String(64), primary_key=True)
    revision = Column(BigInteger, nullable=False)
    # Desired state the current revision describes.
    digest = Column(String(64), nullable=False)
    # Hosts that took part and still need the identity released to them.
    hosts = Column(JSON, nullable=False, default=list)
