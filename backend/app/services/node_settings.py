"""The one definition of which node settings may change, and what a change must satisfy.

``PUT /nodes/{id}`` and the ``settings`` section of a lab edit batch both call
:func:`check_node_settings`, so the canvas and an authored edit cannot drift:
the same fields, the same running-node rule, the same console and image checks,
the same refusal text. The interface checks the edit batch shares with
``PATCH .../interfaces/{index}`` live here too.
"""

from collections.abc import Iterable

from app.schemas.node import validate_console_mode_for_type, validate_second_console_mode_for_type
from app.services.icon_assets import ICON_TYPE_TO_FILENAME
from app.services.template_service import TemplateError, TemplateService

NODE_FIELDS_EDITABLE_WHILE_RUNNING = {"name", "icon", "left", "top", "interface_naming_scheme"}
NODE_FIELDS_EDITABLE_WHILE_STOPPED = {"image", "cpu", "ram", "ethernet", "console", "second_console", "delay", "extras", "placement_host_id"}
NODE_FIELDS_MUTABLE = NODE_FIELDS_EDITABLE_WHILE_RUNNING | NODE_FIELDS_EDITABLE_WHILE_STOPPED | {"config"}


class NodeSettingsRefusal(ValueError):
    """Why a node change is refused.

    ``str()`` is the message the node route returns. ``reason`` is
    ``node_running`` when the node must be stopped first, with the blocking
    ``fields``; every other refusal is ``invalid``.
    """

    def __init__(self, message: str, *, reason: str = "invalid", fields: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.reason = reason
        self.fields = fields


def check_node_settings(
    node: dict, payload: dict, *, node_running: bool, restart_fields: Iterable[str] = (),
) -> None:
    """Refuse a change of ``node`` that ``payload`` (only the fields given) may not make.

    ``restart_fields`` are stopped-only fields that a running node may still
    be given, taking effect on its next start. The node route passes none.
    """
    requested_fields = set(payload.keys())
    invalid_fields = requested_fields - NODE_FIELDS_MUTABLE
    if invalid_fields:
        invalid_list = ", ".join(sorted(invalid_fields))
        raise NodeSettingsRefusal(f"Unsupported node field update: {invalid_list}.")

    # Treat a field as actually being changed only when the incoming value
    # differs from the stored value. The edit modal always re-submits the full
    # field set (so unchanged fields ride along on every save), and we must
    # not refuse a rename of a running node just because the payload echoes
    # back the same cpu/ram/ethernet/image/...
    def _changed(field: str) -> bool:
        return payload.get(field) != node.get(field)

    if node_running:
        deferred = set(restart_fields)
        blocked_fields = sorted(
            field
            for field in requested_fields
            if field in NODE_FIELDS_EDITABLE_WHILE_STOPPED and field not in deferred and _changed(field)
        )
        if blocked_fields:
            blocked_list = ", ".join(blocked_fields)
            raise NodeSettingsRefusal(
                f"Stop the node before changing: {blocked_list}.",
                reason="node_running", fields=tuple(blocked_fields),
            )

    if "console" in requested_fields and _changed("console"):
        try:
            validate_console_mode_for_type(
                str(node.get("type", "qemu")),
                str(payload.get("console", "")),
            )
        except ValueError as exc:
            raise NodeSettingsRefusal(str(exc)) from exc

    # The secondary must stay valid against the primary the node will end up
    # with: the incoming value when both change together, the stored one when
    # only the secondary changes.
    if "second_console" in requested_fields and _changed("second_console"):
        effective_primary = str(
            payload.get("console") if "console" in requested_fields else node.get("console", "telnet")
        )
        try:
            validate_second_console_mode_for_type(
                str(node.get("type", "qemu")),
                effective_primary,
                payload.get("second_console"),
            )
        except ValueError as exc:
            raise NodeSettingsRefusal(str(exc)) from exc

    if "image" in requested_fields and _changed("image"):
        try:
            TemplateService().validate_node_request(
                str(node.get("type", "qemu")),
                str(node.get("template", "")),
                str(payload.get("image") or ""),
            )
        except TemplateError as exc:
            raise NodeSettingsRefusal(str(exc)) from exc


def check_node_icon(icon: str) -> None:
    """Refuse an icon the catalog does not offer. ``""`` follows the template's own artwork."""
    if icon == "":
        return
    service = TemplateService()
    known = {*service.list_icon_options(), *service.list_icon_assets(), *ICON_TYPE_TO_FILENAME.values()}
    if icon not in known:
        # A few names the catalog does offer, so a caller (or the assistant) can pick one.
        common = [name for name in ICON_TYPE_TO_FILENAME.values() if name in known]
        examples = list(dict.fromkeys([*common, *sorted(known)]))[:8]
        raise NodeSettingsRefusal(
            f"Icon {icon!r} is not in the icon catalog. Valid icons include: {', '.join(examples)}."
        )


def planned_mac_collision(
    filename: str, node_id: int, interface_index: int, network_id: int, mac: str,
) -> str | None:
    """A free address to suggest when ``mac`` is already planned on the network, else ``None``."""
    from app.services.mac_registry import mac_registry

    if not network_id:
        return None
    conflict = mac_registry.check_collision(
        network_id, mac, owner_key=(filename, int(node_id), int(interface_index)),
    )
    if conflict is None:
        return None
    return mac_registry.suggest_mac(network_id, base_mac=mac)
