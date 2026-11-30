# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""OpenAPI / Swagger metadata for the nova-ve backend.

Everything here is purely descriptive: it influences the generated
``/api/openapi.json`` and the ``/api/docs`` and ``/api/redoc`` browsers but
does not change request handling or response shapes.  Pulling the per-tag
descriptions, app-level metadata, and shared error responses into one
module keeps ``main.py`` short and keeps each router decorator focused
on its own behaviour.

The endpoint reference is the Swagger UI at ``/api/docs``.
``docs/development/backend.md`` holds the backend module layout; the
published documentation lives at https://docs.nova-ve.com/.  Links in the
description below must be absolute URLs to the published site: the
reverse proxy only forwards ``/api/*``, ``/ws/*`` and ``/html5*`` to this
process, so a repository-relative path would resolve to the web UI.
"""

from __future__ import annotations

from typing import Any, Dict, List, Union

from pydantic import BaseModel, Field

from app.schemas.common import ApiResponse

DOCS_URL = "https://docs.nova-ve.com"


class ErrorEnvelope(BaseModel):
    """Error body written by the backend's own error helpers.

    Mirrors the success envelope (``ApiResponse``) so one decoder covers
    both.  ``code`` repeats the HTTP-like status and ``status`` is
    ``fail`` (older auth and user handlers also send ``error``,
    ``unauthorized`` and ``forbidden``).  Most business errors are sent
    with HTTP 200 and only this body to signal the failure; errors raised
    through ``HTTPException`` use FastAPI's ``{"detail": ...}`` body
    instead (see ``DetailEnvelope`` and ``DetailMessage``).
    """

    code: int = Field(..., examples=[404])
    status: str = Field(..., examples=["fail"])
    message: str = Field(..., examples=["Lab does not exist (60038)."])
    detail: Any = Field(None, description="Optional extra debug context.")


class DetailEnvelope(BaseModel):
    """``HTTPException(detail={...})`` rendering: the envelope nested under ``detail``.

    Returned for a missing or expired session (401) and for a missing
    role (403)."""

    detail: ErrorEnvelope


class DetailMessage(BaseModel):
    """``HTTPException(detail="...")`` rendering: a bare message under ``detail``."""

    detail: str = Field(..., examples=["User not found."])


class ValidationItem(BaseModel):
    """One request-validation error."""

    loc: List[Union[str, int]] = Field(..., examples=[["body", "name"]])
    msg: str
    type: str


class ValidationDetail(BaseModel):
    """Request-validation failure (422): FastAPI's list of errors under ``detail``."""

    detail: List[ValidationItem]


# Tag groups for Swagger UI navigation.  The order here is the order
# Swagger renders them, so put the most operator-facing groups first.
# WebSocket endpoints cannot be described by OpenAPI; the single event
# stream is documented in ``DESCRIPTION`` instead of a tag here.
OPENAPI_TAGS: list[Dict[str, Any]] = [
    {
        "name": "cluster",
        "description": (
            "Compute host enrollment, inventory, capacity, maintenance and "
            "node placement choices for multi-host installations."
        ),
    },
    {
        "name": "auth",
        "description": (
            "Username/password login, logout and the current-user profile. "
            "`POST /api/auth/login` sets the `nova_session` and `nova_user` "
            "cookies and returns a bearer `access_token`; every authenticated "
            "endpoint accepts either. `POST /api/auth/register` is open only "
            "while no account exists (the first account becomes administrator); "
            "afterwards it is administrator-only. A failed login is answered "
            "with HTTP 200 and `code: 401` in the body."
        ),
    },
    {
        "name": "users",
        "description": (
            "User accounts. Administrators list, create, update and delete "
            "accounts; any signed-in user may read and update their own "
            "profile, limited to `email`, `name`, `password` and `html5`. "
            "`cpu` and `ram` are per-owner quotas applied when that user's "
            "nodes start (`-1` = unlimited) and `folder` is the lab folder the "
            "user is scoped to. A duplicate username on create is answered with "
            "HTTP 200 and `code: 400` in the body; deleting an account that "
            "still owns labs returns `409`."
        ),
    },
    {
        "name": "labs",
        "description": (
            "Labs, their nodes and per-node actions: lab CRUD, metadata and the "
            "canvas layout, the topology document, node CRUD (single, batch, "
            "from a template or from a paired template), interfaces, node "
            "lifecycle, consoles, the QEMU command preview, node logs, the node "
            "catalog and IOL snapshots. `start`, `stop` and `wipe` are "
            "state-changing GETs kept for API compatibility. Lab paths are "
            "URL-encoded relative paths: administrators address labs from the "
            "labs root, other users relative to their assigned folder, and the "
            "top-level `Shared` folder is writable by every signed-in user. "
            "Lab delete and move use the `/api/labs/_/` prefix. Also holds "
            "the one-operation lab build (`POST /api/labs/build`), a bounded "
            "packet capture of one running node interface (PCAP download) "
            "and the cross-host view of a lab's networks."
        ),
    },
    {
        "name": "networks",
        "description": (
            "Per-lab networks: bridges, NAT clouds, Bridge-Cloud host bridges "
            "and networks shared from other labs. Create (answers `201`; `409` "
            "on a conflict), patch and delete a network, validate a "
            "configuration before saving it, read the live info panel (members "
            "and DHCP state) and offer or withdraw a network for sharing. Also "
            "holds the idempotent runtime reconcile that re-provisions host "
            "bridges for every network in the lab. See the [VMware deployment "
            "requirements](https://docs.nova-ve.com/operations/vmware-deployment/) "
            "for the VDS portgroup rules that apply to Bridge-Cloud networks on "
            "a VMware hypervisor."
        ),
    },
    {
        "name": "links",
        "description": (
            "Links between node interfaces and networks in a lab: list, create, "
            "delete and patch. Responses carry the lab `revision` for the next "
            "`If-Match` write; contention on an interface is reported as `409`."
        ),
    },
    {
        "name": "folders",
        "description": (
            "Folder hierarchy for organising labs. Administrators see the whole "
            "tree; other users are scoped to their assigned folder, and the "
            "top-level `Shared` folder is read-writable by every signed-in "
            "user. Business errors are answered with HTTP 200 and the `code` in "
            "the body."
        ),
    },
    {
        "name": "list",
        "description": (
            "Template catalogue and per-template images used by the "
            "node-creation dialog: list the templates of a type, list a "
            "template's images, upload an image (administrators) and fetch a "
            "registered node icon."
        ),
    },
    {
        "name": "manage",
        "description": (
            "Lab management views: every lab instance with its state, disk usage "
            "and allocated resources (administrators see the whole tree, other "
            "users their own folder), lab-wide stop and wipe, and a cross-lab "
            "inventory of running nodes (administrators)."
        ),
    },
    {
        "name": "library",
        "description": (
            "The Images & Templates and Icons library pages. Templates: list, "
            "create, upload, edit and delete. Images: list the on-box images with "
            "size and checksum, upload a disk image, verify its checksum and "
            "delete it when nothing references it. Icons: list and upload the "
            "shared node icons. Everything except listing icons is "
            "administrator-only."
        ),
    },
    {
        "name": "snippets",
        "description": (
            "Console snippets. Definition library (`/api/library/snippets`, "
            "administrators): list, view, create, replace, delete, import and "
            "export definitions, and download or remove definition files that "
            "failed validation. Per lab (`/api/labs/{lab_path}/...`): the "
            "snippets a node's attached console may run (`show_all` widens that "
            "to every snippet for the console), a command preview, "
            "starting and cancelling a run, run history and capture downloads."
        ),
    },
    {
        "name": "recordings",
        "description": (
            "Console session recordings: start and stop a recording for the "
            "caller's console session on a node, list a lab's recordings, "
            "delete one, and download the asciinema cast, the raw log or the "
            "ANSI-stripped text. Users see their own recordings; lab owners and "
            "administrators see every recording of the lab."
        ),
    },
    {
        "name": "docker-images",
        "description": (
            "Local Docker images available to lab nodes. Any signed-in user may "
            "list them; marking, unmarking and pulling require an administrator. "
            "Only images that carry a `nova-ve-lab/<name>:<tag>` marker tag are "
            "offered in the node-creation dialog. A failed mark, unmark or pull "
            "is answered with HTTP 200 and `code: 400` in the body."
        ),
    },
    {
        "name": "dynamips",
        "description": (
            "Dynamips (Cisco IOS) support: the image catalogue with calibration "
            "status, and synchronous idle-PC calibration. Calibration boots a "
            "throwaway VM and blocks for about 90 s, up to about 110 s when a "
            "retry is needed. Errors are raised as `HTTPException`, so the body "
            "is FastAPI's `{\"detail\": ...}`."
        ),
    },
    {
        "name": "system",
        "description": (
            "Host and instance information plus operator settings: health "
            "(public, no authentication), status with live runtime and KSM "
            "figures, host disk usage, the installed side-by-side QEMU versions, "
            "editable settings (reading is open to every signed-in user; writing "
            "is administrator-only and applies on backend restart), the IOL "
            "licence (IOURC) status and upload, the Bridge-Cloud and cloud "
            "inventories, the networks offered for sharing, runtime log files "
            "with tail, and the administrator activity log. The root-level "
            "`VERSION`, `local_version` and `online_version` routes are forwarded "
            "by the reverse proxy too (paths match case-insensitively)."
        ),
    },
]


# Shared error responses to spread into router constructors so the spec
# is honest about which non-2xx codes endpoints may return.  These are
# documentation-only — they do not affect runtime behaviour.  Which body
# a code carries varies (see the model classes above); the models are
# unions where more than one shape occurs.
COMMON_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    401: {
        "model": DetailEnvelope,
        "description": (
            "Not authenticated: the `nova_session` and `nova_user` cookies are "
            "missing or expired and no bearer token was sent."
        ),
    },
    403: {
        "model": Union[ErrorEnvelope, DetailEnvelope],
        "description": (
            "Authenticated user lacks the required role (envelope nested under "
            "`detail`), or the lab or folder is outside the caller's scope "
            "(top-level envelope)."
        ),
    },
    404: {
        "model": Union[ErrorEnvelope, DetailMessage],
        "description": (
            "Target resource not found. User, Dynamips, icon and log endpoints "
            "answer with a real 404; lab-scoped endpoints answer with HTTP 200 "
            "and `code: 404` in the body."
        ),
    },
    422: {
        "model": ValidationDetail,
        "description": "Request body or parameters failed validation.",
    },
    503: {
        "model": ErrorEnvelope,
        "description": (
            "Lab is locked by a concurrent operation and the lock could not be "
            "acquired in time; clients should retry after the `Retry-After` "
            "header value (2 s)."
        ),
    },
}


# Top-level description rendered above the Swagger endpoint list.  Keep
# this product-focused and generic — no deployment-specific details.
DESCRIPTION = f"""
nova-ve is a network-emulation platform that runs labs of interconnected
virtual nodes (QEMU, Docker, IOL and Dynamips) on a single Linux host or,
in a multi-host installation, on enrolled compute hosts (see `cluster`).

This backend exposes the REST + WebSocket API the web UI consumes. The
same API is suitable for scripted lab provisioning, CI integration,
and external orchestration.

### Conventions

* **Envelope**: successful responses use `{{code, status, message, data}}`
  with `status: "success"`. Mutating lab responses add a top-level
  `revision` for the next `If-Match` write, link and network responses
  also carry the created or changed `link` / `network` next to the
  envelope, and file, redirect and plain-string responses have no
  envelope.
* **Errors**: read the body of every response. Most business errors — a
  missing lab, node, network or recording, invalid input, a conflict — are
  answered with **HTTP 200** and `{{code, status, message}}` in the body,
  where `code` carries the HTTP-like status (400, 403, 404, 409, 500 …) and
  `status` is `fail` (or `error`, `unauthorized`, `forbidden`).
  Authentication and authorization failures, validation errors, lock
  timeouts and the link and network handlers use the real HTTP status.
  Endpoints that raise `HTTPException` answer with FastAPI's
  `{{"detail": ...}}` body, and request-validation failures are `422` with
  `{{"detail": [...]}}`.
* **Lab paths** are URL-encoded relative paths under the configured labs
  directory and may contain forward slashes to nest labs in folders.
  Administrators address labs from the labs root; other users address labs
  relative to their assigned folder, and the top-level `Shared` folder is
  writable by every signed-in user. A path outside the caller's scope is
  refused with `403`. Lab delete and move use the prefix `/api/labs/_/` so
  that a lab literally named `_` cannot shadow them.
* **Authentication**: call `POST /api/auth/login`. The response sets two
  cookies, `nova_session` and `nova_user` (both are required on later
  calls; Swagger UI sends them automatically), and also returns a bearer
  `access_token` that can be sent as `Authorization: Bearer <token>` —
  paste it into Swagger's **Authorize** button for scripted use.
  WebSocket endpoints accept the cookies only.
* **Concurrency**: every lab read-modify-write runs under an exclusive
  file lock next to the lab file, and folder operations (create, rename or
  delete a folder; create, delete or move a lab) under a folder-namespace
  lock, so concurrent writers queue rather than interleave. A request that
  cannot acquire the lock within the wait window returns `503` with
  `Retry-After: 2`. `PUT /api/labs/{{lab_path}}/topology` and
  `PUT /api/labs/{{lab_path}}/layout` additionally accept an `If-Match`
  header carrying the last seen `revision` and answer `412` when the lab
  changed in the meantime.
* **State-changing GETs**: node `start`, `stop` and `wipe`, the legacy
  `GET /api/auth/logout` and the console launchers (`html5`, `telnet`,
  `rdp`, `external-console`) are GET routes that act on the server. They
  are kept for API compatibility; do not preload them or retry them
  automatically.
* **WebSocket**: `/ws/labs/{{lab_path}}?last_seq=<n>` (scheme `ws` or
  `wss`) streams lab events as JSON frames `{{seq, type, rev, payload}}`.
  It first sends `{{"type": "hello", "seq": …}}`, replays every event after
  `last_seq`, and sends `{{"type": "force_resnapshot"}}` followed by one
  `{{seq, type: "lab_topology", rev, generation, payload}}` frame with the
  whole lab when the replay ring no longer covers `last_seq`. The socket is
  closed with code `1008` when the cookies do not authenticate, the lab is
  outside the caller's scope or the lab does not exist. OpenAPI cannot
  describe WebSocket endpoints, so it is not listed below.

### Related documentation

* [Backend architecture]({DOCS_URL}/development/backend/)
* [VMware deployment requirements]({DOCS_URL}/operations/vmware-deployment/)
"""


CONTACT = {
    "name": "nova-ve",
    "url": "https://github.com/fahadysf/nova-ve",
}


LICENSE_INFO = {
    "name": "Apache 2.0",
    "url": "https://www.apache.org/licenses/LICENSE-2.0",
}


__all__ = [
    "ApiResponse",
    "COMMON_RESPONSES",
    "CONTACT",
    "DESCRIPTION",
    "DOCS_URL",
    "DetailEnvelope",
    "DetailMessage",
    "ErrorEnvelope",
    "LICENSE_INFO",
    "OPENAPI_TAGS",
]
