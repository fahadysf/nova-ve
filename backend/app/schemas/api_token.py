# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Request and response shapes of the personal access token API (#438).

Timestamps travel as ISO 8601 in UTC with a ``Z`` suffix, never as the
epoch seconds the columns store. A listed token carries no secret; only
the creation response does, once, under ``token``.

Scope names live in :mod:`app.services.api_tokens` and are imported inside
the validator: the service builds entries from rows through this module.
"""

from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Every token expires: one day at the shortest, a year at the longest.
MIN_EXPIRES_IN_DAYS = 1
MAX_EXPIRES_IN_DAYS = 365


def utc_iso(epoch: int | None) -> str | None:
    """``1730000000`` -> ``2024-10-27T00:53:20Z``; ``None`` stays ``None``."""
    if epoch is None:
        return None
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_scopes(requested, known: tuple[str, ...]) -> list[str]:
    """``requested`` in canonical order without duplicates.

    Raises ``ValueError`` naming the first unknown scope, and another for
    an empty result: a token that grants nothing is a mistake, not a mode.
    """
    wanted = [str(scope).strip() for scope in requested]
    for scope in wanted:
        if scope not in known:
            raise ValueError(f"unknown scope {scope!r}")
    ordered = [scope for scope in known if scope in wanted]
    if not ordered:
        raise ValueError("at least one scope is required")
    return ordered


class ApiTokenCreate(BaseModel):
    """Body of ``POST /api/account/api-tokens``.

    Unknown fields are refused rather than ignored, so a client cannot
    silently send an ``owner`` or ``role`` the server would drop.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # No control characters; 1-64 visible characters once trimmed.
    name: str = Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f\x7f]+$")
    # Required on purpose: the server never guesses a grant. The read-only
    # default is the client's to send, and a token that grants nothing is
    # refused rather than created.
    scopes: list[str] = Field(min_length=1, max_length=32)
    expires_in_days: int = Field(ge=MIN_EXPIRES_IN_DAYS, le=MAX_EXPIRES_IN_DAYS)
    # LABS_DIR-relative folder or lab file; blank or absent = unrestricted.
    lab_prefix: str | None = Field(default=None, max_length=255)

    @field_validator("scopes")
    @classmethod
    def _known_scopes(cls, scopes: list[str]) -> list[str]:
        from app.services.api_tokens import SCOPES

        return canonical_scopes(scopes, SCOPES)

    @field_validator("lab_prefix")
    @classmethod
    def _blank_is_unrestricted(cls, lab_prefix: str | None) -> str | None:
        return lab_prefix or None


class ApiTokenRead(BaseModel):
    """One token as the list and the revoke response show it — no secret."""

    id: str
    name: str
    prefix: str
    scopes: list[str]
    expires_at: str
    last_used_at: str | None
    lab_prefix: str | None
    revoked_at: str | None

    @classmethod
    def from_row(cls, row) -> "ApiTokenRead":
        return cls(
            id=str(row.id),
            name=row.name,
            prefix=row.prefix,
            scopes=list(row.scopes or []),
            expires_at=utc_iso(row.expires_at),
            last_used_at=utc_iso(row.last_used_at),
            lab_prefix=row.lab_prefix or None,
            revoked_at=utc_iso(row.revoked_at),
        )


class ApiTokenCreated(ApiTokenRead):
    """The one response that carries the secret."""

    token: str
