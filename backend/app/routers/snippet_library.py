# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Snippet definition library API (#429).

Administrator-only management of the console snippet definitions behind
``/api/library/snippets``:

* ``GET    /``                      — the library: valid definitions with their
  revision and typed variables, plus the files that failed validation.
* ``GET    /export``                — every definition as one YAML stream.
* ``POST   /import``                — import a YAML stream, all or nothing.
* ``GET    /{id}`` / ``GET /{id}/export`` — one definition, as JSON with its
  YAML source or as a file.
* ``POST   /`` and ``PUT /{id}``    — create, replace or edit a custom
  definition from YAML. Built-ins are read-only.
* ``DELETE /{id}``                  — remove a custom definition.
* ``GET    /files/{filename}/export`` and ``DELETE /files/{filename}`` —
  inspect and remove a custom file that failed validation.

Every save validates the full schema before anything is written, and
writes are atomic. Audit events carry ids and revisions only, never
definition text.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from python_multipart.exceptions import MultipartParseError
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as MultipartUploadFile
from starlette.formparsers import MultiPartException

from app.dependencies import get_current_admin
from app.openapi import COMMON_RESPONSES
from app.routers.library import _UploadTooLarge, _bounded_form, _fail, _ok
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.snippet_definitions import MAX_SNIPPET_BYTES
from app.services.snippet_library import (
    EXPORT_FILENAME,
    SnippetLibraryError,
    SnippetLibraryService,
)

router = APIRouter(
    prefix="/api/library/snippets",
    tags=["snippets"],
    responses=COMMON_RESPONSES,
)

YAML_MEDIA_TYPE = "application/x-yaml"
_DOWNLOAD_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
# The multipart framing around a largest-size import (field names, file name).
MAX_IMPORT_UPLOAD_BYTES = MAX_SNIPPET_BYTES + 8 * 1024
_IMPORT_TOO_LARGE = f"Imports must be {MAX_SNIPPET_BYTES // 1024} KiB or smaller."
_OVERWRITE_VALUES = {"": False, "0": False, "1": True, "true": True, "false": False}


class SnippetBody(BaseModel):
    yaml: str = Field(
        min_length=1,
        max_length=MAX_SNIPPET_BYTES,
        description="One snippet definition as a YAML document.",
    )


def _attachment(filename: str, content: bytes | str) -> Response:
    return Response(
        content,
        media_type=YAML_MEDIA_TYPE,
        headers={**_DOWNLOAD_HEADERS, "Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _refused(exc: SnippetLibraryError) -> dict:
    return _fail(str(exc), code=exc.status, data=exc.data)


# The fixed routes come first so ``/{snippet_id}`` cannot capture them.
@router.get("")
def list_snippets(current_user: UserRead = Depends(get_current_admin)):
    """List the snippet library: definitions, invalid files and limits.

    The deprecated ``used_by`` field is always empty.
    """
    return _ok("Snippet library listed.", SnippetLibraryService().library())


@router.get("/export")
def export_library(current_user: UserRead = Depends(get_current_admin)):
    """Download every definition as one multi-document YAML file."""
    try:
        return _attachment(EXPORT_FILENAME, SnippetLibraryService().export_all())
    except SnippetLibraryError as exc:
        return _refused(exc)


@router.post(
    "/import",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                            "overwrite": {"type": "string", "enum": ["0", "1"]},
                        },
                    },
                },
            },
        },
    },
)
async def import_snippets(
    request: Request,
    current_user: UserRead = Depends(get_current_admin),
):
    """Import definitions from a YAML stream (one or more documents).

    All-or-nothing: every document must validate and the library must have
    room before the first file is written. Definitions already present with
    the same revision are left alone; a different custom definition needs
    ``overwrite=1``. Administrator auth runs first, then the body is
    bounded before it is parsed.
    """
    try:
        # Administrator auth is the dependency above: it runs before any of
        # the body is read.
        async with await _bounded_form(
            request, limit=MAX_IMPORT_UPLOAD_BYTES, too_large=_IMPORT_TOO_LARGE
        ) as form:
            file = form.get("file")
            overwrite = form.get("overwrite")
            if not isinstance(file, MultipartUploadFile) or file.size == 0:
                return _fail("Choose a non-empty YAML file.", code=422)
            if overwrite is not None and (not isinstance(overwrite, str) or overwrite not in _OVERWRITE_VALUES):
                return _fail("overwrite must be 0 or 1.", code=422)
            content = await file.read(MAX_SNIPPET_BYTES + 1)
            imported = await run_in_threadpool(
                SnippetLibraryService().import_stream, content, overwrite=_OVERWRITE_VALUES[overwrite or ""]
            )
    except _UploadTooLarge as exc:
        return _fail(str(exc), code=413)
    except (MultiPartException, MultipartParseError):
        # The parsers' own verdicts (too many parts, invalid framing — the
        # latter is not translated by Starlette): the body was not one YAML
        # file in a form.
        return _fail("Upload one YAML file.", code=422)
    except SnippetLibraryError as exc:
        return _refused(exc)
    await audit_service.record(
        "snippet.import",
        actor=current_user.username,
        target_type="snippet",
        target_id="import",
        target_name="Snippet import",
        detail={
            "imported": imported,
            "count": len(imported),
            "overwrite": _OVERWRITE_VALUES[overwrite or ""],
        },
    )
    return _ok(f"Imported {len(imported)} definition(s).", {"imported": imported})


@router.get("/files/{filename}/export")
def export_invalid_file(
    filename: str,
    current_user: UserRead = Depends(get_current_admin),
):
    """Download a definition file that failed validation, for inspection."""
    try:
        name, content = SnippetLibraryService().invalid_file(filename)
    except SnippetLibraryError as exc:
        return _refused(exc)
    return _attachment(name, content)


@router.delete("/files/{filename}")
async def delete_invalid_file(
    filename: str,
    current_user: UserRead = Depends(get_current_admin),
):
    """Remove a custom definition file that failed validation.

    A file that holds a valid definition is refused: delete that through
    its id instead.
    """
    try:
        removed = await run_in_threadpool(SnippetLibraryService().delete_invalid, filename)
    except SnippetLibraryError as exc:
        return _refused(exc)
    await audit_service.record(
        "snippet.delete",
        actor=current_user.username,
        target_type="snippet",
        target_id=removed.filename,
        target_name=removed.filename,
        detail={"invalid_file": True},
    )
    return _ok("Invalid definition file removed.", {"filename": removed.filename})


@router.post("")
async def create_snippet(
    body: SnippetBody,
    current_user: UserRead = Depends(get_current_admin),
):
    """Create a custom definition from YAML, or replace one with the same id.

    A built-in id is refused: shipped definitions are read-only.
    """
    try:
        detail, created = await run_in_threadpool(SnippetLibraryService().save, body.yaml)
    except SnippetLibraryError as exc:
        return _refused(exc)
    await audit_service.record(
        "snippet.create" if created else "snippet.update",
        actor=current_user.username,
        target_type="snippet",
        target_id=detail["id"],
        target_name=detail["name"],
        detail={"revision": detail["revision"], "source": detail["source"]},
    )
    return _ok("Snippet created." if created else "Snippet replaced.", detail)


@router.get("/{snippet_id}")
def get_snippet(
    snippet_id: str,
    current_user: UserRead = Depends(get_current_admin),
):
    """One definition with its YAML source."""
    try:
        return _ok("Snippet loaded.", SnippetLibraryService().detail(snippet_id))
    except SnippetLibraryError as exc:
        return _refused(exc)


@router.get("/{snippet_id}/export")
def export_snippet(
    snippet_id: str,
    current_user: UserRead = Depends(get_current_admin),
):
    """Download one definition's YAML file."""
    try:
        # The id is validated on the way in, so it is a safe file name.
        return _attachment(f"{snippet_id}.yml", SnippetLibraryService().definition_text(snippet_id))
    except SnippetLibraryError as exc:
        return _refused(exc)


@router.put("/{snippet_id}")
async def replace_snippet(
    snippet_id: str,
    body: SnippetBody,
    current_user: UserRead = Depends(get_current_admin),
):
    """Replace a custom definition; the YAML must declare the same id."""
    try:
        detail = await run_in_threadpool(SnippetLibraryService().replace, snippet_id, body.yaml)
    except SnippetLibraryError as exc:
        return _refused(exc)
    await audit_service.record(
        "snippet.update",
        actor=current_user.username,
        target_type="snippet",
        target_id=detail["id"],
        target_name=detail["name"],
        detail={"revision": detail["revision"], "source": detail["source"]},
    )
    return _ok("Snippet updated.", detail)


@router.delete("/{snippet_id}")
async def delete_snippet(
    snippet_id: str,
    current_user: UserRead = Depends(get_current_admin),
):
    """Remove a custom definition. Runs that used it stay in history."""
    try:
        removed = await run_in_threadpool(SnippetLibraryService().delete, snippet_id)
    except SnippetLibraryError as exc:
        return _refused(exc)
    await audit_service.record(
        "snippet.delete",
        actor=current_user.username,
        target_type="snippet",
        target_id=removed["id"],
        target_name=removed["name"],
        detail={"revision": removed["revision"], "source": removed["source"]},
    )
    return _ok("Snippet deleted.", {"id": removed["id"]})
