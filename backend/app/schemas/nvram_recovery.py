# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Request bodies of the NVRAM recovery point API (#796, task 10).

Every body is strict — unknown keys are refused — and every name or digest
a body can carry is a plain identifier: the archive contents themselves
travel only in the versioned download stream, never in JSON.
"""

from pydantic import BaseModel, ConfigDict, Field


class NvramCaptureRequest(BaseModel):
    """Optional capture label, sent as the JSON request body."""

    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, max_length=64)


class NvramCompareRequest(BaseModel):
    """The two published recovery point names to diff by component metadata."""

    model_config = ConfigDict(extra="forbid")

    left: str = Field(min_length=1, max_length=128)
    right: str = Field(min_length=1, max_length=128)


class NvramRestoreReviewRequest(BaseModel):
    """Nothing but the mismatch acknowledgement: the point name is in the path."""

    model_config = ConfigDict(extra="forbid")

    acknowledge_mismatch: bool = False


class NvramRestoreRequest(NvramRestoreReviewRequest):
    """A session restore binds the review the server must recompute.

    ``review_digest`` is 64 lowercase hexadecimal characters, so the body
    can only name a review, never smuggle content. A personal access token
    leaves it out — its POST restore becomes a pending approval the
    account's signed-in user decides (#796 task 12); the token applies the
    approved restore by its opaque approval id.
    """

    model_config = ConfigDict(extra="forbid")

    review_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
