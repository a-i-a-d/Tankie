"""FastAPI app for the Pi UI (issue #197).

Routes:
    GET  /                 the single page (Control / Config tabs)
    GET  /static/...       CSS and JS (no build step, no CDN)
    GET  /api/state        the serial bridge state (``{"cmd":"state","src":"ui"}``)
    WS   /ws/ping          auth check only; replies ``pong``
    WS   /ws/control       the control tab (issue #198): JSON messages in,
                           state pushes out; see ``control.py``

Every route is behind :class:`~ui.auth.BasicAuthMiddleware`. API errors use
``{"ok": false, "error": "<message>"}``, the same failure shape as the bridge.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .auth import BasicAuthMiddleware
from .bridge_client import BridgeUnavailable, send_command
from .config import UIConfig, load_config
from .control import Client, ControlHub, ControlTiming

__all__ = ["create_app"]

log = logging.getLogger("ui.app")

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    config: "UIConfig | None" = None,
    *,
    control_timing: Optional[ControlTiming] = None,
) -> FastAPI:
    """Build the app. ``config=None`` loads the config file (see ``config.py``).

    ``control_timing`` overrides the control-tab intervals (tests only).
    """
    cfg = config if config is not None else load_config()
    timing = control_timing or ControlTiming()

    app = FastAPI(
        title="Tankie UI",
        docs_url=None,  # no Swagger page on the robot
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BasicAuthMiddleware, config=cfg)

    async def bridge_send(cmd):
        return await send_command(cfg.bridge_socket, cmd, timeout_s=cfg.bridge_timeout_s)

    hub = ControlHub(
        send=bridge_send,
        task_file=cfg.task_file,
        on_driver_disconnect=cfg.on_driver_disconnect,
        timing=timing,
    )
    app.state.control = hub

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/api/state")
    async def get_state():
        try:
            state = await send_command(
                cfg.bridge_socket,
                {"cmd": "state", "src": "ui"},
                timeout_s=cfg.bridge_timeout_s,
            )
        except BridgeUnavailable as exc:
            log.warning("bridge state unavailable: %s", exc)
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)
        return state

    @app.websocket("/ws/ping")
    async def ws_ping(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("pong")
        await websocket.close()

    @app.websocket("/ws/control")
    async def ws_control(websocket: WebSocket) -> None:
        # Basic auth already ran (middleware). The Origin check stops a page on
        # another site from driving the tank with the browser's cached login
        # (cross-site WebSocket hijacking). Non-browser clients send no Origin.
        if not _same_origin(websocket):
            log.warning("control websocket refused: cross-origin %r", websocket.headers.get("origin"))
            await websocket.close(code=1008)
            return
        await websocket.accept()
        client = hub.connect()
        send_lock = asyncio.Lock()

        async def push(payload) -> None:
            async with send_lock:
                await websocket.send_json(payload)

        pusher = asyncio.create_task(_pusher(hub, client, push, timing))
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                text = message.get("text")
                if text is None:
                    await push({"type": "error", "code": "bad_request",
                                "error": "text frames only (JSON)"})
                    continue
                for out in await hub.handle(client, text):
                    await push(out)
        except WebSocketDisconnect:
            pass
        except Exception as exc:  # noqa: BLE001 - log the type only, never payloads
            log.warning("control websocket ended with %s", type(exc).__name__)
        finally:
            pusher.cancel()
            await hub.disconnect(client)

    return app


def _same_origin(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    if origin is None:
        return True
    host = (websocket.headers.get("host") or "").lower()
    parts = urlsplit(origin)
    return parts.scheme in ("http", "https") and parts.netloc.lower() == host


async def _pusher(hub: ControlHub, client: Client, push, timing: ControlTiming) -> None:
    """Per connection: run the liveness tick and push the state periodically."""
    last_push = -1e9
    try:
        while True:
            await asyncio.sleep(timing.tick_s)
            await hub.tick()
            now = time.monotonic()
            if now - last_push >= timing.state_poll_s:
                last_push = now
                await push(await hub.snapshot(client))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the socket is gone or closing
        log.debug("control push stopped: %s", type(exc).__name__)
