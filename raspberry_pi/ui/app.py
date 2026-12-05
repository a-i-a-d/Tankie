"""FastAPI app for the Pi UI (issues #197, #198, #199).

Routes:
    GET  /                 the single page (Control / Config tabs)
    GET  /static/...       CSS and JS (no build step, no CDN)
    GET  /api/state        the serial bridge state (``{"cmd":"state","src":"ui"}``)
    GET  /api/config       current values of the editable settings (no secrets)
    POST /api/config/{group}  validate and save one group: brain | bridge | ui
    GET  /api/esp/wifi     the ESP's Wi-Fi (ssid, mode, ip; no password)
    POST /api/esp/wifi     save a Wi-Fi config, or {"reset": true} (set_wifi, acked)
    POST /api/esp/ota-auth set the ESP's OTA login (set_ota_auth, acked)
    WS   /ws/ping          auth check only; replies ``pong``
    WS   /ws/control       the control tab (issue #198): JSON messages in,
                           state pushes out; see ``control.py``

Every route is behind :class:`~ui.auth.BasicAuthMiddleware`. API errors use
``{"ok": false, "error": "<message>"}``, the same failure shape as the bridge;
validation errors add ``"errors": {"<setting>": "<message>"}``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .auth import BasicAuthMiddleware, check_credentials, clear_auth_cache, validate_new_password
from .bridge_client import BridgeUnavailable, send_command
from .config import ConfigError, UIConfig, load_config, validate_username, write_auth
from .control import Client, ControlHub, ControlTiming
from .esp import EspInputError, validate_ota_auth, validate_wifi
from .settings import (
    GROUPS,
    SettingsError,
    SettingsPaths,
    read_group,
    restart_message,
    validate_values,
    write_group,
)

__all__ = ["create_app"]

log = logging.getLogger("ui.app")

STATIC_DIR = Path(__file__).resolve().parent / "static"
# A settings save is a few hundred bytes; anything bigger is not from this page.
_MAX_BODY_BYTES = 8192
_ACCOUNT_KEYS = ("username", "current_password", "new_password")


class _HTTPError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _error(status: int, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message, **extra}, status_code=status)


def create_app(
    config: "UIConfig | None" = None,
    *,
    control_timing: Optional[ControlTiming] = None,
    settings_paths: Optional[SettingsPaths] = None,
) -> FastAPI:
    """Build the app. ``config=None`` loads the config file (see ``config.py``).

    ``control_timing`` overrides the control-tab intervals (tests only).
    ``settings_paths`` gives the brain, bridge and UI files the config tab
    edits. The default is the system paths, so tests must pass temp paths.
    """
    cfg = config if config is not None else load_config()
    timing = control_timing or ControlTiming()
    paths = settings_paths or SettingsPaths()
    # The live config. The auth middleware and the UI group read it on every
    # request, so a saved password applies without a restart.
    current: Dict[str, UIConfig] = {"cfg": cfg}
    # Open /ws/control sockets. A login change closes them, so each one has to
    # log in again with the new credentials.
    control_sockets: set = set()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        await hub.shutdown()

    app = FastAPI(
        title="Tankie UI",
        docs_url=None,  # no Swagger page on the robot
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(BasicAuthMiddleware, config=lambda: current["cfg"])

    async def bridge_send(cmd):
        return await send_command(cfg.bridge_socket, cmd, timeout_s=cfg.bridge_timeout_s)

    hub = ControlHub(
        send=bridge_send,
        task_file=cfg.task_file,
        on_driver_disconnect=cfg.on_driver_disconnect,
        timing=timing,
        brain_state_file=cfg.brain_state_file,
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

    # -- config tab (issue #199) -------------------------------------------

    def group_path(group: str) -> Path:
        return Path(getattr(paths, group))

    @app.get("/api/config")
    async def get_config():
        out: Dict[str, Any] = {}
        for group in GROUPS:
            if group == "ui":
                live = current["cfg"]
                out["ui"] = {"values": {
                    "on_driver_disconnect": live.on_driver_disconnect,
                    "username": live.username,
                    "password_is_default": live.uses_default_password,
                }}
                continue
            try:
                out[group] = {"values": read_group(group_path(group), group)}
            except (ConfigError, OSError) as exc:
                log.warning("config %s unreadable: %s", group, exc)
                out[group] = {"values": None, "error": "file is unreadable or not valid YAML"}
        return {"ok": True, "groups": out}

    @app.post("/api/config/{group}")
    async def post_config(group: str, request: Request):
        if group not in GROUPS:
            return _error(404, "unknown config group")
        # A cross-site page cannot send JSON with the browser's cached login
        # (it would need a CORS preflight), and the Origin check refuses a
        # cross-origin form post that sneaks in another content type.
        if not _same_origin(request.headers):
            log.warning("config save refused: cross-origin %r", request.headers.get("origin"))
            return _error(403, "cross-origin request refused")
        try:
            body = await _json_body(request)
        except _HTTPError as exc:
            return _error(exc.status, exc.message)
        if group == "ui":
            return await _save_ui(body)
        try:
            await asyncio.to_thread(write_group, group_path(group), group, body)
        except SettingsError as exc:
            return _error(422, "invalid settings", errors=exc.errors)
        except ConfigError as exc:
            # The file exists but cannot be read; saving over it would lose data.
            log.error("config %s not saved: %s", group, exc)
            return _error(409, "the existing file is not valid YAML; fix or remove it first")
        except OSError as exc:
            log.error("config %s not saved: %s", group, exc)
            return _error(500, f"could not write the {group} file: {exc.strerror or 'I/O error'}")
        message = restart_message(group)
        log.info("config %s saved", group)
        return {
            "ok": True,
            "group": group,
            "values": read_group(group_path(group), group),
            "restart_required": True,
            "message": message,
        }

    async def _save_ui(body: Dict[str, Any]):
        """UI group: on_driver_disconnect (live) and the login (live).

        A login change needs the current password. Everything is checked before
        anything is written.
        """
        values = {k: v for k, v in body.items() if k not in _ACCOUNT_KEYS}
        try:
            clean = validate_values("ui", values)
        except SettingsError as exc:
            return _error(422, "invalid settings", errors=exc.errors)

        account = any(k in body for k in _ACCOUNT_KEYS)
        username = body.get("username")
        new_password = body.get("new_password")
        current_password = body.get("current_password")
        if account:
            errors: Dict[str, str] = {}
            if not isinstance(current_password, str) or not current_password:
                errors["current_password"] = "required to change the login"
            if not isinstance(new_password, str):
                errors["new_password"] = "required to change the login"
            else:
                try:
                    validate_new_password(new_password)
                except ValueError as exc:
                    errors["new_password"] = str(exc)
            if username is not None:
                if not isinstance(username, str):
                    errors["username"] = "must be text"
                else:
                    try:
                        validate_username(username)
                    except ValueError as exc:
                        errors["username"] = str(exc)
            if errors:
                return _error(422, "invalid settings", errors=errors)
            live = current["cfg"]
            if not await asyncio.to_thread(check_credentials, live, live.username, current_password):
                return _error(403, "invalid settings", errors={"current_password": "wrong password"})

        ui_path = group_path("ui")
        try:
            if clean:
                await asyncio.to_thread(write_group, ui_path, "ui", clean)
            if account:
                await asyncio.to_thread(write_auth, str(ui_path),
                                        password=new_password, username=username)
        except SettingsError as exc:  # validated above; kept for safety
            return _error(422, "invalid settings", errors=exc.errors)
        except (ConfigError, OSError, ValueError) as exc:
            log.error("ui config not saved: %s", exc)
            return _error(500, "could not save the UI config")

        # Re-read the file so the live config matches what is on disk.
        try:
            current["cfg"] = await asyncio.to_thread(load_config, str(ui_path))
        except (ConfigError, OSError) as exc:
            log.error("ui config saved but not reloaded: %s", exc)
            return _error(500, "saved, but the UI could not reload its config; restart tankie-ui")
        hub.configure(on_driver_disconnect=current["cfg"].on_driver_disconnect)
        clear_auth_cache()  # write_auth clears it too; this keeps the rule in one place
        if account:
            for socket in list(control_sockets):
                try:
                    await socket.close(code=1008, reason="login changed")
                except Exception:  # noqa: BLE001 - already closed; the handler cleans up
                    pass
        message = ("saved; the new login applies now. Log in again with the new credentials."
                   if account else "saved; applied now.")
        return {
            "ok": True,
            "group": "ui",
            "values": {
                "on_driver_disconnect": current["cfg"].on_driver_disconnect,
                "username": current["cfg"].username,
                "password_is_default": current["cfg"].uses_default_password,
            },
            "restart_required": False,
            "message": message,
        }

    # -- ESP card (issue #199, part 2) -----------------------------------------
    # Every ESP command goes to the bridge as src=ui: the bridge allows ui in
    # any control mode and never accepts these from brain or ai. The password
    # is only ever in the request body and the bridge line; it is never logged
    # or returned.

    async def _esp_send(cmd: Dict[str, Any]) -> Dict[str, Any]:
        return await send_command(cfg.bridge_socket, dict(cmd, src="ui"),
                                  timeout_s=cfg.bridge_timeout_s)

    @app.get("/api/esp/wifi")
    async def get_esp_wifi():
        try:
            reply = await _esp_send({"cmd": "get_wifi"})
        except BridgeUnavailable as exc:
            return _bridge_down(exc)
        return _esp_response(reply, lambda: {
            "ssid": reply.get("ssid"), "mode": reply.get("mode"), "ip": reply.get("ip"),
        })

    @app.post("/api/esp/wifi")
    async def post_esp_wifi(request: Request):
        if not _same_origin(request.headers):
            log.warning("ESP Wi-Fi refused: cross-origin %r", request.headers.get("origin"))
            return _error(403, "cross-origin request refused")
        try:
            body = await _json_body(request)
        except _HTTPError as exc:
            return _error(exc.status, exc.message)
        try:
            fields = validate_wifi(body)
        except EspInputError as exc:
            return _error(422, "invalid settings", errors=exc.errors)
        action = "reset" if fields.get("reset") else "save"
        try:
            reply = await _esp_send(dict(fields, cmd="set_wifi"))
        except BridgeUnavailable as exc:
            return _bridge_down(exc)
        log.info("ESP Wi-Fi %s: %s", action, "ok" if reply.get("ok") else reply.get("code"))
        return _esp_response(reply, lambda: {
            "message": ("Wi-Fi reset. The ESP reboots now and has no Wi-Fi until it is set again."
                        if action == "reset" else
                        "Wi-Fi saved. The ESP reboots now to apply it. If it cannot join the "
                        "network, it starts its setup AP tankie-esp; set Wi-Fi again from here."),
        })

    @app.post("/api/esp/ota-auth")
    async def post_esp_ota_auth(request: Request):
        if not _same_origin(request.headers):
            log.warning("ESP OTA login refused: cross-origin %r", request.headers.get("origin"))
            return _error(403, "cross-origin request refused")
        try:
            body = await _json_body(request)
        except _HTTPError as exc:
            return _error(exc.status, exc.message)
        try:
            login = validate_ota_auth(body)
        except EspInputError as exc:
            return _error(422, "invalid settings", errors=exc.errors)
        try:
            reply = await _esp_send(dict(login, cmd="set_ota_auth"))
        except BridgeUnavailable as exc:
            return _bridge_down(exc)
        log.info("ESP OTA login set: %s", "ok" if reply.get("ok") else reply.get("code"))
        return _esp_response(reply, lambda: {
            "user": login["user"],
            "message": ("OTA login saved on the ESP. Update OTA_USER and OTA_PASS in "
                        "/etc/tankie/flash.conf (or /etc/tankie/flash.env, which wins) to match, or flash_ota.sh "
                        "will fail to log in."),
        })

    # -- control tab ----------------------------------------------------------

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
        if not _same_origin(websocket.headers):
            log.warning("control websocket refused: cross-origin %r", websocket.headers.get("origin"))
            await websocket.close(code=1008)
            return
        await websocket.accept()
        control_sockets.add(websocket)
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
            control_sockets.discard(websocket)
            pusher.cancel()
            await hub.disconnect(client)

    return app


# Bridge reply codes for ESP input the ESP itself refuses (or the bridge refuses
# before sending). Their field names a form input; the message names no value.
_ESP_INPUT_CODES = ("missing", "range", "overflow")


def _bridge_down(exc: BridgeUnavailable) -> JSONResponse:
    """The bridge did not answer: 504 when it timed out, else 503."""
    if exc.timed_out:
        log.warning("bridge did not answer in time")
        return _error(504, "the bridge did not answer in time", code="timeout")
    log.warning("bridge unavailable: %s", exc)
    return _error(503, "the bridge is unavailable", code="link_down")


def _esp_response(reply: Dict[str, Any], ok_body) -> JSONResponse:
    """Map a bridge reply for an ESP command to an HTTP result.

    200 ok (``ok_body()`` is merged in); 422 the ESP or the bridge refused an
    input (``errors`` names the field); 403 the bridge's source gate; 504 no
    ESP reply in time; 503 the serial link is down; 502 any other ESP error.
    The bridge's message is passed on only where it names no value.
    """
    if reply.get("ok") is True:
        return JSONResponse({"ok": True, **ok_body()})
    code = reply.get("code")
    field = reply.get("field")
    message = str(reply.get("error") or "the ESP did not confirm the command")
    if code == "timeout":
        return _error(504, "the ESP did not answer in time", code=code)
    if code == "link_down":
        return _error(503, "the serial link to the ESP is down", code=code)
    if code == "mode":
        return _error(403, message, code=code)
    if code in _ESP_INPUT_CODES:
        # overflow has no field from the bridge: the password is the usual cause.
        name = field if isinstance(field, str) and field else "pass"
        return _error(422, "the ESP refused these settings", code=code,
                      errors={name: "the ESP refused this value (%s)" % code})
    return _error(502, message, code=code)


async def _json_body(request: Request) -> Dict[str, Any]:
    """Read a JSON object body, at most ``_MAX_BODY_BYTES``. Raises _HTTPError."""
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        raise _HTTPError(415, "send the settings as application/json")
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > _MAX_BODY_BYTES:
        raise _HTTPError(413, "request body too large")
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            raise _HTTPError(413, "request body too large")
        chunks.append(chunk)
    try:
        data = json.loads(b"".join(chunks))
    except ValueError:
        raise _HTTPError(400, "body is not valid JSON") from None
    if not isinstance(data, dict):
        raise _HTTPError(400, "body must be a JSON object")
    return data


def _same_origin(headers) -> bool:
    """True if there is no Origin header, or it matches the Host header."""
    origin = headers.get("origin")
    if origin is None:
        return True
    host = (headers.get("host") or "").lower()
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
