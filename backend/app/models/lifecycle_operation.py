# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Durable node start/stop operations (#438).

One row per operation submitted for background execution: what was asked, for
which lab and nodes, under whose authority, and what happened to each target.
The row is the history a client reads back after losing a response, and the
idempotency record that keeps a retry from running anything twice.

No credential is stored. ``token_id`` names a personal access token row,
``credential_label`` is its public prefix, and ``credential_proof`` is a keyed
digest that only tells whether the submitting browser session is still the
account's session. The digest is cleared when the operation ends.

Timestamps are epoch seconds, as in ``users``.
"""

from sqlalchemy import JSON, BigInteger, Column, ForeignKey, Integer, String, UniqueConstraint, Uuid

from app.database import Base


class LifecycleOperationRecord(Base):
    __tablename__ = "lifecycle_operations"
    __table_args__ = (
        UniqueConstraint("owner", "principal_key", "key_hash", name="uq_lifecycle_operations_idempotency"),
    )

    id = Column(String(32), primary_key=True)
    owner = Column(String(64), ForeignKey("users.username", ondelete="CASCADE"), nullable=False, index=True)
    # The token's id, or "account" for the account's own sign-in: the namespace
    # of idempotency keys, and what a token may read back.
    principal_key = Column(String(64), nullable=False)
    key_hash = Column(String(64), nullable=False)
    request_digest = Column(String(64), nullable=False)

    credential_kind = Column(String(8), nullable=False)  # token | session | login
    token_id = Column(Uuid(as_uuid=True), nullable=True)
    credential_label = Column(String(32), nullable=True)
    credential_proof = Column(String(64), nullable=True)
    credential_expires_at = Column(BigInteger, nullable=True)

    # LABS_DIR-relative canonical filename, and the identity read at submission.
    lab_path = Column(String(1024), nullable=False)
    lab_id = Column(String(64), nullable=False)
    lab_name = Column(String(255), nullable=False)
    revision = Column(Integer, nullable=False)

    operation = Column(String(8), nullable=False)
    scope = Column(String(8), nullable=False)
    state = Column(String(16), nullable=False)
    cancel_reason = Column(String(32), nullable=True)
    targets = Column(JSON, nullable=False)

    created_at = Column(BigInteger, nullable=False)
    started_at = Column(BigInteger, nullable=True)
    finished_at = Column(BigInteger, nullable=True)
