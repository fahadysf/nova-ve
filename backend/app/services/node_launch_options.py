"""Structured QEMU launch settings that lab credentials may read and edit."""

import shlex
from collections.abc import Collection
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, TypeAdapter, ValidationError, model_validator


class QemuLaunchOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    architecture: Literal["x86_64", "aarch64", "i386"] | None = None
    qemu_nic: Literal["virtio-net-pci", "e1000", "e1000e", "rtl8139", "vmxnet3", "pcnet"] | None = None
    boot_order: Literal["", "cd", "dc"] | None = Field(
        default=None, description="Empty uses the QEMU default. cd is disk first, dc is CD-ROM first.",
    )
    nested_virt: StrictBool | None = None


class QemuLaunchChanges(QemuLaunchOptions):
    """Set only the options given. Null restores that option's template default."""

    @model_validator(mode="after")
    def given(self):
        if not self.model_fields_set:
            raise ValueError("give at least one launch option to change")
        return self


# The runtime's flag-level merge replaces the generated occurrences of these
# flags with any occurrences already stored in qemu_options.
_RAW_OPTION_FLAGS = {"boot_order": "-boot", "nested_virt": "-cpu", "qemu_nic": "-device"}


def check_qemu_launch_overrides(extras: dict, changed_keys: Collection[str]) -> None:
    """Refuse changes that existing raw QEMU arguments would make ineffective."""
    raw = str(extras.get("qemu_options") or "").strip()
    try:
        flags = {"-" + token.lstrip("-").split("=", 1)[0] for token in shlex.split(raw) if token.startswith("-")}
    except ValueError:
        raise ValueError("Fix the node's Extra QEMU args in a signed-in session before changing launch options.") from None
    conflicts = [f"{key} ({flag})" for key, flag in _RAW_OPTION_FLAGS.items() if key in changed_keys and flag in flags]
    if conflicts:
        raise ValueError(
            f"Extra QEMU args override {', '.join(conflicts)}. Edit those flags in a signed-in session first."
        )


_OPTION_TYPES = {name: TypeAdapter(field.annotation) for name, field in QemuLaunchOptions.model_fields.items()}


def visible_launch_options(node: dict) -> dict[str, str | bool] | None:
    """Project safe values only, including when an older lab has arbitrary extras."""
    if node.get("type") != "qemu":
        return None
    extras = node.get("extras")
    if not isinstance(extras, dict):
        return {}
    options = {}
    for name, adapter in _OPTION_TYPES.items():
        value = extras.get(name)
        if name == "nested_virt" and isinstance(value, str):
            # Existing templates and canvas edits store the switches as strings.
            value = value.strip().lower()
            if value in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
                value = value in {"1", "true", "yes", "on"}
        try:
            value = adapter.validate_python(value)
        except ValidationError:
            continue
        if value is not None:
            options[name] = value
    return options
