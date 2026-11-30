# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Personal access tokens (#438).

One row per token an account created for a non-browser client (an MCP
client, a script). The secret itself is never stored: ``token_digest`` is
its SHA-256 and ``prefix`` the leading characters shown in listings so a
person can tell their tokens apart.

The row carries what the token may do (``scopes``, an optional
``lab_prefix`` restriction) and its lifecycle (``created_at``,
``expires_at``, ``last_used_at``, ``revoked_at`` — all epoch seconds, the
convention of the ``users`` table it belongs to).
"""

import uuid

from sqlalchemy import JSON, BigInteger, Column, ForeignKey, String, Uuid
from app.database import Base


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # A token is only ever as alive as its account: deleting the account
    # deletes its tokens at the database, whatever path the deletion takes.
    user_username = Column(
        String(64), ForeignKey("users.username", ondelete="CASCADE"), nullable=False, index=True
    )
    name = Column(String(64), nullable=False)
    # Public identifier: the token's own leading characters, no secret.
    prefix = Column(String(32), nullable=False)
    token_digest = Column(String(64), nullable=False, index=True, unique=True)
    # Granted scopes as written at creation, in canonical order.
    scopes = Column(JSON, nullable=False)
    # LABS_DIR-relative folder (``lanes/alpha``) or lab file
    # (``lanes/alpha/lab.json``) the token is confined to; NULL = no restriction.
    lab_prefix = Column(String(255), nullable=True)
    created_at = Column(BigInteger, nullable=False)
    expires_at = Column(BigInteger, nullable=True)
    last_used_at = Column(BigInteger, nullable=True)
    revoked_at = Column(BigInteger, nullable=True)
