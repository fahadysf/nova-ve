"""What nova-ve accepts as an interface MAC address."""

import re

_MAC_ADDRESS = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}")


def is_unicast_mac(mac: str) -> bool:
    """True for a nonzero unicast address in six lower-case, colon-separated pairs."""
    return (
        _MAC_ADDRESS.fullmatch(mac) is not None
        and not int(mac[:2], 16) & 1
        and mac != "00:00:00:00:00:00"
    )
