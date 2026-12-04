"""FastAPI app for the Pi UI (issue #197).

Routes:
    GET  /                 the single page (Control / Config tabs)
    GET  /static/...       CSS and JS (no build step, no CDN)
    GET  /api/state        the serial bridge state (``{"cmd":"state","src":"ui"}``)
    WS   /ws/ping          auth check only; replies ``pong``

Every route is behind :class:`~ui.auth.BasicAuthMiddleware`. API errors use
``{"ok": false, "error": "<message>"}``, the same failure shape as the bridge.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .auth import BasicAuthMiddleware
from .bridge_client import BridgeUnavailable, send_command
from .config import UIConfig, load_config

__all__ = ["create_app"]

log = logging.getLogger("ui.app")

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(config: "UIConfig | None" = None) -> FastAPI:
    """Build the app. ``config=None`` loads the config file (see ``config.py``)."""
    cfg = config if config is not None else load_config()

    app = FastAPI(
        title="Tankie UI",
        docs_url=None,  # no Swagger page on the robot
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BasicAuthMiddleware, config=cfg)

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

    return app
