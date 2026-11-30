# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Link runtime control: the carrier and impairment of link endpoints (#438).

One resource, ``/api/labs/{lab}/links/{link_id}/runtime``, with the same
report from all three of its uses:

* ``GET`` reads it: the settings saved for the link, whether this host can
  control the endpoint, and what is in force on the node right now.
* ``POST`` with ``mode=preflight`` checks a request the same way an apply
  would and changes nothing, so an unsupported target is found before
  anything runs.
* ``POST`` with ``mode=apply`` saves the settings under the caller's expected
  revision and, when the node runs, enforces and reads them back.

``POST /api/labs/{lab}/link-runtime`` (#473) does the same for one or two
endpoints as one change, typically both ends of a point-to-point link: one
revision for both, or nothing at all. It reports each endpoint as above.

The application operation lives in :mod:`app.services.lab_link_runtime`;
this module types the requests and maps errors and outcomes to HTTP.

What can be observed: the kernel reports the shaping and sysfs the TAP. QEMU
acknowledges carrier changes over QMP but cannot report them, so the report
presents that acknowledgement separately from kernel shaping readback. A
caller that must know the guest's view checks it inside the guest.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_serializer

from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import LAB_ACCESS, _scoped_lab_path
from app.schemas.link_impairment import AdvancedImpairment, ObservedAdvancedImpairment
from app.schemas.user import UserRead
from app.services import lab_link_runtime
from app.services import host_net
from app.services.lab_link_runtime import LINK_SETTING_FIELDS, MAX_TARGETS, EndpointChange, LinkRuntimeError
from app.services.lab_lock import LabLockTimeout
from app.services.lab_paths import LabMembershipPathError
from app.services.lab_service import LEGACY_SCHEMA_ERROR
from app.services.runtime_mutex import RuntimeMutexContention

MAX_DELAY_MS = host_net.LINK_SHAPE_LIMITS["delay_ms"]
MAX_JITTER_MS = host_net.LINK_SHAPE_LIMITS["jitter_ms"]
MAX_LOSS_PCT = host_net.LINK_SHAPE_LIMITS["loss_pct"]
MAX_BANDWIDTH_KBPS = host_net.LINK_SHAPE_LIMITS["bandwidth_kbps"]

router = APIRouter(prefix="/api/labs", tags=["links"], responses=COMMON_RESPONSES)
# The paired route is a resource of the lab, not of one link.
paired_router = APIRouter(prefix="/api/labs", tags=["links"], responses=COMMON_RESPONSES)

_LinkId = Annotated[str, Path(min_length=1, max_length=128)]
_Number = Annotated[int, Field(ge=0, strict=True)]
_Revision = Annotated[int, Field(ge=0, strict=True, description=(
    "The lab revision the caller read the link at. A different current "
    "revision is refused with 409 and nothing changes."
))]
_Mode = Literal["preflight", "apply"]
_MODE_DESCRIPTION = (
    "`preflight` only checks and reports; `apply` saves the settings "
    "and enforces them on a running node."
)
_Delay = Annotated[int, Field(ge=0, le=MAX_DELAY_MS, strict=True)] | None
_Jitter = Annotated[int, Field(ge=0, le=MAX_JITTER_MS, strict=True)] | None
_Loss = Annotated[int, Field(ge=0, le=MAX_LOSS_PCT, strict=True)] | None
_Bandwidth = Annotated[int, Field(ge=0, le=MAX_BANDWIDTH_KBPS, strict=True)] | None
_AdvancedSettings = Annotated[AdvancedImpairment | None, Field(
    description="The versioned advanced profile. Omit it to preserve the saved profile.",
)]
_ResetImpairment = Annotated[StrictBool | None, Field(
    description="Clear all basic and advanced impairment. Omit other impairment settings when resetting.",
)]


# -- request ------------------------------------------------------------------


class InterfaceRef(BaseModel):
    """The end of the link to control: one interface of one node."""

    model_config = ConfigDict(extra="forbid")

    node_id: Annotated[int, Field(ge=1, strict=True)]
    interface_index: Annotated[int, Field(ge=0, strict=True)]


class LinkRuntimeRequest(BaseModel):
    """Settings for one link endpoint, and what to do with them.

    The interface must be an endpoint of the link in the path. Every setting
    is optional: one left out keeps its saved value, while ``0`` and
    ``up: false`` are explicit resets. ``bandwidth_kbps`` of ``0`` means no
    limit; ``jitter_ms`` may not exceed ``delay_ms``.
    """

    model_config = ConfigDict(extra="forbid")

    interface: InterfaceRef
    expected_revision: _Revision
    mode: _Mode = Field("apply", description=_MODE_DESCRIPTION)
    up: StrictBool | None = Field(None, description="Guest-visible carrier of the interface.")
    delay_ms: _Delay = None
    jitter_ms: _Jitter = None
    loss_pct: _Loss = None
    bandwidth_kbps: _Bandwidth = Field(None, description="0 leaves the bandwidth unlimited.")
    advanced: _AdvancedSettings = None
    reset_impairment: _ResetImpairment = None


class LinkRuntimeTarget(BaseModel):
    """One endpoint of a paired request: a link, the interface at its node
    end, and its settings, which mean what they mean on the single-link route.

    Shaping on an interface acts on the traffic travelling toward its node,
    so on a point-to-point link the direction from A to B is set on the
    endpoint of B and the direction from B to A on the endpoint of A.
    """

    model_config = ConfigDict(extra="forbid")

    link_id: Annotated[str, Field(min_length=1, max_length=128)]
    interface: InterfaceRef
    up: StrictBool | None = Field(None, description="Guest-visible carrier of the interface.")
    delay_ms: _Delay = None
    jitter_ms: _Jitter = None
    loss_pct: _Loss = None
    bandwidth_kbps: _Bandwidth = Field(None, description="0 leaves the bandwidth unlimited.")
    advanced: _AdvancedSettings = None
    reset_impairment: _ResetImpairment = None


class LinkRuntimePairRequest(BaseModel):
    """Settings for one or two link endpoints, checked, saved and enforced
    as one change: every endpoint is checked before anything is written,
    and all are saved under one revision or none is. Each interface may be
    named once."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: _Revision
    mode: _Mode = Field("apply", description=_MODE_DESCRIPTION)
    targets: Annotated[list[LinkRuntimeTarget], Field(min_length=1, max_length=MAX_TARGETS)]


# -- report -------------------------------------------------------------------


class InterfaceState(BaseModel):
    node_id: int
    interface_index: int
    name: str
    node_type: str


class LinkSettings(BaseModel):
    """The settings of a link endpoint, with advanced options when saved."""

    up: bool
    delay_ms: int
    jitter_ms: int
    loss_pct: int
    bandwidth_kbps: int
    advanced: AdvancedImpairment | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.advanced is None:
            data.pop("advanced", None)
        return data


class SupportReason(BaseModel):
    """Why an endpoint cannot be controlled here: a stable code and a sentence."""

    code: str
    message: str


class TapState(BaseModel):
    """The node's host interface for this endpoint, as the kernel has it."""

    present: bool
    attached: bool
    up: bool


class ImpairmentState(BaseModel):
    """Shaping in force, as ``tc`` reports it. ``None``: could not be read."""

    qdisc: str | None
    delay_ms: int | None
    jitter_ms: int | None
    loss_pct: int | None
    bandwidth_kbps: int | None
    advanced: ObservedAdvancedImpairment | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.advanced is None:
            data.pop("advanced", None)
        return data


class LinkRuntimeObservation(BaseModel):
    """What is in force on the node now, read from the host.

    Nothing is in force while the node is stopped, so everything but
    ``node_state`` is ``null``. ``carrier`` is always ``null``: QEMU cannot
    report a netdev's link state.
    """

    node_state: Literal["stopped", "starting", "running", "unknown"]
    carrier: bool | None = Field(None, description="Always `null`: QEMU has no query for link state.")
    tap: TapState | None = None
    impairment: ImpairmentState | None = None


class LinkRuntimeResult(BaseModel):
    lab: str
    link_id: str
    interface: InterfaceState | None
    network_id: int | None
    mode: Literal["read", "preflight", "apply"]
    revision: int = Field(description="The lab revision this report was made at; after the write for `apply`.")
    changed: bool = Field(description="Whether the saved settings differ from what was there before.")
    supported: bool
    reasons: list[SupportReason]
    advanced_impairment_supported: bool
    advanced_impairment_reason: str | None
    previous: LinkSettings | None = Field(None, description="The saved settings before the request; `null` when there were none.")
    desired: LinkSettings = Field(description="The saved settings now, or the ones the request would save.")
    outcome: Literal["observed", "supported", "unsupported", "unchanged", "pending", "completed", "failed"] = Field(
        description="`failed` appears only in the `data` of a failed paired request or of `reconciliation_required`."
    )
    verification: Literal["verified", "acknowledged", "mismatch", "unverified", "pending"] = Field(
        description=(
            "How far the observation goes. `verified`: every setting was read back and agrees. "
            "`acknowledged`: everything readable agrees and QEMU accepted the carrier command, "
            "which it cannot read back. `mismatch`: something read back differs. `unverified`: "
            "nothing differs but something could not be read. `pending`: the node is not running."
        )
    )
    observed: LinkRuntimeObservation
    notes: list[str]


class LinkRuntimeResponse(BaseModel):
    """HTTP 200. `partial`: the settings were accepted but could not be confirmed, or differ."""

    code: int = 200
    status: Literal["success", "partial"]
    message: str
    data: LinkRuntimeResult


class LinkRuntimeErrorResponse(BaseModel):
    """A refused or failed request.

    `data` is the same report when there is one (an unsupported target), or
    `current_revision` with `expected_revision` for a stale revision.
    """

    code: int
    status: Literal["fail"] = "fail"
    reason: str
    message: str
    data: LinkRuntimeResult | dict | None = None


class LinkRuntimePairResult(BaseModel):
    lab: str
    mode: Literal["preflight", "apply"]
    revision: int = Field(description="The lab revision after the request; one write for every endpoint.")
    changed: bool = Field(description="Whether the saved settings of any endpoint changed.")
    results: list[LinkRuntimeResult] = Field(description="One report per endpoint, in request order.")


class LinkRuntimePairResponse(BaseModel):
    """HTTP 200. `partial`: the settings were accepted, but for at least one
    endpoint they could not be confirmed, or differ."""

    code: int = 200
    status: Literal["success", "partial"]
    message: str
    data: LinkRuntimePairResult


class LinkRuntimePairFailure(BaseModel):
    """The endpoints of a refused or failed paired request, in request order."""

    results: list[LinkRuntimeResult]
    failed_targets: list[str] | None = Field(None, description=(
        "`reconciliation_required` only: the links that may not match their saved settings."
    ))


class LinkRuntimePairErrorResponse(BaseModel):
    """A refused or failed paired request.

    `data` holds a report per endpoint for `unsupported`, `failed` and
    `reconciliation_required`; `link_id` for `invalid_settings`; the
    interface for `duplicate_target` and `interface_mismatch`; and
    `current_revision` with `expected_revision` for a stale revision.
    """

    code: int
    status: Literal["fail"] = "fail"
    reason: str
    message: str
    data: LinkRuntimePairFailure | dict | None = None


_READ_FAILURES = {
    code: {"model": LinkRuntimeErrorResponse, "description": text}
    for code, text in (
        (404, "The lab or the link does not exist."),
        (422, "The lab file is still on the v1 schema (legacy envelope)."),
    )
}
_WRITE_FAILURES = {
    code: {"model": LinkRuntimeErrorResponse, "description": text}
    for code, text in (
        (404, "The lab, the link or its node does not exist."),
        (409, "`revision_mismatch` with the current revision, or `busy`: a start or another "
              "change is in flight on this interface; retry."),
        (422, "Invalid settings, an interface that is not the link's endpoint, or an endpoint "
              "this host cannot control (`unsupported`, with the report in `data`)."),
        (500, "`failed`: the host or QEMU refused a command. Nothing stays changed. "
              "`reconciliation_required`: putting the previous settings back failed too, so the "
              "endpoint may not match its saved settings; the reports are in `data`."),
        (503, "`busy`: the lab is locked or cluster state is not loaded yet; honor `Retry-After`."),
    )
}
_PAIR_FAILURES = {
    code: {"model": LinkRuntimePairErrorResponse, "description": text}
    for code, text in (
        (404, "The lab, a link or its node does not exist."),
        (409, "`revision_mismatch` with the current revision, or `busy`: a start or another "
              "change is in flight on one of the interfaces; retry. Nothing changes."),
        (422, "`invalid_settings` (the link in `data`), `interface_mismatch`, `duplicate_target` "
              "(an interface named twice), or `unsupported`: an endpoint this host cannot "
              "control, with a report per endpoint in `data`. Nothing is saved."),
        (500, "`failed`: the host or QEMU refused a command. The saved settings of every "
              "endpoint were restored and every endpoint already changed on the host was given "
              "its previous settings again. `reconciliation_required`: putting them back failed "
              "too; `failed_targets` names the links that may not match their saved settings. "
              "Both carry a report per endpoint in `data`."),
        (503, "`busy`: the lab is locked or cluster state is not loaded yet; honor `Retry-After`."),
    )
}


# -- wording ------------------------------------------------------------------


def _rate(kbps: int) -> str:
    if kbps >= 1_000_000 and kbps % 1_000_000 == 0:
        return f"{kbps // 1_000_000} Gbit/s"
    if kbps >= 1_000 and kbps % 1_000 == 0:
        return f"{kbps // 1_000} Mbit/s"
    return f"{kbps} kbit/s"


def _describe(settings: dict) -> str:
    parts = ["carrier up" if settings["up"] else "carrier down"]
    impaired = False
    if settings["delay_ms"] or settings["jitter_ms"]:
        impaired = True
        delay = f"{settings['delay_ms']} ms"
        parts.append(f"{delay} delay ±{settings['jitter_ms']} ms" if settings["jitter_ms"] else f"{delay} delay")
    advanced = settings.get("advanced")
    if advanced and advanced["burst_loss"] is not None:
        parts.append("burst loss")
    elif settings["loss_pct"]:
        impaired = True
        parts.append(f"{settings['loss_pct']}% loss")
    if settings["bandwidth_kbps"]:
        impaired = True
        parts.append(_rate(settings["bandwidth_kbps"]))
    if advanced:
        parts.append("advanced impairment")
    elif not impaired and settings["up"]:
        parts.append("no impairment")
    return ", ".join(parts)


def _target(result: LinkRuntimeResult) -> str:
    interface = result.interface
    where = (
        f"node {interface.node_id} interface {interface.interface_index}"
        if interface else "a network endpoint"
    )
    return f"link {result.link_id} ({where})"


def _message(result: LinkRuntimeResult) -> str:
    target, settings = _target(result), _describe(result.desired.model_dump())
    outcome, verification = result.outcome, result.verification
    if outcome == "unsupported":
        return f"{target.capitalize()} cannot be controlled here: {result.reasons[0].message}"
    if outcome == "observed":
        state = {
            "verified": "in force", "acknowledged": "in force as far as the host can tell",
            "mismatch": "not in force", "unverified": "not confirmed",
            "pending": "pending until the node starts",
        }
        return f"{target.capitalize()} is saved with {settings}; {state[verification]}."
    if outcome == "supported":
        return f"{target.capitalize()} can be set to {settings}."
    if outcome == "pending":
        return f"Settings saved for {target}: {settings}. They take effect when the node starts."
    if outcome == "unchanged":
        return f"{target.capitalize()} already has {settings}{_how(verification)}."
    return f"Settings applied to {target}: {settings}{_how(verification)}."


def _how(verification: str) -> str:
    return {
        "verified": " and confirmed by readback",
        "acknowledged": "; QEMU accepted the carrier change and readable shaping was confirmed by readback",
        "unverified": ", but the readback is incomplete",
        "mismatch": ", but the readback differs from the request",
        "pending": "; they take effect when the node starts",
    }[verification]


def _confirmed(result: LinkRuntimeResult) -> bool:
    # A read succeeded whatever it found; a change is `partial` when its
    # effect could not be confirmed or differs from what was asked.
    return result.verification in ("verified", "acknowledged", "pending") or result.mode == "read"


def _response(report: dict) -> LinkRuntimeResponse:
    result = LinkRuntimeResult.model_validate(report)
    return LinkRuntimeResponse(
        status="success" if _confirmed(result) else "partial", message=_message(result), data=result,
    )


def _pair_response(outcome: dict) -> LinkRuntimePairResponse:
    data = LinkRuntimePairResult.model_validate(outcome)
    return LinkRuntimePairResponse(
        status="success" if all(_confirmed(result) for result in data.results) else "partial",
        message=" ".join(_message(result) for result in data.results),
        data=data,
    )


def _failure(error: LinkRuntimeError, lab_path: str) -> JSONResponse:
    if error.reason == "legacy_schema":
        return JSONResponse(
            status_code=422,
            content={"code": 422, "status": "fail", "message": LEGACY_SCHEMA_ERROR, "lab_path": "/" + lab_path},
        )
    content: dict = {"code": error.status, "status": "fail", "reason": error.reason, "message": error.message}
    if error.data is not None:
        content["data"] = error.data
    return JSONResponse(status_code=error.status, content=content, headers=error.headers)


def _busy(status: int, message: str, *, retry_after: bool = False) -> JSONResponse:
    headers = {"Retry-After": "2"} if retry_after else None
    return JSONResponse(
        status_code=status, content={"code": status, "status": "fail", "reason": "busy", "message": message},
        headers=headers,
    )


def _denied(lab_path: str) -> JSONResponse:
    return _failure(LinkRuntimeError(403, "access_denied", "Access denied."), lab_path)


async def _run(user: UserRead, lab_path: str, operation, respond=_response):
    """Resolve the caller's lab path, run the operation and map its refusals."""
    try:
        scoped = _scoped_lab_path(user, lab_path, treat_as_absolute=True)
    except PermissionError:
        return _denied(lab_path)
    try:
        report = await operation(scoped)
    except LinkRuntimeError as exc:
        return _failure(exc, scoped)
    except LabMembershipPathError:
        return _denied(scoped)
    except LabLockTimeout as exc:
        return _busy(503, f"{exc}; retry in 2s", retry_after=True)
    except RuntimeMutexContention as exc:
        return _busy(409, f"{exc}; retry")
    return respond(report)


# -- routes -------------------------------------------------------------------


@router.get(
    "/{lab_path:path}/links/{link_id}/runtime",
    dependencies=[LAB_ACCESS],
    response_model=LinkRuntimeResponse,
    responses=_READ_FAILURES,
    summary="Read a link endpoint: saved settings, support here, and what is in force",
)
async def read_link_runtime(
    lab_path: str,
    link_id: _LinkId,
    current_user: UserRead = Depends(get_current_user),
):
    """Report one link endpoint without changing anything.

    `desired` is what is saved for the link (the defaults when nothing is),
    `supported` says whether this host can control the endpoint, and
    `observed` is read from the node when it runs.
    """
    return await _run(
        current_user, lab_path,
        lambda scoped: lab_link_runtime.lab_link_runtime.inspect(scoped, link_id),
    )


@router.post(
    "/{lab_path:path}/links/{link_id}/runtime",
    dependencies=[LAB_ACCESS],
    response_model=LinkRuntimeResponse,
    responses=_WRITE_FAILURES,
    summary="Check, save and enforce the carrier and impairment of a link endpoint",
)
async def set_link_runtime(
    lab_path: str,
    link_id: _LinkId,
    body: LinkRuntimeRequest,
    current_user: UserRead = Depends(get_current_user),
):
    """Set the link's carrier and its delay, jitter, loss and bandwidth.

    With `mode=preflight` nothing changes: the report says whether the
    request would be accepted and what is in force now. With `mode=apply`
    the settings are saved at `expected_revision` and enforced when the node
    runs; a stopped node keeps them until it starts.
    """
    changes = body.model_dump(include=LINK_SETTING_FIELDS, exclude_unset=True)

    def operation(scoped: str):
        return lab_link_runtime.lab_link_runtime.apply(
            scoped, link_id,
            interface=(body.interface.node_id, body.interface.interface_index),
            expected_revision=body.expected_revision,
            mode=body.mode,
            actor=current_user.username,
            **changes,
        )

    return await _run(current_user, lab_path, operation)


@paired_router.post(
    "/{lab_path:path}/link-runtime",
    dependencies=[LAB_ACCESS],
    response_model=LinkRuntimePairResponse,
    responses=_PAIR_FAILURES,
    summary="Check, save and enforce the settings of one or two link endpoints as one change",
)
async def set_link_runtime_pair(
    lab_path: str,
    body: LinkRuntimePairRequest,
    current_user: UserRead = Depends(get_current_user),
):
    """Set the carrier and impairment of one or two link endpoints together.

    Typically the two ends of a point-to-point link, one per direction.
    With `mode=preflight` nothing changes and each endpoint is reported as
    on the single-link route. With `mode=apply` every endpoint is checked
    first: one this host cannot control refuses the whole request. All are
    then saved under one new revision and enforced where the node runs.
    Should enforcing fail, nothing stays changed, or the failure says which
    endpoints may not match their saved settings.
    """
    targets = [
        EndpointChange(
            target.link_id,
            (target.interface.node_id, target.interface.interface_index),
            target.model_dump(include=LINK_SETTING_FIELDS, exclude_unset=True),
        )
        for target in body.targets
    ]

    def operation(scoped: str):
        return lab_link_runtime.lab_link_runtime.apply_pair(
            scoped, targets,
            expected_revision=body.expected_revision,
            mode=body.mode,
            actor=current_user.username,
        )

    return await _run(current_user, lab_path, operation, _pair_response)
