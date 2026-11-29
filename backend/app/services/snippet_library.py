# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Console snippet definition library (#429).

Storage for the definitions :mod:`app.services.snippet_definitions` knows how
to parse and :mod:`app.services.console_snippets` knows how to run.

* Shipped definitions are read-only ``<id>.yml`` files in ``backend/snippets``.
* Custom definitions are one ``<id>.yml`` each in ``USER_SNIPPETS_DIR``,
  replaced atomically (temporary file, fsync, ``os.replace``) and written
  owner-only; the directory is created 0700. A custom file never replaces a
  built-in.
* A file that fails validation stays unavailable but is reported by name with
  the reason, so one broken definition never hides the others.
* Imports are all-or-nothing: every document must validate and the library
  must have room before the first file is staged.

:func:`load` resolves ids at run time. It is cached by file identity (path,
inode, size, timestamps) so an eligibility check does not re-parse the
library. It does blocking I/O: call it off the event loop.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from app.config import get_settings
from app.services.snippet_definitions import (
    MAX_DOCUMENTS,
    MAX_SNIPPET_BYTES,
    SCHEMA_VERSION,
    SnippetDefinition,
    parse_snippet_definition,
    parse_snippet_stream,
    snippet_id_problem,
)

_logger = logging.getLogger("nova-ve.snippet_library")

BUILTIN_SNIPPETS_DIR = Path(__file__).resolve().parents[2] / "snippets"
BUILTIN = "builtin"
CUSTOM = "custom"
MAX_CUSTOM_SNIPPETS = 256
EXPORT_FILENAME = "nova-ve-snippets.yml"
# A file name that can be put in a response header unchanged.
_HEADER_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.yml$")
_PARSE_FAILURES = (ValueError, yaml.YAMLError, RecursionError, TypeError)


# ---------------------------------------------------------------------------
# Errors: ``status`` is the envelope code and ``data`` the failure payload.
# ---------------------------------------------------------------------------


class SnippetLibraryError(Exception):
    """A refused or failed library request; ``status`` is the envelope code
    and ``data`` (or ``None``) the failure payload."""

    status = 400

    def __init__(self, message: str, **data: Any) -> None:
        super().__init__(message)
        self.data = data or None


class SnippetInvalid(SnippetLibraryError):
    """The YAML was rejected; ``str()`` says where and why."""

    status = 422


class SnippetNotFound(SnippetLibraryError):
    status = 404


class SnippetConflict(SnippetLibraryError):
    """Refused by the library's current state; ``data.reason`` says how."""

    status = 409

    def __init__(self, message: str, reason: str = "conflict", **data: Any) -> None:
        super().__init__(message, reason=reason, **data)


class SnippetReadOnly(SnippetConflict):
    def __init__(self, message: str) -> None:
        super().__init__(message, reason="read_only")


class SnippetLimitReached(SnippetConflict):
    def __init__(self, message: str) -> None:
        super().__init__(message, reason="limit_reached")


class SnippetImportTooLarge(SnippetLibraryError):
    status = 413


class SnippetStoreUnavailable(SnippetLibraryError):
    """Custom definitions cannot be stored: the directory is unusable."""

    status = 400


class SnippetStoreFailed(SnippetLibraryError):
    """A validated change could not be written."""

    status = 500


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DefinitionRecord:
    definition: SnippetDefinition
    source: str
    path: Path
    modified: float | None

    @property
    def filename(self) -> str:
        return self.path.name


@dataclass(frozen=True)
class InvalidRecord:
    filename: str
    source: str
    path: Path
    reason: str


@dataclass(frozen=True)
class LibraryState:
    """Every valid definition (built-in first, then custom) and every
    ``*.yml`` file that failed validation. Immutable and shared."""

    definitions: tuple[DefinitionRecord, ...]
    invalid: tuple[InvalidRecord, ...]

    def find(self, snippet_id: str) -> DefinitionRecord | None:
        for record in self.definitions:
            if record.definition.id == snippet_id:
                return record
        return None

    def custom(self) -> list[DefinitionRecord]:
        return [record for record in self.definitions if record.source == CUSTOM]

    def invalid_named(self, filename: str, source: str | None = None) -> InvalidRecord | None:
        for record in self.invalid:
            if record.filename == filename and (source is None or record.source == source):
                return record
        return None


# ---------------------------------------------------------------------------
# Reading files and directories
# ---------------------------------------------------------------------------


def _read_regular(path: Path) -> tuple[bytes, os.stat_result] | None:
    """A bounded read of the regular file at ``path``, with the stat of the
    descriptor that was read, or ``None`` for anything else: a symlink, a
    directory, an unreadable or vanished file."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        stream = os.fdopen(descriptor, "rb")
    except OSError:  # pragma: no cover — a descriptor that just opened closes cleanly
        os.close(descriptor)
        return None
    with stream:
        try:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            return stream.read(MAX_SNIPPET_BYTES + 1), info
        except OSError:
            return None


def _directory_entries(directory: Path | None) -> list[tuple[Path, os.stat_result]]:
    """Every ``*.yml`` regular file directly inside ``directory``, by name.

    Not recursive and never through a symlink. Names that are not valid
    UTF-8 are skipped: they could not be reported in a JSON response.
    """
    if directory is None:
        return []
    try:
        if not directory.is_dir():
            return []
        entries: list[tuple[str, os.stat_result]] = []
        with os.scandir(directory) as children:
            for child in children:
                if not child.name.endswith(".yml") or child.name.startswith("."):
                    continue
                try:
                    child.name.encode("utf-8")
                    if not child.is_file(follow_symlinks=False):
                        continue
                    entries.append((child.name, child.stat(follow_symlinks=False)))
                except (OSError, UnicodeError):
                    continue
        return [(directory / name, info) for name, info in sorted(entries)]
    except OSError:
        return []


def _read_definition(path: Path, source: str, taken: frozenset[str]) -> tuple[DefinitionRecord | None, str | None]:
    """Parse one definition file: ``(record, None)`` or ``(None, reason)``."""
    read = _read_regular(path)
    if read is None:
        return None, "The file is not a regular file or could not be read."
    data, info = read
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "The file is not UTF-8 text."
    try:
        definition = parse_snippet_definition(text, source=path.name)
    except _PARSE_FAILURES as exc:
        return None, str(exc) or "The file could not be parsed."
    if path.stem != definition.id:
        return None, f"The file is named {path.name} but declares id {definition.id!r}."
    if definition.id in taken:
        return None, f"{definition.id!r} is a built-in definition; a custom file cannot use its id."
    return DefinitionRecord(definition, source, path, info.st_mtime), None


def _scan(builtin_dir: Path, user_dir: Path | None) -> LibraryState:
    definitions: list[DefinitionRecord] = []
    invalid: list[InvalidRecord] = []
    for directory, source in ((builtin_dir, BUILTIN), (user_dir, CUSTOM)):
        taken = frozenset(record.definition.id for record in definitions if record.source == BUILTIN)
        for path, _info in _directory_entries(directory):
            record, reason = _read_definition(path, source, taken)
            if record is None:
                invalid.append(InvalidRecord(path.name, source, path, reason or "The file is invalid."))
            else:
                definitions.append(record)
    return LibraryState(tuple(definitions), tuple(invalid))


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

_cache_lock = threading.Lock()
_edit_lock = threading.Lock()
_cache: tuple[tuple, LibraryState] | None = None


def invalidate_snippet_cache() -> None:
    """Drop the cached library; call after changing definition files."""
    global _cache
    with _cache_lock:
        _cache = None


def _fingerprint(builtin_dir: Path, user_dir: Path | None) -> tuple:
    """Identity of every file the scan reads; any write, replace or delete
    changes it."""
    entries = [
        (str(path), info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
        for directory in (builtin_dir, user_dir)
        for path, info in _directory_entries(directory)
    ]
    return (str(builtin_dir), str(user_dir), tuple(entries))


# ---------------------------------------------------------------------------
# Parsing, decoding and serializing definitions
# ---------------------------------------------------------------------------


def _parse_one(text: str, source: str) -> SnippetDefinition:
    try:
        return parse_snippet_definition(text, source=source)
    except _PARSE_FAILURES as exc:
        # SnippetDefinitionError is a ValueError: the parser's own message
        # already names the field and the rule.
        raise SnippetInvalid(str(exc) or f"{source} is not a valid definition.") from exc


def _parse_many(text: str, source: str) -> list[SnippetDefinition]:
    try:
        return parse_snippet_stream(text, source=source)
    except _PARSE_FAILURES as exc:
        raise SnippetInvalid(str(exc) or f"{source} is not a valid definition.") from exc


def _decode(data: bytes, source: str) -> str:
    if len(data) > MAX_SNIPPET_BYTES:
        raise SnippetImportTooLarge(f"{source} must be {MAX_SNIPPET_BYTES // 1024} KiB or smaller.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SnippetInvalid(f"{source} is not UTF-8 text.") from exc


def _definition_document(definition: SnippetDefinition) -> dict[str, Any]:
    """The definition as the YAML document an import writes for it."""
    document: dict[str, Any] = {
        "version": definition.version,
        "id": definition.id,
        "name": definition.name,
        "console": definition.console,
    }
    if definition.description is not None:
        document["description"] = definition.description
    if definition.images is not None:
        document["images"] = list(definition.images)
    if definition.variables:
        document["variables"] = {
            variable.name: {
                key: value
                for key, value in (
                    ("type", variable.type),
                    ("description", variable.description),
                    ("default", variable.default),
                    ("min", variable.minimum),
                    ("max", variable.maximum),
                    ("min_length", variable.min_length),
                    ("max_length", variable.max_length),
                    ("pattern", variable.pattern_text),
                )
                if value is not None
            }
            for variable in definition.variables
        }
    document["prompt"] = definition.prompt
    if definition.modes:
        document["modes"] = dict(definition.modes)
    document["errors"] = list(definition.errors)
    if definition.pager is not None:
        document["pager"] = definition.pager
    document["limits"] = definition.limits.as_json()
    document["steps"] = [
        {
            **({"command": step.command} if step.kind == "command" else {"wait": step.seconds}),
            **({"capture": step.capture} if step.capture is not None else {}),
            **({"ends_with": step.ends_with} if step.ends_with is not None else {}),
            **({"when_mode": step.when_mode} if step.when_mode is not None else {}),
        }
        for step in definition.steps
    ]
    if definition.restore:
        document["restore"] = [
            {"command": step.command, **({"label": step.label} if step.label is not None else {})}
            for step in definition.restore
        ]
    return document


def _dump(definition: SnippetDefinition) -> bytes:
    """The YAML an import stores: the validated definition, emitted so that it
    parses back to the same revision (checked before anything is written)."""
    text = yaml.safe_dump(_definition_document(definition), sort_keys=False, allow_unicode=True, width=1024)
    stored = _parse_one(text, f"The imported definition {definition.id!r}")
    if stored.revision != definition.revision:
        raise SnippetLibraryError(f"The imported definition {definition.id!r} could not be stored unchanged.")
    return text.encode("utf-8")


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _fsync_directory(directory: Path) -> None:
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _stage(directory: Path, data: bytes) -> Path:
    """Write ``data`` to a private temporary file in ``directory``."""
    descriptor, name = tempfile.mkstemp(dir=directory, prefix=".snippet-", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return temporary


def _commit(staged: list[tuple[Path, Path]]) -> None:
    """Move every staged file onto its target; a staged file left behind is removed."""
    try:
        for temporary, target in staged:
            os.replace(temporary, target)
        if staged:
            _fsync_directory(staged[0][1].parent)
    finally:
        for temporary, _target in staged:
            temporary.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


def _iso(moment: float | None) -> str | None:
    return datetime.fromtimestamp(moment, UTC).isoformat() if moment is not None else None


def _quoted(ids: list[str]) -> str:
    return ", ".join(repr(snippet_id) for snippet_id in ids)


class SnippetLibraryService:
    def __init__(self) -> None:
        self.builtin_dir = BUILTIN_SNIPPETS_DIR
        # Older settings shapes (and test doubles) may not carry the directory.
        user_dir = getattr(get_settings(), "USER_SNIPPETS_DIR", None)
        self.user_dir = Path(user_dir) if user_dir else None

    # -- reading ---------------------------------------------------------
    def load(self) -> LibraryState:
        """Valid definitions and invalid files, cached by file identity."""
        global _cache
        fingerprint = _fingerprint(self.builtin_dir, self.user_dir)
        with _cache_lock:
            cached = _cache
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        state = _scan(self.builtin_dir, self.user_dir)
        with _cache_lock:
            _cache = (fingerprint, state)
        return state

    def library(self) -> dict[str, Any]:
        state = self.load()
        usage = self._usage()
        return {
            "snippets": [self._entry(record, usage) for record in state.definitions],
            "invalid": [
                {"filename": record.filename, "source": record.source, "reason": record.reason}
                for record in state.invalid
            ],
            "limits": {
                "max_file_bytes": MAX_SNIPPET_BYTES,
                "max_definitions": MAX_CUSTOM_SNIPPETS,
                "max_import_documents": MAX_DOCUMENTS,
            },
            "schema_version": SCHEMA_VERSION,
        }

    def detail(self, snippet_id: str) -> dict[str, Any]:
        record = self._record(snippet_id)
        return {**self._entry(record, self._usage()), "yaml": self._text(record)}

    def definition_text(self, snippet_id: str) -> bytes:
        return self._text(self._record(snippet_id)).encode("utf-8")

    def export_all(self) -> str:
        """Every definition as one multi-document YAML stream."""
        documents = []
        for record in self.load().definitions:
            try:
                text = self._text(record).rstrip("\n")
            except SnippetNotFound:
                continue  # removed since the scan; the next listing omits it
            documents.append(f"---\n{text}\n")
        return "".join(documents)

    def invalid_file(self, filename: str) -> tuple[str, bytes]:
        record = self.load().invalid_named(filename)
        if record is None or not _HEADER_SAFE_NAME.fullmatch(filename):
            raise SnippetNotFound("Definition file not found.")
        data = _read_regular(record.path)
        if data is None:
            raise SnippetNotFound("Definition file not found.")
        return record.filename, data[0][:MAX_SNIPPET_BYTES]

    # -- writing ---------------------------------------------------------
    def save(self, text: str) -> tuple[dict[str, Any], bool]:
        """Create or replace a custom definition from YAML ``text``.

        Returns its detail and whether the id was new. Raises
        :class:`SnippetInvalid` for text the schema rejects and
        :class:`SnippetReadOnly` when the id belongs to a built-in.
        """
        definition = _parse_one(text, "The definition")
        with _edit_lock:
            state = self.load()
            existing = state.find(definition.id)
            if existing is not None and existing.source == BUILTIN:
                raise SnippetReadOnly(f"{definition.id!r} is a built-in definition and cannot be replaced.")
            directory = self._prepare(state.custom(), [] if existing else [definition.id])
            self._store(directory, [(Path(f"{definition.id}.yml"), text.encode("utf-8"))])
            return self.detail(definition.id), existing is None

    def replace(self, snippet_id: str, text: str) -> dict[str, Any]:
        """Replace the custom definition ``snippet_id`` with YAML ``text``."""
        definition = _parse_one(text, "The definition")
        if definition.id != snippet_id:
            raise SnippetInvalid(
                f"The definition declares id {definition.id!r} but was saved as {snippet_id!r}."
            )
        with _edit_lock:
            state = self.load()
            existing = state.find(snippet_id)
            if existing is not None and existing.source == BUILTIN:
                raise SnippetReadOnly(f"{snippet_id!r} is a built-in definition and cannot be edited.")
            if existing is None:
                raise SnippetNotFound(f"Snippet {snippet_id!r} does not exist.")
            directory = self._prepare(state.custom(), [])
            self._store(directory, [(Path(f"{snippet_id}.yml"), text.encode("utf-8"))])
            return self.detail(snippet_id)

    def delete(self, snippet_id: str) -> dict[str, Any]:
        """Remove a custom definition; returns its entry as it was."""
        with _edit_lock:
            state = self.load()
            record = self._record(snippet_id, state)
            if record.source == BUILTIN:
                raise SnippetReadOnly(f"{snippet_id!r} is a built-in definition and cannot be deleted.")
            entry = self._entry(record, self._usage())
            self._unlink(record.path)
            return entry

    def delete_invalid(self, filename: str) -> InvalidRecord:
        """Remove a custom file that failed validation; returns its record."""
        with _edit_lock:
            state = self.load()
            record = state.invalid_named(filename, CUSTOM)
            if record is not None:
                self._unlink(record.path)
                return record
            if state.invalid_named(filename, BUILTIN) is not None:
                raise SnippetReadOnly(f"{filename} is a shipped definition file and cannot be deleted.")
            definition = state.find(Path(filename).stem)
            if definition is not None and definition.filename == filename:
                raise SnippetConflict(
                    f"{filename} holds the valid definition {definition.definition.id!r}; "
                    "delete it through its id instead.",
                    reason="valid",
                )
            raise SnippetNotFound("Definition file not found.")

    def import_stream(self, data: bytes, *, overwrite: bool) -> list[str]:
        """Import a multi-document YAML stream; all of it or none of it.

        Every document must validate first. A definition already present
        with the same revision is left alone, a shipped one included; a
        different built-in is refused; a different custom definition (or a
        broken file that occupies the name) needs ``overwrite``. Returns
        the ids written.
        """
        definitions = _parse_many(_decode(data, "The import"), "The import")
        with _edit_lock:
            state = self.load()
            builtin = [record for record in state.definitions if record.source == BUILTIN]
            changed = sorted(
                {definition.id for definition in definitions
                 if any(record.definition.id == definition.id and record.definition.revision != definition.revision
                        for record in builtin)}
            )
            if changed:
                raise SnippetReadOnly(f"Built-in definitions are read-only; the import changes {_quoted(changed)}.")
            custom = state.custom()
            broken = {record.filename for record in state.invalid if record.source == CUSTOM}
            shipped = {record.definition.id for record in builtin}
            writes: list[tuple[SnippetDefinition, bool]] = []
            for definition in definitions:
                if definition.id in shipped:
                    continue  # already present with the same content
                present = next((record for record in custom if record.definition.id == definition.id), None)
                if present is not None and present.definition.revision == definition.revision:
                    continue  # already stored, unchanged: overwrite consent is for changed content
                if not overwrite and (present is not None or f"{definition.id}.yml" in broken):
                    raise SnippetConflict(
                        f"Definition {definition.id!r} already exists; choose overwrite to replace it.",
                        reason="exists",
                        ids=[definition.id],
                    )
                writes.append((definition, present is None))
            directory = self._prepare(custom, [definition.id for definition, new in writes if new])
            self._store(directory, [(Path(f"{definition.id}.yml"), _dump(definition)) for definition, _ in writes])
            return [definition.id for definition, _ in writes]

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _usage() -> dict[str, list[dict[str, str]]]:
        """Templates whose ``console_snippets`` allowlist names each snippet."""
        # Imported here: template_service is the heavy module and must not
        # have to import this one.
        from app.services.template_service import TemplateService

        usage: dict[str, list[dict[str, str]]] = {}
        for template in TemplateService()._load_templates():
            for snippet_id in getattr(template, "console_snippets", None) or ():
                usage.setdefault(snippet_id, []).append(
                    {"type": template.type, "key": template.key, "name": template.name}
                )
        for references in usage.values():
            references.sort(key=lambda reference: (reference["type"], reference["key"]))
        return usage

    @staticmethod
    def _entry(record: DefinitionRecord, usage: dict[str, list[dict[str, str]]]) -> dict[str, Any]:
        definition = record.definition
        return {
            "id": definition.id,
            "name": definition.name,
            "description": definition.description,
            "console": definition.console,
            "images": list(definition.images) if definition.images is not None else None,
            "source": record.source,
            "revision": definition.revision,
            "variables": [variable.schema() for variable in definition.variables],
            "captures": list(definition.captures),
            "step_count": len(definition.steps),
            "read_only": record.source == BUILTIN,
            "updated_iso": _iso(record.modified),
            "used_by": usage.get(definition.id, []),
        }

    def _record(self, snippet_id: str, state: LibraryState | None = None) -> DefinitionRecord:
        if snippet_id_problem(snippet_id):
            raise SnippetNotFound(f"Snippet {snippet_id!r} does not exist.")
        record = (state or self.load()).find(snippet_id)
        if record is None:
            raise SnippetNotFound(f"Snippet {snippet_id!r} does not exist.")
        return record

    @staticmethod
    def _text(record: DefinitionRecord) -> str:
        read = _read_regular(record.path)
        if read is None:
            raise SnippetNotFound(f"Snippet {record.definition.id!r} is no longer available.")
        return read[0].decode("utf-8", errors="replace")

    def _prepare(self, custom: list[DefinitionRecord], new: list[str]) -> Path:
        """The custom directory, created owner-only when missing."""
        if self.user_dir is None:
            raise SnippetStoreUnavailable(
                "USER_SNIPPETS_DIR is not configured, so custom definitions cannot be stored."
            )
        if len(custom) + len(new) > MAX_CUSTOM_SNIPPETS:
            raise SnippetLimitReached(
                f"The library holds at most {MAX_CUSTOM_SNIPPETS} custom definitions; remove unused ones first."
            )
        try:
            self.user_dir.mkdir(mode=0o700, exist_ok=True)
            info = self.user_dir.stat()
            if not stat.S_ISDIR(info.st_mode) or os.access(self.user_dir, os.W_OK) is False:
                raise OSError("not a writable directory")
            if stat.S_IMODE(info.st_mode) & 0o077:
                self.user_dir.chmod(0o700)
        except OSError as exc:
            raise SnippetStoreUnavailable(
                f"The snippets directory {self.user_dir} cannot be used; custom definitions cannot be stored."
            ) from exc
        return self.user_dir

    def _store(self, directory: Path, files: list[tuple[Path, bytes]]) -> None:
        """Stage every file, then move them into place; nothing is left behind."""
        staged: list[tuple[Path, Path]] = []
        try:
            for name, data in files:
                staged.append((_stage(directory, data), directory / name))
            _commit(staged)
        except OSError:
            _logger.exception("Could not write snippet definitions to %s", directory)
            raise SnippetStoreFailed("The definition could not be saved.") from None
        finally:
            invalidate_snippet_cache()

    def _unlink(self, path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            _logger.exception("Could not remove the snippet definition file %s", path)
            raise SnippetStoreFailed("The definition could not be removed.") from None
        finally:
            invalidate_snippet_cache()


def load() -> LibraryState:
    """The current library state for the run engine (see the module docstring)."""
    return SnippetLibraryService().load()


def find_definition(snippet_id: str) -> DefinitionRecord | None:
    """The valid definition with ``snippet_id``, or ``None``."""
    if snippet_id_problem(snippet_id):
        return None
    return load().find(snippet_id)
