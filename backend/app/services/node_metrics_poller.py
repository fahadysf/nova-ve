# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Background per-node usage sampling (#468, #477).

The Running Nodes view used to sample ``psutil`` per request, which always
reported 0% CPU — a fresh ``Process.cpu_percent(interval=0.0)`` has no
baseline to diff against — and put /proc reads on the API hot path. One
asyncio task instead samples every live runtime record on a fixed cadence
inside ``asyncio.to_thread`` (the event loop never blocks on psutil) and
the runtime service serves the last-polled sample from its module cache.
Disk totals (#477: work dir + recordings + snippet runs, in bytes) ride a
slower rescan cadence inside the same worker thread.
"""

import asyncio
import logging

from app.config import Settings
from app.services.node_runtime_service import NodeRuntimeService

_logger = logging.getLogger(__name__)


async def run_node_metrics_polling(settings: Settings) -> None:
    """Sample every live node every ``NODE_METRICS_POLL_SECONDS`` (#468).

    cpu/rss ride the fast cadence; a node's disk total is rewalked only
    once it is older than ``NODE_DISK_SCAN_SECONDS`` (#477).
    """
    _logger.info(
        "Node metrics poller starting (%ss cadence, %ss disk rescans)",
        settings.NODE_METRICS_POLL_SECONDS,
        settings.NODE_DISK_SCAN_SECONDS,
    )
    while True:
        try:
            disk_max_age_s = settings.NODE_DISK_SCAN_SECONDS
            sampled = await asyncio.to_thread(
                lambda: NodeRuntimeService().poll_node_metrics_once(disk_max_age_s=disk_max_age_s)
            )
            if sampled:
                _logger.debug("Sampled usage for %d running node(s)", sampled)
        except Exception:
            _logger.exception("Node metrics poll cycle failed")
        await asyncio.sleep(settings.NODE_METRICS_POLL_SECONDS)
