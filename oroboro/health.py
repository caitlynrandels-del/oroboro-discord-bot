"""Tiny keep-alive HTTP endpoint (only started when the host provides PORT, e.g. a Render web service).

It returns a fixed body and never reveals anything about the system.
"""
from __future__ import annotations

from aiohttp import web


async def start_health_server(port: int) -> web.AppRunner:
    async def ok(_request):
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/", ok)
    app.router.add_get("/health", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner
