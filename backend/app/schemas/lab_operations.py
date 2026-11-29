"""Typed requests and results for the POST node lifecycle routes (#438).

The legacy ``GET .../nodes/{id}/start|stop|wipe`` routes keep their envelope
(``code`` inside HTTP 200). These models describe the newer POST surface:
real HTTP statuses, one structured result per target and a bounded
observation of each node's runtime state.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

LifecycleOperation = Literal["start", "stop", "wipe"]
LifecycleScope = Literal["node", "selected", "all"]
TargetOutcome = Literal["applied", "unchanged", "failed"]
AggregateOutcome = Literal["success", "partial", "fail"]
# ``stopped`` / ``running`` are observed through the runtime registry,
# ``starting`` is a cluster reservation or a start still in flight, and
# ``unknown`` means the owning host cannot be asked.
ObservedState = Literal["stopped", "starting", "running", "unknown"]

MAX_SELECTED_NODES = 200
MAX_WAIT_SECONDS = 120.0


class LifecycleRequest(BaseModel):
    """Which nodes a bulk lifecycle call covers.

    ``node_ids`` omitted selects every node in the lab; an explicit list is
    validated against the lab before anything runs.
    """

    model_config = ConfigDict(extra="forbid")

    node_ids: Annotated[list[Annotated[int, Field(ge=1, strict=True)]], Field(min_length=1, max_length=MAX_SELECTED_NODES)] | None = None

    @field_validator("node_ids")
    @classmethod
    def _unique(cls, value: list[int] | None) -> list[int] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("node_ids must not contain duplicates.")
        return value


class LifecycleFailure(BaseModel):
    """Request-level refusal: nothing was attempted."""

    code: int
    status: Literal["fail"] = "fail"
    message: str
    reason: str | None = None
    data: dict | None = None


class TargetResult(BaseModel):
    """One node's outcome and its last observed runtime state."""

    node_id: int
    name: str
    type: str
    outcome: TargetOutcome
    before: ObservedState
    state: ObservedState
    runtime_state: str | None = None
    host_id: str | None = None
    host_name: str | None = None
    error: str | None = None
    code: str | None = None
    message: str | None = None
    timed_out: bool = False


class OutcomeSummary(BaseModel):
    targets: int
    applied: int
    unchanged: int
    failed: int


class LifecycleResult(BaseModel):
    lab: str
    revision: int
    operation: LifecycleOperation
    scope: LifecycleScope
    outcome: AggregateOutcome
    summary: OutcomeSummary
    results: list[TargetResult]
    results_truncated: bool = False


class LifecycleResponse(BaseModel):
    """HTTP 200: every target was attempted; inspect ``status`` and ``summary``."""

    code: int = 200
    status: Literal["success", "partial"]
    message: str
    data: LifecycleResult


class LifecycleErrorResponse(BaseModel):
    """HTTP 4xx/5xx once targets were attempted and none succeeded.

    ``data`` is the same :class:`LifecycleResult` with ``outcome: "fail"``.
    """

    code: int
    status: Literal["fail"] = "fail"
    message: str
    reason: str | None = None
    data: LifecycleResult | None = None


# ---- wipe approvals -----------------------------------------------------------
# A token asks for a draft bound to itself; a signed-in person approves or
# denies it; the token then applies it once, by opaque id only.

WipeApprovalState = Literal[
    "pending", "approved", "denied", "expired", "stale", "applying", "applied",
]
MAX_APPROVAL_NOTE_CHARS = 500


class WipeApprovalRequest(BaseModel):
    """A token asks for permission to wipe exactly these nodes."""

    model_config = ConfigDict(extra="forbid")

    node_ids: Annotated[list[Annotated[int, Field(ge=1, strict=True)]], Field(min_length=1, max_length=MAX_SELECTED_NODES)]

    @field_validator("node_ids")
    @classmethod
    def _unique(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("node_ids must not contain duplicates.")
        return value


class WipeNode(BaseModel):
    node_id: int
    name: str
    type: str
    template: str
    image: str
    observed: ObservedState


class WipeDecision(BaseModel):
    approve: bool
    by: str
    at: str
    note: str = ""


class WipeDecisionRequest(BaseModel):
    """A signed-in person's answer to a pending request."""

    model_config = ConfigDict(extra="forbid")

    approve: bool
    note: str = Field(default="", max_length=MAX_APPROVAL_NOTE_CHARS)


class WipeApproval(BaseModel):
    """One wipe request: what will happen, who asked, who decided, what happened."""

    id: str
    operation: Literal["wipe"] = "wipe"
    state: WipeApprovalState
    actor: str
    credential_id: str
    credential_name: str
    lab: str
    lab_id: str
    lab_name: str
    revision: int
    nodes: list[WipeNode]
    effects: list[str]
    created_at: str
    expires_at: str
    decision: WipeDecision | None = None
    stale_reason: str | None = None
    outcome: LifecycleResult | None = None


class WipeApprovalResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: WipeApproval


class WipeApprovalListResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: dict[str, list[WipeApproval]]


class WipeApplyResponse(LifecycleResponse):
    """Result of applying an approved wipe; a repeat call replays the first result."""

    approval_id: str
    replayed: bool = False


class WipeApplyErrorResponse(LifecycleErrorResponse):
    approval_id: str
    replayed: bool = False


def approval_id_of(body: Any) -> str | None:
    """The opaque approval id from an apply body, which may carry nothing else."""
    if not isinstance(body, dict) or set(body) != {"approval_id"}:
        return None
    value = body["approval_id"]
    if isinstance(value, str) and 0 < len(value) <= 128:
        return value
    return None
