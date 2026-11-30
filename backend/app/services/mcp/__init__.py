# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Protocol layers of the MCP endpoint (#438).

Small modules, each with one job:

* :mod:`.jsonrpc` — what a client may send and how answers are encoded.
* :mod:`.negotiation` — which protocol revision a request speaks.
* :mod:`.server` — the method registry, parameter validation and dispatch.
* :mod:`.subscriptions` — the request-scoped event stream of
  ``subscriptions/listen``.

HTTP itself (bearer credentials, ``Origin``, limits) lives in
``app.routers.mcp_endpoint``.
"""
