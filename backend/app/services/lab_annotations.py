# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Authored plain-text notes on a lab's canvas (#438).

Notes live in the lab's ``textobjects`` list beside whatever else an import or a
build left there. Only a record of exactly this shape is a note::

    {"id": 3, "type": "plain_text", "text": "Core site", "left": 120, "top": 40}

Every other record (imported EVE-NG objects, free-form build values, a note
somebody hand-edited out of bounds) is kept exactly as it is: never listed,
rendered, rewritten or removed. A ``textobjects`` value that is not a list is
left alone and notes cannot be edited in that lab.

Text is data, never markup: it is bounded, may break lines, and may not contain
tag-like sequences or invisible control and direction-override characters.
Changes travel in the ordinary edit batch, so they are revision-bound, reviewed
in its diff and saved with the rest of it. Nothing here touches the host.
"""

import re
import unicodedata
from collections import Counter

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from app.services.lab_edit_removals import EditError
from app.services.lab_service import _high_water_mark, _set_high_water

ANNOTATION_TYPE = "plain_text"
HIGH_WATER_FIELD = "last_annotation_id"
#: Kept small on purpose: a keyed edit's receipt, which holds the diff, is
#: stored in the lab file.
MAX_TEXT_CHARS = 1000
MAX_TEXT_LINES = 40
MAX_ANNOTATION_OPERATIONS = 50
#: Notes one lab may hold. Records this module does not manage do not count.
MAX_ANNOTATIONS = 200
MAX_COORDINATE = 100_000
MAX_ID = 2**31 - 1

_RECORD_FIELDS = frozenset({"id", "type", "text", "left", "top"})
# What an HTML parser would read as the start of a tag, comment or declaration.
# "a < b" and "->" stay ordinary text.
_MARKUP = re.compile(r"<[A-Za-z!/?]")
_DIRECTION_OVERRIDES = frozenset("‪‫‬‭‮⁦⁧⁨⁩")


def check_text(value: str) -> str:
    """``value`` if it is acceptable note text; otherwise why it is not."""
    if not value.strip():
        raise ValueError("note text cannot be blank")
    if len(value) > MAX_TEXT_CHARS:
        raise ValueError(f"note text is limited to {MAX_TEXT_CHARS} characters")
    if value.count("\n") >= MAX_TEXT_LINES:
        raise ValueError(f"note text is limited to {MAX_TEXT_LINES} lines")
    for char in value:
        if char in "\n\t":
            continue
        if char in _DIRECTION_OVERRIDES or unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp"):
            raise ValueError(f"note text cannot contain the control character U+{ord(char):04X}")
    if _MARKUP.search(value):
        raise ValueError("notes are plain text: '<' cannot be followed by a letter, '/', '!' or '?'")
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _coordinate():
    return Field(default=None, ge=-MAX_COORDINATE, le=MAX_COORDINATE)


class AddAnnotation(_Strict):
    """A new note. ``ref`` is local to the batch; the lab assigns the id."""

    ref: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    left: int = Field(ge=-MAX_COORDINATE, le=MAX_COORDINATE)
    top: int = Field(ge=-MAX_COORDINATE, le=MAX_COORDINATE)

    _plain = field_validator("text")(check_text)


class UpdateAnnotation(_Strict):
    """New text or position for one note. Omitted fields keep their value."""

    id: int = Field(ge=1, le=MAX_ID)
    text: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT_CHARS)
    left: int | None = _coordinate()
    top: int | None = _coordinate()

    @field_validator("text")
    @classmethod
    def plain(cls, value):
        return value if value is None else check_text(value)

    @model_validator(mode="after")
    def changes(self):
        given = self.model_fields_set & {"text", "left", "top"}
        if not given:
            raise ValueError("give at least one of text, left, top")
        if any(getattr(self, field) is None for field in given):
            raise ValueError("text, left, top cannot be null; omit the ones to leave unchanged")
        return self


class RemoveAnnotation(_Strict):
    """A note to delete, named by the id and the exact text its author saw."""

    id: int = Field(ge=1, le=MAX_ID)
    text: str = Field(max_length=MAX_TEXT_CHARS)


class EditAnnotations(_Strict):
    add: list[AddAnnotation] = Field(default_factory=list, max_length=MAX_ANNOTATION_OPERATIONS)
    update: list[UpdateAnnotation] = Field(default_factory=list, max_length=MAX_ANNOTATION_OPERATIONS)
    remove: list[RemoveAnnotation] = Field(default_factory=list, max_length=MAX_ANNOTATION_OPERATIONS)

    @model_validator(mode="after")
    def bounded(self):
        if self.count() > MAX_ANNOTATION_OPERATIONS:
            raise ValueError(f"a batch accepts up to {MAX_ANNOTATION_OPERATIONS} note operations")
        return self

    def count(self) -> int:
        return len(self.add) + len(self.update) + len(self.remove)


class Annotation(BaseModel):
    """One note as clients read it."""

    id: int
    text: str
    left: int
    top: int


class AddedAnnotation(Annotation):
    ref: str


class AnnotationContent(BaseModel):
    text: str
    left: int
    top: int


class UpdatedAnnotation(BaseModel):
    id: int
    from_: AnnotationContent = Field(alias="from")
    to: AnnotationContent


class AnnotationDiff(BaseModel):
    added: list[AddedAnnotation] = Field(default_factory=list)
    updated: list[UpdatedAnnotation] = Field(default_factory=list)
    removed: list[Annotation] = Field(default_factory=list)


class _StoredAnnotation(_Strict):
    id: StrictInt = Field(ge=1, le=MAX_ID)
    type: str
    text: str
    left: StrictInt = Field(ge=-MAX_COORDINATE, le=MAX_COORDINATE)
    top: StrictInt = Field(ge=-MAX_COORDINATE, le=MAX_COORDINATE)


def _is_note(record) -> bool:
    if not isinstance(record, dict) or record.keys() != _RECORD_FIELDS or record["type"] != ANNOTATION_TYPE:
        return False
    try:
        check_text(_StoredAnnotation.model_validate(record).text)
    except ValueError:
        return False
    return True


def _view(record: dict) -> dict:
    return {field: record[field] for field in ("id", "text", "left", "top")}


def read_annotations(data: dict) -> dict:
    """The lab's notes, how many other records sit beside them, and whether notes can be edited.

    An id used by two notes is ambiguous, so neither is listed.
    """
    records = data.get("textobjects")
    if records is None:
        return {"annotations": [], "unsupported": 0, "editable": True}
    if not isinstance(records, list):
        return {"annotations": [], "unsupported": len(records) if isinstance(records, dict) else 1, "editable": False}
    found = [record for record in records if _is_note(record)]
    uses = Counter(record["id"] for record in found)
    notes = [_view(record) for record in found if uses[record["id"]] == 1]
    return {"annotations": notes, "unsupported": len(records) - len(notes), "editable": True}


def _numeric_id(record) -> int:
    """The number any record, ours or not, already answers to; 0 when none."""
    value = record.get("id") if isinstance(record, dict) else None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 10:
        value = int(value)
    return value if type(value) is int and 0 < value <= MAX_ID else 0


def _refuse(path: str, message: str, status: int = 422, reason: str = "invalid_edit") -> EditError:
    return EditError(status, reason, f"{path}: {message}", path=path)


def _find(records: list, note_id: int, path: str) -> int:
    matches = [
        index for index, record in enumerate(records) if _is_note(record) and record["id"] == note_id
    ]
    if len(matches) != 1:
        raise _refuse(
            path, f"the lab has no note {note_id}" if not matches else f"note id {note_id} is not unique in this lab",
        )
    return matches[0]


def edit_annotations(changes: EditAnnotations, candidate: dict) -> dict:
    """Apply ``changes`` to ``candidate`` (removals, updates, then additions) and report them."""
    diff = {"added": [], "updated": [], "removed": []}
    if not changes.count():
        return diff
    stored = candidate.get("textobjects")
    if stored is not None and not isinstance(stored, list):
        raise EditError(
            409, "annotations_unsupported",
            "This lab keeps its text objects in a format that cannot be edited. Nothing was changed.",
        )
    records = list(stored or [])
    # Ids are retired for good: one freed here, or used by a record this module
    # does not manage, is never handed to a new note.
    highest = max(_high_water_mark(candidate, HIGH_WATER_FIELD), max(map(_numeric_id, records), default=0))

    seen: set[int] = set()
    for index, spec in enumerate(changes.remove):
        path = f"annotations.remove[{index}]"
        if spec.id in seen:
            raise _refuse(path, f"note {spec.id} is removed twice")
        seen.add(spec.id)
        position = _find(records, spec.id, path)
        if records[position]["text"] != spec.text:
            raise _refuse(
                path, f"note {spec.id} no longer has that text; reload the lab and review it again.",
                409, "identity_mismatch",
            )
        diff["removed"].append(_view(records.pop(position)))

    updated: set[int] = set()
    for index, spec in enumerate(changes.update):
        path = f"annotations.update[{index}]"
        if spec.id in updated:
            raise _refuse(path, f"note {spec.id} is updated twice")
        updated.add(spec.id)
        position = _find(records, spec.id, path)
        before = records[position]
        after = {**before, **spec.model_dump(exclude_unset=True, exclude={"id"})}
        if after != before:
            records[position] = after
            diff["updated"].append({
                "id": spec.id,
                "from": {field: before[field] for field in ("text", "left", "top")},
                "to": {field: after[field] for field in ("text", "left", "top")},
            })

    refs: set[str] = set()
    notes = sum(map(_is_note, records))
    for index, spec in enumerate(changes.add):
        path = f"annotations.add[{index}]"
        if spec.ref in refs:
            raise _refuse(path, f"reference {spec.ref!r} is used twice")
        refs.add(spec.ref)
        if notes >= MAX_ANNOTATIONS:
            raise _refuse(path, f"a lab holds at most {MAX_ANNOTATIONS} notes")
        if highest >= MAX_ID:
            raise _refuse(path, "the lab has no note id left", 409, "ids_exhausted")
        highest += 1
        notes += 1
        record = {"id": highest, "type": ANNOTATION_TYPE, "text": spec.text, "left": spec.left, "top": spec.top}
        records.append(record)
        diff["added"].append({"ref": spec.ref, **_view(record)})

    candidate["textobjects"] = records
    if highest > _high_water_mark(candidate, HIGH_WATER_FIELD):
        _set_high_water(candidate, HIGH_WATER_FIELD, highest)
    return diff
