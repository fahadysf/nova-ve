# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Icon library service (#422).

Shared PNG/SVG icons that templates reference by file name. Assets live next
to the user templates under ``USER_TEMPLATES_DIR/icons`` — the directory the
canvas already loads icons from — so the reference stored in a template is
the same stable string every lab member resolves through ``/api/list/icons``.

* Publishing is atomic and never overwrites: the validated bytes go to a
  temporary file in the icon directory, which is then hard-linked to its
  final name (``EEXIST`` on a collision). A crashed upload leaves nothing a
  template can reference.
* Nothing but icons is written there: no manifest, because the template
  walker reads every ``*.json``/``*.yml`` under the directory.
* An upload or a template edit invalidates the template cache so the node
  catalog (``icon_assets``) and template defaults pick the change up.
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from threading import Lock
from typing import Any

from app.config import get_settings
from app.services.icon_assets import (
    ICON_MEDIA_TYPES,
    ICON_TYPE_TO_FILENAME,
    MAX_ICON_BYTES,
    MAX_ICON_DIMENSION,
    UPLOADABLE_ICON_SUFFIXES,
    IconFile,
    IconNameConflict,
    validate_icon,
)
from app.services.template_service import TemplateService, invalidate_template_cache

_icon_publish_lock = Lock()


class IconLibraryError(Exception):
    pass


class IconUnavailable(IconLibraryError):
    """The icon directory is not configured or cannot be trusted."""


def is_registered_icon(filename: Any) -> bool:
    """Whether ``filename`` names an icon the server will serve."""
    return isinstance(filename, str) and TemplateService().icon_asset(filename) is not None


def icon_limits() -> dict[str, Any]:
    return {
        "max_bytes": MAX_ICON_BYTES,
        "max_dimension": MAX_ICON_DIMENSION,
        "formats": [ICON_MEDIA_TYPES[suffix] for suffix in UPLOADABLE_ICON_SUFFIXES],
    }


class IconLibraryService:
    def __init__(self) -> None:
        self.settings = get_settings()

    # ------------------------------------------------------------------
    # Listing
    # ------------------------------------------------------------------
    def list_icons(self) -> dict[str, Any]:
        """The whole library.

        Blocking file work (one bounded read and one validation per icon):
        callers run it off the event loop. Icons stream through one at a
        time, so one icon's bytes are held at most, and each entry's metadata
        comes from its own read — a file removed meanwhile is not looked up.
        """
        service = TemplateService()
        templates = service._load_templates()
        return {
            "icons": [self._describe(icon, templates) for icon in service.iter_icon_files()],
            "categories": [
                {"icon_type": icon_type, "filename": filename}
                for icon_type, filename in ICON_TYPE_TO_FILENAME.items()
            ],
            "limits": icon_limits(),
        }

    @staticmethod
    def _describe(icon: IconFile, templates) -> dict[str, Any]:
        """Metadata of a registered icon, taken from the read that validated it."""
        width, height = icon.dimensions or (None, None)
        return {
            "filename": icon.path.name,
            "media_type": icon.media_type,
            "size": icon.size,
            "width": width,
            "height": height,
            "mtime_iso": time.strftime("%Y-%m-%d %H:%M", time.localtime(icon.modified)),
            "used_by": [
                {"type": template.type, "key": template.key, "name": template.name}
                for template in templates
                if template.custom_icon == icon.path.name
            ],
        }

    # ------------------------------------------------------------------
    # Upload
    # ------------------------------------------------------------------
    def upload(self, filename: str, data: bytes) -> dict[str, Any]:
        """Validate and publish one icon; return its metadata.

        Blocking work (decoding the image, fsync): callers run it off the
        event loop. Raises the ``IconInvalid`` family for rejected content or
        names and ``IconLibraryError`` when the icon directory cannot be used.
        """
        asset = validate_icon(filename, data)
        service = TemplateService()
        directory = service.icon_directory()
        if directory is None:
            raise IconUnavailable(
                "The icon directory is not configured or is a symbolic link, so icons cannot be uploaded."
            )
        with _icon_publish_lock:
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise IconLibraryError("Failed to create the icon directory.") from exc
            # Re-checked after mkdir: exist_ok tolerates a symlink to a directory.
            if (
                directory.is_symlink()
                or not directory.resolve().is_relative_to(service.user_templates_dir.resolve())
            ):
                raise IconUnavailable(
                    "The icon directory is a symbolic link or outside the user templates directory, "
                    "so icons cannot be uploaded."
                )
            target = directory / asset.filename
            message = f"An icon named {asset.filename} already exists. Rename the file and upload it again."
            if _name_taken(directory, asset.filename):
                raise IconNameConflict(message)
            temporary: Path | None = None
            try:
                descriptor, temporary_name = tempfile.mkstemp(dir=directory, prefix=".icon-", suffix=".tmp")
                temporary = Path(temporary_name)
                with os.fdopen(descriptor, "wb") as stream:
                    # The validated content: a PNG as rebuilt without its
                    # metadata, an SVG exactly as uploaded.
                    stream.write(asset.content)
                    stream.flush()
                    os.fsync(stream.fileno())
                temporary.chmod(0o644)
                os.link(temporary, target)
            except FileExistsError as exc:
                raise IconNameConflict(message) from exc
            except OSError as exc:
                raise IconLibraryError("Failed to store the icon.") from exc
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
                invalidate_template_cache()
        # Read back once: the response describes the file as registered, not
        # as it was handed in.
        published = service.read_icon(asset.filename)
        if published is None:  # pragma: no cover — just written from validated bytes
            raise IconLibraryError("The icon could not be read back after publishing.")
        return self._describe(published, service._load_templates())


def _name_taken(directory: Path, filename: str) -> bool:
    """Exact and case-insensitive matches, including dangling symlinks."""
    folded = filename.casefold()
    try:
        return any(entry.name.casefold() == folded for entry in directory.iterdir())
    except OSError:
        return True
