# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Background per-node usage sampling (#468).

The Running Nodes view used to sample ``psutil`` per request, which always
reported 0% CPU — a fresh ``Process.cpu_percent(interval=0.0)`` has no
baseline to diff against — and put /proc reads on the API hot path. One
asyncio task instead samples every live runtime record on a fixed cadence
inside ``asyncio.to_thread`` (the event loop never blocks on psutil) and
the runtime service serves the last-polled sample from its module cache.
"""

import asyncio
import logging

from app.config import Settings
from app.services.node_runtime_service import NodeRuntimeService

_logger = logging.getLogger(__name__)


def _poll_cycle() -> int:
    """One sampling pass; constructed and run wholly in a worker thread."""
    return NodeRuntimeService().poll_node_metrics_once()


async def run_node_metrics_polling(settings: Settings) -> None:
    """Sample every live node every ``NODE_METRICS_POLL_SECONDS`` (#468)."""
    _logger.info("Node metrics poller starting (%ss cadence)", settings.NODE_METRICS_POLL_SECONDS)
    while True:
        try:
            sampled = await asyncio.to_thread(_poll_cycle)
            if sampled:
                _logger.debug("Sampled usage for %d running node(s)", sampled)
        except Exception:
            _logger.exception("Node metrics poll cycle failed")
        await asyncio.sleep(settings.NODE_METRICS_POLL_SECONDS)
