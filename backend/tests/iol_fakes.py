"""Stand-ins for the processes an IOL launch spawns."""

import json
import os
from typing import Any, BinaryIO


def console_reports(*reports: dict[str, Any]) -> BinaryIO:
    """A pipe holding what a console process prints while it launches."""
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"".join(json.dumps(report).encode() + b"\n" for report in reports))
    os.close(write_fd)
    return os.fdopen(read_fd, "rb", buffering=0)


def image_command(console_command: list[str]) -> list[str]:
    """The IOL command line a console process was asked to run."""
    return console_command[console_command.index("--") + 1:]
