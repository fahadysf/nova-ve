"""Lab assistant (#438): opt-in assistant beside the canvas.

The HTTP surface is thin on purpose. Every rule lives in
:mod:`app.services.lab_assistant`: one model call per turn; a design validated
by the #439 build operation, positions checked against the open lab's identity
and revision, or an edit batch drafted by the shared edit operation, before they
become a plan; and an apply that replays the stored plan through the canonical
operation with no model call.

Request bodies never carry a model endpoint, a design or positions to apply.
The endpoint comes from server settings only, and an apply names a plan by id.
"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.schemas.user import UserRead
from app.services import lab_assistant_model as model
from app.services.lab_assistant import AssistantRefusal, lab_assistant

router = APIRouter(prefix="/api/lab-assistant", tags=["labs"], responses=COMMON_RESPONSES)

_ID = Path(min_length=1, max_length=64, pattern=r"^[0-9a-f]+$")
SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}


class HintContext(BaseModel):
    """A hint asked for from the task panel. The server reads the step itself; the client sends only which one."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["hint"]
    task_id: int = Field(ge=1)
    step_id: int = Field(ge=1)
    level: Literal["nudge", "command", "solution"]
    # The full solution is asked for twice, like the hint route's.
    confirm: StrictBool = False


class ConsoleOutputContext(BaseModel):
    """"Ask about this output" (#564): the node whose open console the server reads itself. The screen text is never sent."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["console_output"]
    node_id: StrictInt = Field(ge=1)


class RecordingContext(BaseModel):
    """"Summarize this recording" (#564): the id only. The server checks the caller may view it and the model reads it with its own tool."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["recording"]
    recording_id: str = Field(min_length=3, max_length=200, pattern=r"^[0-9]+--[A-Za-z0-9._-]+$")


# What a turn may be started from. Every member forbids extra keys, so no client text can ride along.
_CONTEXT = TypeAdapter(Annotated[HintContext | ConsoleOutputContext | RecordingContext, Field(discriminator="kind")])


class TurnRequest(BaseModel):
    """One user message. ``lab`` is the lab the assistant is open in, if any."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=model.MAX_REQUEST_CHARS * 10)
    conversation_id: str | None = Field(default=None, max_length=64, pattern=r"^[0-9a-f]+$|^$")
    lab: str | None = Field(default=None, max_length=1024)
    mode: Literal["observe", "review", "autonomous"] = "observe"
    # Checked in the route, so a refusal is a ``422 invalid_request`` like the other bad requests.
    context: Any = None


class ApplyRequest(BaseModel):
    """An apply names nothing but the plan; a plan that deletes data needs ``confirm`` as a second confirmation.

    ``revision`` is the lab revision of the review the user approved. When
    given it must still be the plan's: "Check again" binds a plan to the lab as
    it is now, and an approval of the earlier review must not apply that.
    """

    model_config = ConfigDict(extra="forbid")

    confirm: bool = False
    revision: int | None = Field(default=None, ge=0)
    # The plan's ``binding_version`` the user approved: "Check again" may re-bind a plan without a new revision.
    binding_version: int | None = Field(default=None, ge=1)


class AutonomyRequest(BaseModel):
    """Turn Autonomous mode on for one conversation and the lab open in it (#563).

    ``confirm`` must be ``true``: the user's explicit acknowledgement that
    changes are applied without asking. Omitted limits take the
    administrator's caps; larger ones are refused.
    """

    model_config = ConfigDict(extra="forbid")

    conversation_id: str | None = Field(default=None, max_length=64, pattern=r"^[0-9a-f]+$|^$")
    lab: str = Field(min_length=1, max_length=1024)
    minutes: StrictInt | None = None
    max_plans: StrictInt | None = None
    max_config_lines: StrictInt | None = None
    # Anything but JSON ``true`` is refused by the service as ``invalid_request``, never coerced.
    confirm: Any = None


def _credential(request: Request) -> Any:
    """A personal access token in use, if any: the build operation rechecks it."""
    return getattr(request.state, "api_token", None)


def _ok(status: int, data: Any, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": status, "status": "success", "message": message, "data": data})


def _failure(status: int, reason: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"code": status, "status": "fail", "message": message, "reason": reason, **extra}
    )


def _refusal(exc: AssistantRefusal) -> JSONResponse:
    return _failure(exc.status, exc.reason, exc.message)


@router.get("/status", summary="Lab assistant availability, model endpoint and usage")
async def assistant_status(
    request: Request,
    lab: str | None = None,
    current_user: UserRead = Depends(get_current_user),
):
    """What the user should know before sending anything: whether the assistant is on, where the request will go and how much of today's usage remains."""
    try:
        data = await lab_assistant.status(current_user, lab, _credential(request))
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Lab assistant status.")


@router.post("/turns", status_code=202, summary="Start one assistant turn")
async def start_turn(
    body: TurnRequest,
    request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """Ask the configured model. It may read the lab through read-only tools first (observe mode); in review mode it may also request changes, each stored as a plan the user approves (`403 mode_not_allowed` for a mode this user may not use). Progress, tool steps and the result arrive on the turn's event stream; planning never changes a lab."""
    context = None
    if body.context is not None:
        try:
            context = _CONTEXT.validate_python(body.context).model_dump()
        except ValidationError:
            return _failure(422, "invalid_request", "The request context is not one the assistant accepts.")
    try:
        data = await lab_assistant.start_turn(
            current_user, body.message, conversation_id=body.conversation_id or None, lab=body.lab, credential=_credential(request),
            mode=body.mode, app=request.app, context=context,
        )
    except AssistantRefusal as exc:
        return _refusal(exc)
    return JSONResponse(status_code=202, content={"code": 202, "status": "success", "message": "Request started.", "data": data})


@router.get("/turns/{turn_id}/events", summary="Server-sent progress of one assistant turn")
async def turn_events(
    turn_id: Annotated[str, _ID],
    request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """Replays from ``Last-Event-ID`` and ends after the turn's ``done`` event. A client that missed more than the retained journal first receives a ``reset`` snapshot."""
    stream = lab_assistant.events(current_user, turn_id, request.headers.get("last-event-id"))
    try:
        first = await anext(stream)
    except StopAsyncIteration:
        first = None
    except AssistantRefusal as exc:
        return _refusal(exc)

    async def body():
        if first is not None:
            yield first
        async for chunk in stream:
            yield chunk

    return StreamingResponse(body(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/turns/{turn_id}/cancel", summary="Cancel a running assistant turn")
async def cancel_turn(
    turn_id: Annotated[str, _ID],
    current_user: UserRead = Depends(get_current_user),
):
    """Stops the model request; its usage is settled to an estimate. Safe to repeat."""
    try:
        data = await lab_assistant.cancel_turn(current_user, turn_id)
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Request cancelled.")


@router.get("/turns/{turn_id}", summary="Snapshot of one assistant turn")
async def get_turn(
    turn_id: Annotated[str, _ID],
    current_user: UserRead = Depends(get_current_user),
):
    """The turn's state, reply, plan or design error and usage — for a client that cannot follow the event stream."""
    try:
        data = lab_assistant.turn(current_user, turn_id)
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Request loaded.")


@router.get("/conversations/{conversation_id}", summary="One assistant conversation")
async def get_conversation(
    conversation_id: Annotated[str, _ID],
    current_user: UserRead = Depends(get_current_user),
):
    """Messages so far, the plan awaiting review and whether a turn is still running."""
    try:
        data = await lab_assistant.conversation(current_user, conversation_id)
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Conversation loaded.")


@router.get("/plans/{plan_id}", summary="The stored plan awaiting review")
async def get_plan(
    plan_id: Annotated[str, _ID],
    request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """The exact plan and its normalized diff: the design and topology a build would create, the before/after of every move, or the objects an edit adds and renames. A plan for the open lab is compared with the lab's current revision on every read."""
    try:
        data = await lab_assistant.plan(current_user, plan_id, _credential(request))
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Plan loaded.")


@router.post("/plans/{plan_id}/refresh", summary="Check the stored plan against the server again")
async def refresh_plan(
    plan_id: Annotated[str, _ID],
    request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """A build plan is validated again. A layout or edit plan is reviewed again at the lab's current revision, when the stored changes still apply; otherwise it is marked stale with the reason."""
    try:
        data = await lab_assistant.refresh_plan(current_user, plan_id, _credential(request))
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Plan checked.")


@router.post("/plans/{plan_id}/apply", summary="Apply a reviewed plan")
async def apply_plan(
    plan_id: Annotated[str, _ID],
    request: Request,
    body: ApplyRequest | None = None,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Applies the stored plan once, exactly as reviewed. The body is empty: the content comes from the plan. A build creates the lab through the same operation as `POST /api/labs/build?mode=apply`, nodes stopped; a layout moves existing objects through the same operation as `PUT /api/labs/{lab}/layout`, with the reviewed revision as `If-Match`, so a concurrent edit refuses it (`plan_stale`); an edit sends the stored batch through the same operation as `POST /api/labs/{lab}/edits?mode=apply`, bound to the reviewed lab and revision and keyed by the plan. A repeated call returns the stored outcome. An edit that failed without saving, or ended without an answer (`apply_uncertain`), stays confirmable.

Review-mode plans (#562) start, stop or wipe nodes, set a link endpoint, or remove a node, as the signed-in user, once: a second call while one runs answers `busy`. A plan that removes a node or wipes nodes needs the body `{"confirm": true}` (otherwise `confirm_required`). An optional `revision` names the lab revision of the review being approved, and `binding_version` the plan's `binding_version` it showed; when the plan was checked again since (another revision or binding), the call answers `plan_changed` and applies nothing. A plan whose lab or nodes changed since the review answers `plan_stale` and changes nothing; check it again, then approve again."""
    try:
        status, payload = await lab_assistant.apply_plan(
            current_user, plan_id, request=request, db=db, confirm=bool(body and body.confirm),
            revision=body.revision if body is not None else None,
            binding_version=body.binding_version if body is not None else None,
        )
    except AssistantRefusal as exc:
        return _refusal(exc)
    if status >= 400:
        return JSONResponse(status_code=status, content={**payload, "code": status, "status": "fail"})
    kind = payload.get("kind")
    message = {
        "build": "Lab created." if status == 201 else "Plan already applied.",
        "layout": "Layout updated." if not payload.get("replayed") else "Plan already applied.",
        "edit": "Lab updated." if not payload.get("replayed") else "Plan already applied.",
    }.get(kind, "Plan applied." if not payload.get("replayed") else "Plan already applied.")
    return _ok(status, payload, message)


@router.delete("/plans/{plan_id}", summary="Discard a plan")
async def discard_plan(
    plan_id: Annotated[str, _ID],
    current_user: UserRead = Depends(get_current_user),
):
    """Drops the proposal; nothing was changed by planning."""
    try:
        data = await lab_assistant.discard_plan(current_user, plan_id)
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Plan discarded.")


@router.post("/autonomy", status_code=201, summary="Turn Autonomous mode on for a conversation")
async def create_autonomy(
    body: AutonomyRequest,
    current_user: UserRead = Depends(get_current_user),
):
    """Opt in to Autonomous mode (#563) for one conversation and its lab, for a limited time and number of changes: the plans the assistant's review tools store are then applied without asking, as you, except removals, wipes, external networks and new labs. Console configuration is applied too when console access is on, within the line budget and only after a snapshot of the node's configuration. Needs `{"confirm": true}`; a new conversation is started when none is named. One live session per user (`409 grant_active`); it is never extended. Refusals: `422 invalid_request`, `403 mode_not_allowed`, `404 not_found`, `403 access_denied`, `404 lab_not_found`."""
    try:
        data = await lab_assistant.create_grant(
            current_user, lab=body.lab, conversation_id=body.conversation_id or None, minutes=body.minutes,
            max_plans=body.max_plans, max_config_lines=body.max_config_lines, confirm=body.confirm,
        )
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(201, data, "Autonomous mode is on.")


@router.get("/autonomy/{grant_id}", summary="One Autonomous mode session")
async def get_autonomy(
    grant_id: Annotated[str, _ID],
    current_user: UserRead = Depends(get_current_user),
):
    """The session's state, expiry and budgets. A session another user owns, or one lost to a restart, answers `404`."""
    try:
        data = lab_assistant.grant(current_user, grant_id)
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Autonomous session loaded.")


@router.post("/autonomy/{grant_id}/stop", summary="Stop Autonomous mode")
async def stop_autonomy(
    grant_id: Annotated[str, _ID],
    current_user: UserRead = Depends(get_current_user),
):
    """Ends the session at once and cancels its running answer: nothing more is applied. Safe to repeat."""
    try:
        data = await lab_assistant.stop_grant(current_user, grant_id)
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Autonomous mode stopped.")


@router.get("/autonomy/{grant_id}/summary", summary="Changes made in an Autonomous mode session")
async def autonomy_summary(
    grant_id: Annotated[str, _ID],
    current_user: UserRead = Depends(get_current_user),
):
    """Every plan of the session with its outcome, and the topology changes applied, with hints for undoing them. A node with an active practice fault that was not revealed shows its diff as `hidden` (reason `practice_fault`)."""
    try:
        data = await lab_assistant.grant_summary(current_user, grant_id)
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Autonomous session summary.")


@router.post("/autonomy/{grant_id}/summary/refresh", summary="Export the changed nodes again")
async def refresh_autonomy_summary(
    grant_id: Annotated[str, _ID],
    current_user: UserRead = Depends(get_current_user),
):
    """Exports the configuration of each node the session changed through its console once more and returns the summary with fresh diffs. A node that cannot be exported says why in its `diff`. `409 run_in_progress` while one of your console runs is going on."""
    try:
        data = await lab_assistant.refresh_grant_summary(current_user, grant_id)
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(200, data, "Autonomous session summary refreshed.")


@router.post("/autonomy/{grant_id}/nodes/{node_id}/restore", status_code=201,
             summary="Ask to restore a node to its snapshot")
async def restore_autonomy_node(
    grant_id: Annotated[str, _ID],
    node_id: Annotated[int, Path(ge=1, le=100_000)],
    current_user: UserRead = Depends(get_current_user),
):
    """Creates a `console_restore` plan that puts the node's running configuration back to the session's snapshot, from the checkpoint file on the device. Nothing runs until you apply the plan with `{"confirm": true}` (`POST /plans/{id}/apply`); it is never applied automatically and saves nothing, and the plan's `preview.diff.startup_note` says what that leaves in the startup configuration. Refusals: `404 no_snapshot`, `409 snapshot_unrestorable`, `409 node_not_running`, `403 console_disabled`, `403 mode_not_allowed`, `409 too_many_plans`."""
    try:
        data = await lab_assistant.create_restore_plan(current_user, grant_id, node_id)
    except AssistantRefusal as exc:
        return _refusal(exc)
    return _ok(201, data, "Restore plan ready for your confirmation.")
