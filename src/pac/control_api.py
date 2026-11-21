"""The control API behind the Routes panel: a narrow, authenticated surface over the router.

  GET  /v1/routes                         configured routes with effective state (reader+)
  PUT  /v1/routes/{route_id}/availability pause / cool down / resume one route (operator, owner)
  GET  /v1/routes/{route_id}/events       bounded, paginated action history (reader+)
  GET  /routes                            the control panel (static; it holds no data)
  POST|GET|DELETE /v1/session             browser sign-in with an access token

`route_id` is the route with its slashes written as '~' (agy/a/argon -> agy~a~argon): a route
name is three path segments, which a single path parameter cannot carry.

Authentication. The backend holds a file of users (actor, role, SHA-256 of an access token).
A browser signs in once with its token and gets an HttpOnly, SameSite=Strict, signed session
cookie plus a CSRF token; every state-changing request from a cookie session must send that
token in X-CSRF-Token and a same-origin Origin header. A script may instead send the token as
`Authorization: Bearer`, which is not ambient and needs no CSRF token. The actor recorded for
a command is always the authenticated user; the request body has no such field and rejects
unknown fields. The API reaches Temporal with its own client and issues only the router's
`set_availability` update: no arbitrary signal, workflow, shell, YAML or systemd access.
Deploy it on 127.0.0.1 behind the TLS reverse proxy that also serves the panel, so browser and
API share one origin (docs/pac-route-controls.md).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from pac import route_audit
from pac import route_control as rc
from pac.config import Routes

log = logging.getLogger("pac.control_api")
STATIC = Path(__file__).parent / "static"
ROLES = {"reader": 1, "operator": 2, "owner": 3}
SESSION_COOKIE = "pac_session"
MAX_BODY = 4096
COMMAND_TIMEOUT = 20.0
LOGIN_FAILURES = 10          # per client, per LOGIN_WINDOW
LOGIN_WINDOW = 300


class Gateway(Protocol):
    """What the API needs from the router. The real one speaks Temporal; tests fake it."""

    async def snapshot(self) -> dict: ...
    async def set_availability(self, cmd: rc.RouteCommand) -> dict: ...
    async def workers(self, routes: list[str]) -> dict: ...


@dataclass(frozen=True)
class User:
    actor: str
    role: str
    via: str  # "session" | "bearer"
    csrf: str = ""


@dataclass
class AuthConfig:
    secret: bytes
    users: list[dict]
    session_seconds: int = 12 * 3600
    secure_cookies: bool = True
    allowed_origins: tuple[str, ...] = ()

    @classmethod
    def load(cls, path) -> "AuthConfig":
        """{"session_secret": hex (>= 32 bytes), "session_hours": 12, "secure_cookies": true,
        "allowed_origins": ["https://pac.example"], "users": [{"actor", "role", "token_sha256"}]}"""
        data = json.loads(Path(path).read_text())
        secret = bytes.fromhex(data["session_secret"])
        if len(secret) < 32:
            raise ValueError("session_secret must be at least 32 bytes of hex")
        users = data.get("users") or []
        for u in users:
            if u.get("role") not in ROLES or not u.get("actor") or len(u.get("token_sha256", "")) != 64:
                raise ValueError(f"bad user entry: {u.get('actor')!r}")
        return cls(secret=secret, users=users, session_seconds=int(float(data.get("session_hours", 12)) * 3600),
                   secure_cookies=bool(data.get("secure_cookies", True)),
                   allowed_origins=tuple(data.get("allowed_origins") or ()))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, config: AuthConfig):
        self.config = config
        self._failures: dict[str, list[float]] = {}

    def _user_for(self, token: str) -> dict | None:
        digest, found = token_hash(token), None
        for u in self.config.users:  # compare against every entry: no early exit on a match
            if hmac.compare_digest(digest, u["token_sha256"]):
                found = u
        return found

    def check_rate(self, client: str):
        now = time.monotonic()
        recent = [t for t in self._failures.get(client, []) if now - t < LOGIN_WINDOW]
        self._failures[client] = recent
        if len(recent) >= LOGIN_FAILURES:
            raise HTTPException(429, "too many failed sign-ins; wait a few minutes")

    def fail(self, client: str):
        self._failures.setdefault(client, []).append(time.monotonic())

    def login(self, token: str) -> tuple[dict, str, dict] | None:
        user = self._user_for(token)
        if user is None:
            return None
        exp = int(time.time()) + self.config.session_seconds
        csrf = secrets.token_urlsafe(24)
        payload = {"a": user["actor"], "r": user["role"], "exp": exp, "csrf": csrf}
        body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        sig = hmac.new(self.config.secret, body.encode(), hashlib.sha256).hexdigest()
        return user, f"{body}.{sig}", payload

    def read_cookie(self, value: str) -> User | None:
        try:
            body, sig = value.rsplit(".", 1)
            want = hmac.new(self.config.secret, body.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, want):
                return None
            payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            if payload["exp"] < time.time() or payload["r"] not in ROLES:
                return None
            # The user must still exist with that role: removing a user ends their sessions.
            if not any(u["actor"] == payload["a"] and u["role"] == payload["r"] for u in self.config.users):
                return None
            return User(payload["a"], payload["r"], "session", payload["csrf"])
        except (ValueError, KeyError, TypeError):
            return None

    def authenticate(self, request: Request) -> User | None:
        header = request.headers.get("authorization", "")
        if header[:7].lower() == "bearer ":
            user = self._user_for(header[7:].strip())
            return User(user["actor"], user["role"], "bearer") if user else None
        cookie = request.cookies.get(SESSION_COOKIE)
        return self.read_cookie(cookie) if cookie else None


class AvailabilityBody(BaseModel):
    """What a client may say. There is no actor field: unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")
    command_id: str = Field(max_length=64)
    mode: str = Field(max_length=16)
    expected_revision: int
    reason: str = Field(default="", max_length=rc.MAX_REASON)
    duration_seconds: int | None = None
    until: str = Field(default="", max_length=40)


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(max_length=256)


ERROR_STATUS = {"revision_conflict": 409, "unknown_route": 404, "bad_route_id": 404, "inventory_unsynced": 503,
                "command_id_reused": 409}


def error(status: int, code: str, message: str, **extra) -> JSONResponse:
    return JSONResponse({"error": code, "message": message, **extra}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def create_app(routes: Routes, gateway: Gateway, auth: Auth, now=lambda: datetime.now(timezone.utc)) -> FastAPI:
    app = FastAPI(title="pac route control", docs_url=None, redoc_url=None, openapi_url=None)
    configured = set(routes.pools)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_BODY:
            return error(413, "too_large", f"requests are limited to {MAX_BODY} bytes")
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Content-Security-Policy",
                                    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                                    "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        if request.url.path.startswith("/v1/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def principal(request: Request) -> User:
        user = auth.authenticate(request)
        if user is None:
            raise HTTPException(401, "sign in required")
        return user

    def writer(request: Request, user: User = Depends(principal)) -> User:
        if ROLES[user.role] < ROLES["operator"]:
            raise HTTPException(403, "changing routes needs the operator or owner role")
        if user.via == "session":
            origin = request.headers.get("origin", "")
            host = request.headers.get("host", "")
            allowed = auth.config.allowed_origins
            same = (origin in allowed) if allowed else (origin.split("://", 1)[-1] == host and bool(origin))
            if not same:
                raise HTTPException(403, "cross-origin request refused")
            sent = request.headers.get("x-csrf-token", "")
            if not sent or not hmac.compare_digest(sent, user.csrf):
                raise HTTPException(403, "missing or wrong CSRF token")
        return user

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException):
        return error(exc.status_code, {401: "unauthenticated", 403: "forbidden", 429: "rate_limited"}.get(exc.status_code, "error"),
                     str(exc.detail))

    # ---- session ----------------------------------------------------------------------
    @app.post("/v1/session")
    async def sign_in(body: LoginBody, request: Request, response: Response):
        client = request.client.host if request.client else "-"
        auth.check_rate(client)
        done = auth.login(body.token)
        if done is None:
            auth.fail(client)
            return error(401, "unauthenticated", "that token is not recognised")
        user, cookie, payload = done
        response.set_cookie(SESSION_COOKIE, cookie, max_age=auth.config.session_seconds, httponly=True,
                            samesite="strict", secure=auth.config.secure_cookies, path="/")
        return {"actor": user["actor"], "role": user["role"], "csrf_token": payload["csrf"],
                "expires_at": datetime.fromtimestamp(payload["exp"], timezone.utc).isoformat()}

    @app.get("/v1/session")
    async def whoami(user: User = Depends(principal)):
        return {"actor": user.actor, "role": user.role, "csrf_token": user.csrf, "can_write": ROLES[user.role] >= 2}

    @app.delete("/v1/session")
    async def sign_out(response: Response, user: User = Depends(writer)):
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    # ---- routes -----------------------------------------------------------------------
    @app.get("/v1/routes")
    async def list_routes(user: User = Depends(principal)):
        try:
            snapshot = await asyncio.wait_for(gateway.snapshot(), COMMAND_TIMEOUT)
            workers = await asyncio.wait_for(gateway.workers(sorted(configured)), COMMAND_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - any failure to read the router is "unavailable"
            log.warning("router unavailable: %s", exc)
            return error(503, "router_unavailable", "the router cannot be read right now")
        view = rc.build_view(snapshot, now(), workers)
        drift = sorted(configured - set(snapshot.get("inventory") or {})) if snapshot.get("inventory") is not None else []
        view["inventory_drift"] = drift  # configured here, unknown to the router: restart the control worker
        view["audit_pending"] = snapshot.get("audit_pending", 0)
        view["viewer"] = {"actor": user.actor, "role": user.role, "can_write": ROLES[user.role] >= 2}
        return view

    def route_of(route_id: str) -> str:
        try:
            route = rc.route_from_id(route_id)
        except rc.CommandError:
            raise HTTPException(404, "no such route") from None
        return route

    @app.put("/v1/routes/{route_id}/availability")
    async def set_availability(route_id: str, body: AvailabilityBody, user: User = Depends(writer)):
        route = route_of(route_id)
        if route not in configured:
            return error(404, "unknown_route", f"{route} is not a configured route")
        cmd = rc.RouteCommand(command_id=body.command_id, route=route, mode=body.mode,
                              expected_revision=body.expected_revision, actor=user.actor, reason=body.reason,
                              duration_seconds=body.duration_seconds, until=body.until)
        try:
            ack = await asyncio.wait_for(gateway.set_availability(cmd), COMMAND_TIMEOUT)
        except rc.CommandError as exc:
            return error(ERROR_STATUS.get(exc.code, 422), exc.code, exc.message, **exc.details)
        except asyncio.TimeoutError:
            # The update may still be applied: the client retries with the same command_id.
            return error(504, "outcome_unknown", "no acknowledgement; retry with the same command_id",
                         command_id=body.command_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("command failed: %s", exc)
            return error(503, "router_unavailable", "the router did not accept the command",
                         command_id=body.command_id)
        log.info("route %s -> %s by %s rev %s", route, ack["mode"], user.actor, ack["revision"])
        return ack

    @app.get("/v1/routes/{route_id}/events")
    async def route_events(route_id: str, before: int | None = None, limit: int = 50, user: User = Depends(principal)):
        route = route_of(route_id)
        if route not in configured:
            return error(404, "unknown_route", f"{route} is not a configured route")
        return route_audit.read_page(routes.state_dir, route, before, limit)

    # ---- the panel --------------------------------------------------------------------
    @app.get("/routes")
    async def panel():
        return FileResponse(STATIC / "routes.html", media_type="text/html")

    @app.get("/routes/assets/{name}")
    async def asset(name: str):
        if name not in {"routes.js", "routes.css"}:
            raise HTTPException(404, "not found")
        return FileResponse(STATIC / name)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    return app


class TemporalGateway:
    """The real gateway: queries and updates the Router workflow with this process's client."""

    def __init__(self, client, routes: Routes):
        from pac.router import ROUTER_ID

        self.client, self.routes = client, routes
        self.handle = client.get_workflow_handle(ROUTER_ID)

    async def snapshot(self) -> dict:
        return await self.handle.query("route_state")

    async def set_availability(self, cmd: rc.RouteCommand) -> dict:
        from temporalio.client import WorkflowUpdateFailedError
        from temporalio.exceptions import ApplicationError

        try:
            return await self.handle.execute_update("set_availability", cmd, result_type=dict)
        except WorkflowUpdateFailedError as exc:
            cause = exc.cause
            if isinstance(cause, ApplicationError) and cause.type:
                details = {}
                if cause.details and isinstance(cause.details[0], dict):
                    details = {k: v for k, v in cause.details[0].items() if k == "current_revision"}
                raise rc.CommandError(cause.type, cause.message, **details) from None
            raise

    async def workers(self, routes: list[str]) -> dict:
        """Is a worker polling each route's queue, and when was it last seen. A poller is the only
        reliable signal Temporal gives; active attempts are not exposed, so they are not shown."""
        from temporalio.api.enums.v1 import TaskQueueType
        from temporalio.api.taskqueue.v1 import TaskQueue
        from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest

        from pac.config import pool_queue

        async def one(route: str) -> tuple[str, dict]:
            try:
                resp = await self.client.workflow_service.describe_task_queue(DescribeTaskQueueRequest(
                    namespace=self.client.namespace, task_queue=TaskQueue(name=pool_queue(route)),
                    task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY))
                seen = [p.last_access_time.ToDatetime(tzinfo=timezone.utc) for p in resp.pollers]
                latest = max(seen).isoformat() if seen else None
                return route, {"available": bool(seen), "observed_at": latest}
            except Exception as exc:  # noqa: BLE001
                return route, {"available": None, "observed_at": None, "error": type(exc).__name__}

        return dict(await asyncio.gather(*(one(r) for r in routes)))


def build(routes_path: str, auth_path: str) -> FastAPI:
    """Process entry: uvicorn --factory pac.control_api:app_from_env (see main())."""
    from temporalio.client import Client

    from pac.config import load_routes

    routes = load_routes(routes_path)
    holder: dict[str, Any] = {}

    class Lazy:
        """Connects on first use so the API starts (and says 'unavailable') while Temporal is down."""

        async def _gw(self):
            if "gw" not in holder:
                client = await Client.connect(routes.temporal_address, namespace=routes.namespace)
                holder["gw"] = TemporalGateway(client, routes)
            return holder["gw"]

        async def snapshot(self):
            return await (await self._gw()).snapshot()

        async def set_availability(self, cmd):
            return await (await self._gw()).set_availability(cmd)

        async def workers(self, names):
            return await (await self._gw()).workers(names)

    return create_app(routes, Lazy(), Auth(AuthConfig.load(auth_path)))


def add_user(path, actor: str, role: str, origin: str = "") -> str:
    """Create or extend the auth file with a user; returns the new access token, shown once.
    Only the token's SHA-256 is stored."""
    if role not in ROLES or not actor.strip():
        raise ValueError("role must be one of %s and actor must not be empty" % ", ".join(ROLES))
    file = Path(path)
    data = json.loads(file.read_text()) if file.exists() else {
        "session_secret": secrets.token_hex(32), "session_hours": 12, "secure_cookies": True,
        "allowed_origins": [], "users": []}
    if any(u["actor"] == actor for u in data["users"]):
        raise ValueError(f"{actor} already exists; edit the file to rotate or remove")
    token = secrets.token_urlsafe(32)
    data["users"].append({"actor": actor, "role": role, "token_sha256": token_hash(token)})
    if origin and origin not in data["allowed_origins"]:
        data["allowed_origins"].append(origin)
    file.write_text(json.dumps(data, indent=1) + "\n")
    file.chmod(0o640)
    return token


def main(argv=None):
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="pac route control API")
    parser.add_argument("--routes")
    parser.add_argument("--auth", required=True, help="users and session secret (JSON, mode 0640)")
    parser.add_argument("--add-user", metavar="ACTOR", help="add a user to --auth, print the token once, and exit")
    parser.add_argument("--role", default="operator", choices=sorted(ROLES))
    parser.add_argument("--origin", default="", help="public origin of the panel, e.g. https://pac.example.org")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8480)
    args = parser.parse_args(argv)
    if args.add_user:
        print(add_user(args.auth, args.add_user, args.role, args.origin))
        return
    if not args.routes:
        parser.error("--routes is required to serve")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    uvicorn.run(build(args.routes, args.auth), host=args.host, port=args.port, proxy_headers=False)


if __name__ == "__main__":
    main()
