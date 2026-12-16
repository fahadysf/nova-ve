# SPDX-License-Identifier: Apache-2.0

"""#701 Lane 2: request bodies of the mutating node-disk operations."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.schemas.node import DISK_ID_RE, MAX_DISK_SLOT

DiskBus = Literal["virtio", "sata", "hd", "scsi", "lsi", "megasas", "virtide"]
_DiskId = Field(pattern=DISK_ID_RE.pattern)
_Slot = Field(ge=0, le=MAX_DISK_SLOT)
_SizeGiB = Field(ge=1, le=4096, description="Absolute disk size in GiB.")


class DisksOpBody(BaseModel):
    """The body every mutating disk route takes; ``force`` crosses the pinned
    single/multi presentation boundary (guest PCI addresses change with it)."""

    force: bool = Field(default=False, description="Allow switching the single/multi layout.")


class MigrateDisksBody(DisksOpBody):
    pass


class MoveDiskBody(DisksOpBody):
    disk_id: str = _DiskId
    bus: DiskBus
    slot: int = _Slot
    boot: Optional[bool] = Field(
        default=None,
        description="Make this disk the boot disk (true), explicitly not (false), or leave the role as it is.",
    )


class SwapDisksBody(DisksOpBody):
    disk_id_a: str = _DiskId
    disk_id_b: str = _DiskId


class AttachDiskBody(DisksOpBody):
    disk_id: str = _DiskId
    bus: DiskBus
    slot: int = _Slot
    boot: Optional[bool] = None


class AddDiskBody(DisksOpBody):
    bus: DiskBus
    slot: int = _Slot
    size_gib: Optional[int] = Field(default=None, ge=1, le=4096, description="Absolute disk size in GiB.")
    boot: Optional[bool] = None


class GrowDiskBody(DisksOpBody):
    size_gib: int = _SizeGiB
