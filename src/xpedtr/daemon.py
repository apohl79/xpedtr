from __future__ import annotations

import asyncio
import fcntl
import hmac
import json
import logging
import os
import secrets
import socket
import stat
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles

from .service import Service, ServiceError
from .question_markdown import render_question
from .mcp_server import create_mcp
from .scheduler import Scheduler
from .health import monitor, record_failure
from .event_stream import create_event_stream_route
from .runtime_policy import RuntimePolicy
from .terminal import terminal_endpoint


def home_path() -> Path:
    return Path(os.environ.get("XPEDTR_HOME", Path.home() / ".xpedtr")).expanduser()


def create_app(service: Service, token: str, port: int) -> Starlette:
    sessions: set[str] = set()
    host = f"127.0.0.1:{port}"
    probes = {}
    listings = {}
    mcp_manager, mcp_endpoint = create_mcp(service, probes, listings)
    scheduler = Scheduler(
        service.db, service=service, probes=probes, tool_listings=listings,
        mcp_command=sys.executable,
        mcp_args=("-m", "xpedtr.cli", "mcp-stdio"),
        mcp_http_url=f"http://{host}/mcp/",
        mcp_env={"XPEDTR_HOME": str(home_path()), **({"PYTHONPATH": os.environ["PYTHONPATH"]} if "PYTHONPATH" in os.environ else {})},
        permission=RuntimePolicy(service.db),
    )

    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with mcp_manager.run():
            await scheduler.start()
            health_task = asyncio.create_task(monitor(service, scheduler))
            try:
                yield
            finally:
                health_task.cancel()
                await asyncio.gather(health_task, return_exceptions=True)
                await scheduler.close()

    def valid_origin(request: Request) -> bool:
        return request.headers.get("origin") == f"http://{host}"

    async def session(request: Request) -> JSONResponse:
        # No secret: a page on another origin cannot forge Origin or Sec-Fetch-Site in a browser,
        # and the Host check in the middleware stops DNS rebinding.
        if not valid_origin(request) or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
            return JSONResponse({"error": "invalid origin"}, status_code=403)
        session_token = secrets.token_urlsafe(32)
        sessions.add(session_token)
        response = JSONResponse({"ready": True})
        response.set_cookie("xpedtr_session", session_token, httponly=True, samesite="strict", path="/")
        return response

    async def execute(request: Request) -> JSONResponse:
        authorization = request.headers.get("authorization", "")
        admin = hmac.compare_digest(authorization, f"Bearer {token}")
        browser = request.cookies.get("xpedtr_session") in sessions and valid_origin(request)
        if not admin and not browser:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        factory_id, operation = None, "request"
        try:
            data: Any = await request.json()
            if not isinstance(data, dict):
                raise ValueError("request must be an object")
            operation = data.get("operation")
            params = data.get("params", {})
            factory_id = data.get("factory_id")
            if not isinstance(operation, str) or not isinstance(params, dict):
                raise ValueError("operation must be a string and params must be an object")
            if factory_id is not None and not isinstance(factory_id, str):
                raise ValueError("factory_id must be a string")
            if operation == "__ui_token":
                if not admin:
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                result = {"url": f"http://{host}/"}
            elif operation == "setup":
                result = service.setup(**params)
            elif operation == "update.check":
                from .update import check

                result = await asyncio.to_thread(check)
            elif operation == "update.deploy":
                from .update import schedule_deploy

                result = await asyncio.to_thread(schedule_deploy)
            elif operation in ("harness.test", "harness.detect", "harness.refresh_models", "member.launch", "inbox.reveal"):
                result = await asyncio.to_thread(service.execute, operation, params, factory_id=factory_id)
            else:
                result = service.execute(operation, params, factory_id=factory_id)
            if browser and not admin and operation == "inbox.list":
                for item in result:
                    item["markdown"] = render_question(item)
            return JSONResponse(result)
        except (ServiceError, ValueError, TypeError) as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        except Exception as error:  # keep the UI's error line readable: always JSON, with the cause
            logging.getLogger("xpedtr").exception("operation failed")
            try:
                record_failure(service, factory_id, "operation_failed", f"{operation[:80]}: {type(error).__name__}")
            except Exception:
                logging.getLogger("xpedtr").exception("could not persist operation incident")
            return JSONResponse({"error": f"internal error: {type(error).__name__}: {error}"}, status_code=500)

    def authorize_events(request: Request, factory_id: str) -> bool:
        admin = hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {token}")
        browser = request.cookies.get("xpedtr_session") in sessions
        if not (admin or browser):
            return False
        with service.db.connect() as connection:
            return connection.execute("SELECT 1 FROM factories WHERE id = ?", (factory_id,)).fetchone() is not None

    app = Starlette(routes=[
        Route("/api/session", session, methods=["POST"]),
        Route("/api/execute", execute, methods=["POST"]),
        create_event_stream_route(service, authorize_events),
        WebSocketRoute(
            "/api/terminal/{factory}/{member}",
            terminal_endpoint(
                service, host, lambda ws: ws.cookies.get("xpedtr_session") in sessions,
                {"XPEDTR_HOME": str(home_path()), **({"PYTHONPATH": os.environ["PYTHONPATH"]} if "PYTHONPATH" in os.environ else {})},
            ),
        ),
        Mount("/mcp", app=mcp_endpoint),
    ], lifespan=lifespan)

    async def validate_host(request: Request, call_next):
        origin = request.headers.get("origin")
        if request.headers.get("host") != host or (origin is not None and not valid_origin(request)):
            return JSONResponse({"error": "invalid host or origin"}, status_code=403)
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=validate_host)
    app.mount("/", StaticFiles(directory=Path(__file__).parent / "web", html=True, check_dir=False), name="web")
    return app


DEFAULT_PORT = 50505


def _bind(host: str, home: Path, port: int | None) -> socket.socket:
    """Bind the requested port; by default the remembered one, else 50505, else a free port that is then remembered."""
    remembered = home / "ui-port"
    if port is None:
        try:
            candidates = [int(remembered.read_text().strip())]
        except (OSError, ValueError):
            candidates = [DEFAULT_PORT]
        candidates.append(0)
    else:
        candidates = [port]
    last: OSError | None = None
    for candidate in candidates:
        sock = None
        for attempt in range(6 if candidate else 1):  # a restarting daemon may still hold its port for a moment
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, candidate))
                break
            except OSError as error:
                sock.close()
                sock, last = None, error
                time.sleep(0.5)
        if sock is None:
            continue
        if port is None:
            remembered.write_text(str(sock.getsockname()[1]))
        return sock
    raise RuntimeError(f"cannot bind a port: {last}")


def run_server(*, host: str = "127.0.0.1", port: int | None = None) -> None:
    if host != "127.0.0.1":
        raise ValueError("daemon host must be 127.0.0.1")
    home = home_path()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    home_stat = home.lstat()
    if stat.S_ISDIR(home_stat.st_mode) and home_stat.st_uid == os.getuid() and home_stat.st_mode & 0o077:
        # launchd creates the home to hold the service log before the daemon starts, with a looser mode.
        home.chmod(0o700)
        home_stat = home.lstat()
    if not stat.S_ISDIR(home_stat.st_mode) or home_stat.st_uid != os.getuid() or home_stat.st_mode & 0o077:
        raise RuntimeError(f"Xpedtr home must be a user-owned private directory (mode 0700): {home}")
    lock_fd = os.open(home / "daemon.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("an Xpedtr daemon is already running for this home") from error
        sock = _bind(host, home, port)
        try:
            sock.listen(128)
            actual_port = sock.getsockname()[1]
            token = secrets.token_urlsafe(32)
            app = create_app(Service(), token, actual_port)
            runtime = home / "daemon.json"
            temporary = home / f".daemon-{os.getpid()}.json"
            descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(descriptor, "w") as stream:
                    json.dump({"port": actual_port, "token": token, "pid": os.getpid()}, stream)
                os.replace(temporary, runtime)
            finally:
                temporary.unlink(missing_ok=True)
            try:
                server = uvicorn.Server(
                    uvicorn.Config(app, log_level="warning", access_log=False, timeout_graceful_shutdown=3)
                )
                server.run(sockets=[sock])
            finally:
                runtime.unlink(missing_ok=True)
        finally:
            sock.close()
    finally:
        os.close(lock_fd)
