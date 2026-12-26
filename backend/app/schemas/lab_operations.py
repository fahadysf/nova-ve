"""Typed requests and results for the POST node lifecycle routes (#438).

The legacy ``GET .../nodes/{id}/start|stop|wipe`` routes keep their envelope
(``code`` inside HTTP 200). These models describe the newer POST surface:
real HTTP statuses, one structured result per target and a bounded
observation of each node's runtime state.
"""

from typing import Annotated, Any, Literal

from fastapi import Header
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

# ---- lab identity precondition ------------------------------------------------
# A path can be reused by another lab. A caller that read a lab names its id, and
# the write or lifecycle call is refused unless that lab is still at the path.

LAB_ID_HEADER = "X-Nova-Lab-ID"
MAX_LAB_ID_CHARS = 255
LAB_IDENTITY_REASON = "lab_identity_changed"
LAB_IDENTITY_MESSAGE = "A different lab now occupies this path."
# Optional on every route; the Python default of the parameter must be ``None``.
ExpectedLabId = Annotated[str | None, Header(
    alias=LAB_ID_HEADER, min_length=1, max_length=MAX_LAB_ID_CHARS,
    description="Refuse with `412 lab_identity_changed` unless the lab at this path has this id.",
)]


def lab_identity_matches(data: Any, expected_lab_id: str | None) -> bool:
    """Whether a lab document is the expected one. No expectation always matches;
    a document without an id never satisfies one."""
    if expected_lab_id is None:
        return True
    if not isinstance(data, dict):
        return False
    lab_id = str(data.get("id") or "").strip()
    return bool(lab_id) and lab_id == expected_lab_id.strip()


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
    #: #694 — platform-held config backups kept on a wipe or destroyed by a purge.
    retained_configs: list[dict[str, Any]] = Field(default_factory=list)
    purged_configs: list[dict[str, Any]] = Field(default_factory=list)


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


# ---- durable start/stop operations -------------------------------------------
# Submitted once under an idempotency key, run in the background one target at a
# time, and read back (or cancelled) by id. Wipe is never one of them.

OperationState = Literal[
    "pending", "running", "cancelling", "succeeded", "partial", "failed", "cancelled", "interrupted",
]
OperationTargetStatus = Literal[
    "pending", "running", "applied", "unchanged", "failed", "cancelled", "interrupted",
]
MAX_OPERATION_TARGETS = 500
MAX_OPERATION_WAIT_SECONDS = 60.0
MAX_OPERATION_PAGE = 50


class OperationRequest(LifecycleRequest):
    """Start or stop the listed nodes, or every node when ``node_ids`` is omitted."""

    operation: Literal["start", "stop"]
    expected_revision: Annotated[int, Field(ge=0, strict=True)] | None = None
    expected_lab_id: Annotated[str, Field(min_length=1, max_length=MAX_LAB_ID_CHARS)] | None = None


class OperationTarget(BaseModel):
    """One node. ``before``/``state`` are null until the target has run."""

    node_id: int
    name: str
    type: str
    status: OperationTargetStatus
    before: ObservedState | None = None
    state: ObservedState | None = None
    runtime_state: str | None = None
    host_id: str | None = None
    host_name: str | None = None
    error: str | None = None
    code: str | None = None
    message: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


class OperationCounts(BaseModel):
    targets: int
    pending: int = 0
    running: int = 0
    applied: int = 0
    unchanged: int = 0
    failed: int = 0
    cancelled: int = 0
    interrupted: int = 0


class OperationSummary(BaseModel):
    id: str
    operation: Literal["start", "stop"]
    scope: Literal["selected", "all"]
    state: OperationState
    done: bool
    lab: str
    lab_id: str
    lab_name: str
    revision: int
    actor: str
    credential_kind: Literal["token", "session", "login"]
    credential_id: str | None = None
    cancel_requested: bool = False
    cancel_reason: str | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    summary: OperationCounts


class OperationDetail(OperationSummary):
    targets: list[OperationTarget]


class OperationResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: OperationDetail
    replayed: bool = False


class OperationPage(BaseModel):
    operations: list[OperationSummary]
    next_offset: int | None = None


class OperationListResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: OperationPage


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
    #: #694 — ``True`` also destroys platform-held config backups; ``False`` keeps them.
    purge: bool = False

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
    purge: bool = False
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


# ---- config restore approvals ---------------------------------------------------
# #767 task 12: a token's POST restore does not execute — it asks for a draft
# bound to itself, exactly like the wipe approvals above. The account's
# signed-in user reads the effects and decides; applying lands in task 12b.

ConfigRestoreApprovalState = Literal[
    "pending", "approved", "denied", "expired", "stale", "applying", "applied",
]


class ConfigRestoreApplyOutcome(BaseModel):
    """The recorded result of applying an approval, metadata only.

    A client that lost the apply response reads this back through the
    approval's GET route. It carries the HTTP status, the restore outcome
    (or ``failed``) and counts or the typed reason — never configuration
    payload or diff text.
    """

    status: int
    outcome: str
    reason: str | None = None
    counts: dict[str, int] | None = None


class ConfigRestoreDecision(BaseModel):
    approve: bool
    by: str
    at: str
    note: str = ""


class ConfigRestoreDecisionRequest(BaseModel):
    """A signed-in person's answer to a pending config-restore request."""

    model_config = ConfigDict(extra="forbid")

    approve: bool
    note: str = Field(default="", max_length=MAX_APPROVAL_NOTE_CHARS)


class ConfigRestoreSide(BaseModel):
    """One side of a reviewed file: provenance, size and digest only."""

    fs: str | None = None
    disk_path: str | None = None
    bytes: int | None = None
    sha256: str | None = None
    member: str | None = None


class ConfigRestoreFile(BaseModel):
    """What restoring does to one recipe path — never its content."""

    path: str
    action: Literal["create", "replace", "unchanged", "disk_only"]
    deletes: bool = False
    current: ConfigRestoreSide | None = None
    archive: ConfigRestoreSide | None = None


class ConfigRestoreEffects(BaseModel):
    requires_stopped: bool
    downtime: str
    summary: str


class ConfigRestoreArchive(BaseModel):
    name: str
    manifest_sha256: str
    template: str | None = None
    image: str | None = None
    consistency: str | None = None


class ConfigRestoreApproval(BaseModel):
    """One config-restore request: what would change, who asked, who decided.

    ``operation`` is ``config_restore`` for QEMU recipe archives (#767) and
    ``nvram_restore`` for versioned NVRAM recovery points (#796 task 12); the
    same queue decides both.
    """

    id: str
    operation: Literal["config_restore", "nvram_restore"] = "config_restore"
    state: ConfigRestoreApprovalState
    actor: str
    credential_id: str
    credential_name: str
    lab: str
    lab_id: str
    lab_name: str
    revision: int
    node_id: int
    node_name: str
    node_type: str
    node_template: str
    node_image: str
    stopped: bool
    archive: ConfigRestoreArchive
    counts: dict[str, int]
    files: list[ConfigRestoreFile]
    acknowledged: bool
    review_digest: str
    effects: ConfigRestoreEffects
    created_at: str
    expires_at: str
    decision: ConfigRestoreDecision | None = None
    stale_reason: str | None = None
    apply: ConfigRestoreApplyOutcome | None = None


class ConfigRestoreApprovalResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: ConfigRestoreApproval


class ConfigRestoreApprovalListResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: dict[str, list[ConfigRestoreApproval]]


class ConfigRestoreApplyRequest(BaseModel):
    """Body of the token's apply route (#767, task 12b).

    Strict and opaque: exactly one ``approval_id`` names the approval to
    apply. Nothing else may ride the body — no digest, no payload, no flags:
    the approval already binds the review the server computed.
    """

    model_config = ConfigDict(extra="forbid")

    approval_id: Annotated[str, Field(min_length=1, max_length=128)]


class ConfigRestoreApplyResponse(BaseModel):
    """Result of applying an approved config restore; a repeat call replays the recorded result."""

    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: dict[str, Any]
    approval_id: str
    replayed: bool = False
