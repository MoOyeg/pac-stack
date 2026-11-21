"""The control API: authentication, roles, CSRF, route identifiers, validation and error mapping
(against a fake router that applies commands with the real policy), then the whole path to a
real Router workflow on Temporal's test server."""

import asyncio
import dataclasses
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

pytest.importorskip("temporalio")
pytest.importorskip("fastapi")
import httpx  # noqa: E402

from pac import control_api as api  # noqa: E402
from pac import route_audit  # noqa: E402
from pac import route_control as rc  # noqa: E402
from pac import router  # noqa: E402
from pac.config import load_routes  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
ROUTES = load_routes(Path(__file__).parent / "fixtures/routes.yaml")
ARGON = "agy/a/gemini"
TOKENS = {"reader": "tok-reader-0000000000000000", "operator": "tok-operator-00000000000000",
          "owner": "tok-owner-000000000000000000"}
USERS = [{"actor": "rita", "role": "reader", "token_sha256": api.token_hash(TOKENS["reader"])},
         {"actor": "oscar", "role": "operator", "token_sha256": api.token_hash(TOKENS["operator"])},
         {"actor": "olga", "role": "owner", "token_sha256": api.token_hash(TOKENS["owner"])}]
SECRET = bytes(range(32))


def auth_config(**kw):
    return api.AuthConfig(secret=SECRET, users=USERS, secure_cookies=True, **kw)


class FakeGateway:
    """A router in memory: the real policy, no Temporal."""

    def __init__(self):
        self.state = router.RouterState()
        rc.set_inventory(self.state, {r: {"models": list(p.models), "cap": p.cap, "cli": p.cli, "account": p.account}
                                      for r, p in ROUTES.pools.items()}, datetime.now(timezone.utc))
        self.down = False
        self.hang = False
        self.worker_info = {}
        self.commands = []

    async def snapshot(self):
        if self.down:
            raise ConnectionError("temporal down")
        return {"health": {n: h.__dict__ for n, h in self.state.routes.items()},
                "controls": {n: c.__dict__ for n, c in self.state.controls.items()},
                "inventory": self.state.inventory, "inventory_at": "", "audit_pending": 0}

    async def set_availability(self, cmd):
        self.commands.append(cmd)
        if self.down:
            raise ConnectionError("temporal down")
        if self.hang:
            await asyncio.sleep(60)
        return rc.apply_command(self.state, cmd, datetime.now(timezone.utc))["result"]

    async def workers(self, routes):
        return self.worker_info


def make_app(gateway=None, **auth_kw):
    gateway = gateway or FakeGateway()
    app = api.create_app(ROUTES, gateway, api.Auth(auth_config(**auth_kw)))
    return app, gateway


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://panel.test")


def bearer(role):
    return {"Authorization": f"Bearer {TOKENS[role]}"}


def body(mode="paused", rev=0, cid="cmd-api-000001", **kw):
    return {"command_id": cid, "mode": mode, "expected_revision": rev, **kw}


URL = "/v1/routes/agy~a~gemini/availability"


# ---- authentication and roles ----------------------------------------------------------------
@pytest.mark.asyncio
async def test_reads_need_a_login_and_writes_need_operator_or_owner():
    app, gw = make_app()
    async with client(app) as c:
        assert (await c.get("/v1/routes")).status_code == 401
        assert (await c.put(URL, json=body())).status_code == 401
        assert (await c.put(URL, json=body(), headers={"Authorization": "Bearer nonsense"})).status_code == 401
        assert (await c.get("/v1/routes", headers=bearer("reader"))).status_code == 200
        denied = await c.put(URL, json=body(), headers=bearer("reader"))
        assert denied.status_code == 403 and gw.commands == []
        assert (await c.put(URL, json=body(), headers=bearer("operator"))).status_code == 200
        assert (await c.put(URL, json=body("available", 1, "cmd-api-000002"), headers=bearer("owner"))).status_code == 200


@pytest.mark.asyncio
async def test_the_actor_is_the_authenticated_user_and_the_body_cannot_name_one():
    app, gw = make_app()
    async with client(app) as c:
        forged = await c.put(URL, json={**body(), "actor": "somebody-else"}, headers=bearer("operator"))
        assert forged.status_code == 422 and gw.commands == []
        ok = await c.put(URL, json=body(), headers=bearer("operator"))
        assert ok.json()["changed_by"] == "oscar" and gw.commands[0].actor == "oscar"
        view = (await c.get("/v1/routes", headers=bearer("owner"))).json()
        row = next(r for r in view["routes"] if r["route"] == ARGON)
        assert row["operator"]["changed_by"] == "oscar"


@pytest.mark.asyncio
async def test_browser_session_requires_a_csrf_token_and_a_same_origin_request():
    app, gw = make_app()
    async with client(app) as c:
        assert (await c.post("/v1/session", json={"token": "wrong"})).status_code == 401
        login = await c.post("/v1/session", json={"token": TOKENS["operator"]})
        assert login.status_code == 200 and login.json()["actor"] == "oscar"
        cookie = login.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
        csrf = login.json()["csrf_token"]
        origin = {"Origin": "https://panel.test"}
        assert (await c.get("/v1/routes")).status_code == 200                       # the cookie reads
        assert (await c.put(URL, json=body(), headers=origin)).status_code == 403     # no CSRF token
        assert (await c.put(URL, json=body(), headers={**origin, "X-CSRF-Token": "x" * 32})).status_code == 403
        assert (await c.put(URL, json=body(), headers={"X-CSRF-Token": csrf})).status_code == 403   # no Origin
        evil = {"Origin": "https://evil.example", "X-CSRF-Token": csrf}
        assert (await c.put(URL, json=body(), headers=evil)).status_code == 403
        assert gw.commands == []
        ok = await c.put(URL, json=body(), headers={**origin, "X-CSRF-Token": csrf})
        assert ok.status_code == 200 and gw.commands[0].actor == "oscar"


@pytest.mark.asyncio
async def test_configured_origins_replace_the_host_comparison_behind_a_proxy():
    app, gw = make_app(allowed_origins=("https://pac.example.org",))
    async with client(app) as c:
        csrf = (await c.post("/v1/session", json={"token": TOKENS["owner"]})).json()["csrf_token"]
        assert (await c.put(URL, json=body(), headers={"Origin": "https://panel.test", "X-CSRF-Token": csrf})).status_code == 403
        ok = await c.put(URL, json=body(), headers={"Origin": "https://pac.example.org", "X-CSRF-Token": csrf})
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_forged_expired_and_revoked_sessions_are_rejected(monkeypatch):
    app, _ = make_app()
    async with client(app) as c:
        cookie = (await c.post("/v1/session", json={"token": TOKENS["reader"]})).cookies["pac_session"]
        c.cookies.clear()
        tampered = cookie[:-4] + ("0000" if not cookie.endswith("0000") else "1111")
        assert (await c.get("/v1/routes", cookies={"pac_session": tampered})).status_code == 401
        assert (await c.get("/v1/routes", cookies={"pac_session": cookie})).status_code == 200
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 10**7)   # months later
        assert (await c.get("/v1/routes", cookies={"pac_session": cookie})).status_code == 401
    # removing the user from the file ends their sessions
    app2, _ = make_app()
    async with client(app2) as c:
        cookie = (await c.post("/v1/session", json={"token": TOKENS["reader"]})).cookies["pac_session"]
    other = api.Auth(api.AuthConfig(secret=SECRET, users=USERS[1:]))
    assert other.read_cookie(cookie) is None


@pytest.mark.asyncio
async def test_failed_sign_ins_are_rate_limited():
    app, _ = make_app()
    async with client(app) as c:
        codes = [(await c.post("/v1/session", json={"token": f"guess-{i}"})).status_code for i in range(api.LOGIN_FAILURES + 2)]
        assert codes[:api.LOGIN_FAILURES] == [401] * api.LOGIN_FAILURES and codes[-1] == 429
        assert (await c.post("/v1/session", json={"token": TOKENS["owner"]})).status_code == 429   # also locked out


# ---- route identifiers -------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_route_names_with_slashes_travel_as_tilde_identifiers():
    app, gw = make_app()
    async with client(app) as c:
        ok = await c.put("/v1/routes/agy~a~gemini/availability", json=body(), headers=bearer("owner"))
        assert ok.status_code == 200 and gw.commands[0].route == "agy/a/gemini" and ok.json()["route"] == "agy/a/gemini"
        for bad in ("/v1/routes/agy/a/gemini/availability", "/v1/routes/agy%2Fa%2Fgemini/availability",
                    "/v1/routes/agy~a/availability", "/v1/routes/..~a~b/availability"):
            assert (await c.put(bad, json=body(cid="cmd-api-000009"), headers=bearer("owner"))).status_code == 404
        unknown = await c.put("/v1/routes/agy~a~retired/availability", json=body(cid="cmd-api-000010"), headers=bearer("owner"))
        assert unknown.status_code == 404 and unknown.json()["error"] == "unknown_route"
        assert len(gw.commands) == 1
        listed = (await c.get("/v1/routes", headers=bearer("reader"))).json()
        assert all(r["route_id"] == r["route"].replace("/", "~") for r in listed["routes"])


# ---- validation and error mapping --------------------------------------------------------------
@pytest.mark.asyncio
async def test_rejections_carry_stable_codes_and_conflicts_say_what_the_revision_is():
    app, gw = make_app()
    async with client(app) as c:
        h = bearer("operator")
        assert (await c.put(URL, json=body(), headers=h)).status_code == 200
        conflict = await c.put(URL, json=body("available", 0, "cmd-api-000002"), headers=h)
        assert conflict.status_code == 409 and conflict.json() == {
            "error": "revision_conflict", "message": "the route changed since it was read", "current_revision": 1}
        past = await c.put(URL, json=body("cooldown", 1, "cmd-api-000003", until="2020-01-01T00:00:00Z"), headers=h)
        assert past.status_code == 422 and past.json()["error"] == "bad_timestamp"
        naive = await c.put(URL, json=body("cooldown", 1, "cmd-api-000004", until="2030-01-01T00:00:00"), headers=h)
        assert naive.json()["error"] == "bad_timestamp"
        huge = await c.put(URL, json=body("cooldown", 1, "cmd-api-000005", duration_seconds=10**9), headers=h)
        assert huge.json()["error"] == "bad_duration"
        assert (await c.put(URL, json=body("paused", 1, "cmd-api-000006", reason="x" * 600), headers=h)).status_code == 422
        assert (await c.put(URL, content=b"x" * 5000, headers={**h, "Content-Type": "application/json"})).status_code == 413
        retry = await c.put(URL, json=body(), headers=h)                    # the first command again
        assert retry.status_code == 200 and retry.json()["duplicate"] is True
        reuse = await c.put(URL, json=body("available", 1, "cmd-api-000001"), headers=h)
        assert reuse.status_code == 409 and reuse.json()["error"] == "command_id_reused"
        assert gw.state.controls[ARGON].revision == 1


@pytest.mark.asyncio
async def test_an_unacknowledged_command_says_so_and_a_dead_router_is_unavailable(monkeypatch):
    app, gw = make_app()
    monkeypatch.setattr(api, "COMMAND_TIMEOUT", 0.2)
    async with client(app) as c:
        gw.hang = True
        lost = await c.put(URL, json=body(), headers=bearer("owner"))
        assert lost.status_code == 504 and lost.json()["error"] == "outcome_unknown"
        assert lost.json()["command_id"] == "cmd-api-000001"            # the client retries with this id
        gw.hang, gw.down = False, True
        assert (await c.get("/v1/routes", headers=bearer("reader"))).status_code == 503
        assert (await c.put(URL, json=body(cid="cmd-api-000002"), headers=bearer("owner"))).status_code == 503


# ---- the listing -------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_listing_shows_every_configured_route_with_stale_and_unknown_labels():
    app, gw = make_app()
    stale = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    gw.worker_info = {ARGON: {"available": True, "observed_at": stale},
                      "claude/a/fable": {"available": None, "observed_at": None, "error": "RPCError"}}
    router.apply_report(gw.state, "agy/a/old-pool", "quota", 600, "retired pool", None, datetime.now(timezone.utc))
    async with client(app) as c:
        view = (await c.get("/v1/routes", headers=bearer("reader"))).json()
    assert [r["route"] for r in view["routes"]] == sorted(ROUTES.pools)             # also the never-used ones
    rows = {r["route"]: r for r in view["routes"]}
    assert rows[ARGON]["worker"]["state"] == "stale" and rows["claude/a/fable"]["worker"]["state"] == "unknown"
    assert rows["claude/a/standard"]["worker"]["state"] == "unknown" and rows[ARGON]["worker"]["active_attempts"] is None
    assert rows[ARGON]["provider"]["state"] == "unknown" and rows[ARGON]["provider"]["verified"] is False
    assert rows[ARGON]["cap"] == 3 and rows[ARGON]["models"] == ["gemini-4-argon-medium"]
    assert [h["route"] for h in view["historical"]] == ["agy/a/old-pool"]
    assert view["viewer"] == {"actor": "rita", "role": "reader", "can_write": False}
    assert view["inventory_synced"] is True and view["inventory_drift"] == []


@pytest.mark.asyncio
async def test_reasons_are_returned_as_plain_text_and_history_is_paginated(tmp_path):
    routes = dataclasses.replace(ROUTES, state_dir=str(tmp_path))
    gw = FakeGateway()
    app = api.create_app(routes, gw, api.Auth(auth_config()))
    hostile = "<img src=x onerror=alert(1)>"
    async with client(app) as c:
        for i in range(5):
            rev = gw.state.controls[ARGON].revision if ARGON in gw.state.controls else 0
            ack = await c.put(URL, json=body("paused" if i % 2 == 0 else "available", rev, f"cmd-hist-{i:05d}", reason=hostile),
                              headers=bearer("operator"))
            gw_event = {"seq": ack.json()["audit_seq"], "route": ARGON, "at": "t", "actor": "oscar",
                        "to": {"mode": ack.json()["mode"]}, "reason": hostile}
            route_audit.append(tmp_path, gw_event)
        page = (await c.get("/v1/routes/agy~a~gemini/events?limit=2", headers=bearer("reader"))).json()
        assert [e["seq"] for e in page["events"]] == [5, 4] and page["next_before"] == 4
        page2 = (await c.get(f"/v1/routes/agy~a~gemini/events?limit=10&before={page['next_before']}", headers=bearer("reader"))).json()
        assert [e["seq"] for e in page2["events"]] == [3, 2, 1] and page2["next_before"] is None
        listing = await c.get("/v1/routes", headers=bearer("reader"))
        assert listing.headers["content-type"].startswith("application/json")
        assert listing.headers["cache-control"] == "no-store"
        assert (await c.get("/v1/routes/agy~a~gemini/events", headers={})).status_code == 401


@pytest.mark.asyncio
async def test_the_panel_is_static_and_locked_down():
    app, _ = make_app()
    async with client(app) as c:
        page = await c.get("/routes")
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        csp = page.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
        assert (await c.get("/routes/assets/routes.js")).status_code == 200
        assert (await c.get("/routes/assets/../control_api.py")).status_code == 404
        assert (await c.get("/routes/assets/secrets.json")).status_code == 404
        html = page.text
        assert "<script>" not in html and "onclick" not in html      # no inline script for the CSP to refuse


# ---- the whole path: API -> real Router on Temporal --------------------------------------------
def test_api_command_reaches_the_router_and_dispatch_honours_it(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    from pac import activities as acts
    from pac.config import CONTROL_QUEUE

    routes = dataclasses.replace(ROUTES, state_dir=str(tmp_path))

    @activity.defn(name="route_audit_append")
    def audit(event: dict) -> bool:
        return route_audit.append(routes.state_dir, event)

    async def scenario():
        try:
            env = await WorkflowEnvironment.start_time_skipping()
        except Exception as exc:
            pytest.skip(f"Temporal test server unavailable: {exc}")
        async with env:
            async with Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[router.Router], activities=[audit],
                              activity_executor=ThreadPoolExecutor(2)):
                await env.client.start_workflow(router.Router.run, id=router.ROUTER_ID, task_queue=CONTROL_QUEUE)
                await acts.sync_router_inventory(env.client, routes)
                gateway = api.TemporalGateway(env.client, routes)
                app = api.create_app(routes, gateway, api.Auth(auth_config()))
                async with client(app) as c:
                    h = bearer("operator")
                    ack = await c.put(URL, json=body("cooldown", 0, duration_seconds=5 * 3600, reason="quota"), headers=h)
                    assert ack.status_code == 200 and ack.json()["revision"] == 1 and ack.json()["audit"] == "recorded"
                    listed = (await c.get("/v1/routes", headers=h)).json()
                    row = next(r for r in listed["routes"] if r["route"] == ARGON)
                    assert row["effective"]["eligible"] is False and row["effective"]["reason_code"] == "operator_cooldown"
                    assert row["operator"]["changed_by"] == "oscar" and row["worker"]["state"] in ("down", "unknown", "up", "stale")
                    # dispatch makes the same decision the panel displays
                    handle = env.client.get_workflow_handle(router.ROUTER_ID)
                    assert (await handle.execute_update("admit", {"route": ARGON}, result_type=dict))["admitted"] is False
                    events = (await c.get("/v1/routes/agy~a~gemini/events", headers=h)).json()["events"]
                    assert events[0]["actor"] == "oscar" and events[0]["to"]["mode"] == "cooldown"
                    conflict = await c.put(URL, json=body("available", 0, "cmd-api-000002"), headers=h)
                    assert conflict.status_code == 409 and conflict.json()["current_revision"] == 1
                    resumed = await c.put(URL, json=body("available", 1, "cmd-api-000003"), headers=h)
                    assert resumed.status_code == 200
                    assert (await handle.execute_update("admit", {"route": ARGON}, result_type=dict))["admitted"] is True
    asyncio.run(scenario())


def test_add_user_stores_only_a_hash_and_the_file_loads(tmp_path):
    path = tmp_path / "control-auth.json"
    token = api.add_user(path, "olga", "owner", "https://pac.example.org")
    second = api.add_user(path, "rita", "reader")
    text = path.read_text()
    assert token not in text and second not in text and api.token_hash(token) in text
    assert oct(path.stat().st_mode & 0o777) == "0o640"
    cfg = api.AuthConfig.load(path)
    assert [u["actor"] for u in cfg.users] == ["olga", "rita"] and cfg.allowed_origins == ("https://pac.example.org",)
    assert api.Auth(cfg)._user_for(token)["role"] == "owner" and api.Auth(cfg)._user_for("nope") is None
    with pytest.raises(ValueError):
        api.add_user(path, "olga", "owner")
    with pytest.raises(ValueError):
        api.add_user(path, "x", "root")
