"""Operator control of routes: pause, cool down, resume. Pure policy, no Temporal.

A route has two independent kinds of state:

  provider health  what the CLI's provider told us (quota, login, errors, usage). Written only
                   by attempt reports (pac.router.apply_report).
  operator control what a person decided (this module). Written only by an acknowledged
                   command, never by a provider report.

A route may receive new work only when it is configured, the operator has not paused it or
cooled it (unexpired), and the provider is not cooling it. The Router workflow keeps the
state and applies commands; the activities and the API compute the same `effective` view
from it, so what the panel shows is what dispatch decides.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

MODES = ("available", "cooldown", "paused")
MAX_REASON = 500
MAX_ACTOR = 128
MAX_COOLDOWN_SECONDS = 30 * 24 * 3600
MIN_COOLDOWN_SECONDS = 60
COMMAND_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,63}$")
ROUTE = re.compile(r"^[a-z0-9-]+/[a-z0-9-]+/[a-z0-9-]+$")
# Command deduplication: a command id is remembered this long, and at most this many are.
DEDUP_TTL = timedelta(days=7)
DEDUP_MAX = 1000
MAX_INVENTORY = 256
# Pollers long-poll for ~60 s: a poller seen within this window counts as present.
WORKER_FRESH_SECONDS = 120
OUTBOX_MAX = 200


class CommandError(Exception):
    """A rejected command. `code` is stable and machine-readable; the API maps it to a status."""

    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details


@dataclass
class OperatorControl:
    mode: str = "available"      # available | cooldown | paused
    until: str = ""              # ISO 8601 UTC; set only for cooldown
    reason: str = ""
    changed_by: str = ""
    changed_at: str = ""
    revision: int = 0            # 0 = never touched by an operator
    command_id: str = ""


@dataclass
class RouteCommand:
    """Set one route's operator availability. `actor` comes from the backend's authentication."""

    command_id: str
    route: str
    mode: str
    expected_revision: int
    actor: str
    reason: str = ""
    duration_seconds: int | None = None
    until: str = ""              # alternative to duration_seconds for a cooldown: tz-aware ISO 8601


def route_id(route: str) -> str:
    """Path-safe identifier of a route: its slashes become '~' (never part of a route name)."""
    return route.replace("/", "~")


def route_from_id(rid: str) -> str:
    route = rid.replace("~", "/")
    if "/" in rid or not ROUTE.match(route):
        raise CommandError("bad_route_id", "not a route identifier")
    return route


def parse_utc(value: str) -> datetime:
    """A timezone-aware ISO 8601 timestamp as UTC. Raises CommandError for anything else."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00") if value.endswith("Z") else value)
    except (ValueError, AttributeError):
        raise CommandError("bad_timestamp", "until must be an ISO 8601 timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CommandError("bad_timestamp", "until must carry a timezone (e.g. 2026-11-15T20:00:00Z)")
    return parsed.astimezone(timezone.utc)


def _text_ok(text: str) -> bool:
    return all(ch in "\n\t" or ord(ch) >= 32 for ch in text)


def digest(cmd: RouteCommand) -> str:
    """Identity of a command's content, to tell a retry from a reused id."""
    body = {"route": cmd.route, "mode": cmd.mode, "d": cmd.duration_seconds, "u": cmd.until,
            "r": cmd.reason, "e": cmd.expected_revision}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:32]


def control_of(controls: dict, route: str) -> OperatorControl:
    return controls.get(route) or OperatorControl()


def active_mode(control: OperatorControl | None, now: datetime) -> str:
    """'paused', 'cooldown' (unexpired) or 'available'. An expired cooldown no longer blocks."""
    if not control:
        return "available"
    if control.mode == "paused":
        return "paused"
    if control.mode == "cooldown" and control.until and parse_utc(control.until) > now:
        return "cooldown"
    return "available"


def validate(state, cmd: RouteCommand, now: datetime):
    """Check a command against the router's state without changing it. Returns the stored
    result for a duplicate command id, else None. Raises CommandError. Pure and deterministic:
    it is the update validator and is re-run, with no await in between, by the handler."""
    if not isinstance(cmd.command_id, str) or not COMMAND_ID.match(cmd.command_id):
        raise CommandError("bad_command_id", "command_id must be 8-64 characters of [A-Za-z0-9._-]")
    if not isinstance(cmd.actor, str) or not cmd.actor.strip() or len(cmd.actor) > MAX_ACTOR or not _text_ok(cmd.actor):
        raise CommandError("bad_actor", "the command carries no authenticated actor")
    prior = state.commands.get(cmd.command_id)
    if prior is not None:
        if prior["digest"] != digest(cmd):
            raise CommandError("command_id_reused", "this command_id was used for a different command")
        return prior["result"]
    if not isinstance(cmd.route, str) or not ROUTE.match(cmd.route):
        raise CommandError("unknown_route", "not a route name")
    if state.inventory is None:
        raise CommandError("inventory_unsynced",
                           "the router has not been told which routes are configured yet; restart the control worker")
    if cmd.route not in state.inventory:
        raise CommandError("unknown_route", f"{cmd.route} is not a configured route")
    if cmd.mode not in MODES:
        raise CommandError("bad_mode", f"mode must be one of {', '.join(MODES)}")
    if not isinstance(cmd.reason, str) or len(cmd.reason) > MAX_REASON or not _text_ok(cmd.reason):
        raise CommandError("bad_reason", f"reason must be text of at most {MAX_REASON} characters")
    if cmd.mode == "cooldown":
        if (cmd.duration_seconds is None) == (not cmd.until):
            raise CommandError("bad_duration", "a cooldown needs exactly one of duration_seconds or until")
        if cmd.duration_seconds is not None:
            if (isinstance(cmd.duration_seconds, bool) or not isinstance(cmd.duration_seconds, int)
                    or not MIN_COOLDOWN_SECONDS <= cmd.duration_seconds <= MAX_COOLDOWN_SECONDS):
                raise CommandError("bad_duration", f"duration must be {MIN_COOLDOWN_SECONDS}..{MAX_COOLDOWN_SECONDS} seconds")
            until = now + timedelta(seconds=cmd.duration_seconds)
        else:
            until = parse_utc(cmd.until)
            if until <= now + timedelta(seconds=MIN_COOLDOWN_SECONDS - 1):
                raise CommandError("bad_timestamp", "until must be at least a minute in the future")
            if until > now + timedelta(seconds=MAX_COOLDOWN_SECONDS):
                raise CommandError("bad_duration", f"a cooldown lasts at most {MAX_COOLDOWN_SECONDS // 86400} days")
    elif cmd.duration_seconds is not None or cmd.until:
        raise CommandError("bad_duration", f"{cmd.mode} takes no duration or until")
    if isinstance(cmd.expected_revision, bool) or not isinstance(cmd.expected_revision, int) or cmd.expected_revision < 0:
        raise CommandError("bad_revision", "expected_revision must be a non-negative integer")
    current = control_of(state.controls, cmd.route).revision
    if cmd.expected_revision != current:
        raise CommandError("revision_conflict", "the route changed since it was read", current_revision=current)
    return None


def apply_command(state, cmd: RouteCommand, now: datetime) -> dict:
    """Validate and apply. Returns {'result': ack, 'event': audit event, 'duplicate': bool}.
    A duplicate command id returns the first ack and changes nothing."""
    prior = validate(state, cmd, now)
    if prior is not None:
        return {"result": {**prior, "duplicate": True}, "event": None, "duplicate": True}
    before = control_of(state.controls, cmd.route)
    until = ""
    if cmd.mode == "cooldown":
        until = (now + timedelta(seconds=cmd.duration_seconds)
                 if cmd.duration_seconds is not None else parse_utc(cmd.until)).isoformat()
    after = OperatorControl(mode=cmd.mode, until=until, reason=cmd.reason.strip(), changed_by=cmd.actor.strip(),
                            changed_at=now.isoformat(), revision=before.revision + 1, command_id=cmd.command_id)
    state.controls[cmd.route] = after
    state.audit_seq += 1
    state.events += 1
    result = {"ok": True, "duplicate": False, "command_id": cmd.command_id, "route": cmd.route,
              "mode": after.mode, "until": after.until, "reason": after.reason, "changed_by": after.changed_by,
              "changed_at": after.changed_at, "revision": after.revision, "audit_seq": state.audit_seq}
    state.commands[cmd.command_id] = {"digest": digest(cmd), "at": now.isoformat(), "result": result}
    prune_commands(state, now)
    event = {"seq": state.audit_seq, "at": now.isoformat(), "route": cmd.route, "command_id": cmd.command_id,
             "actor": after.changed_by, "kind": "set_availability", "reason": after.reason,
             "from": {"mode": before.mode, "until": before.until, "revision": before.revision},
             "to": {"mode": after.mode, "until": after.until, "revision": after.revision}}
    return {"result": result, "event": event, "duplicate": False}


def prune_commands(state, now: datetime) -> None:
    """Bound the deduplication memory: drop ids older than DEDUP_TTL, then the oldest beyond DEDUP_MAX."""
    cutoff = (now - DEDUP_TTL).isoformat()
    for cid in [c for c, r in state.commands.items() if r["at"] < cutoff]:
        del state.commands[cid]
    excess = len(state.commands) - DEDUP_MAX
    if excess > 0:
        for cid in sorted(state.commands, key=lambda c: state.commands[c]["at"])[:excess]:
            del state.commands[cid]


def set_inventory(state, routes: dict, now: datetime) -> dict:
    """Record which routes the configuration defines: {route: {models, cap, cli, account}}."""
    if not isinstance(routes, dict) or len(routes) > MAX_INVENTORY:
        raise CommandError("bad_inventory", "inventory must be a mapping of at most %d routes" % MAX_INVENTORY)
    clean = {}
    for name, spec in routes.items():
        if not ROUTE.match(str(name)) or not isinstance(spec, dict):
            raise CommandError("bad_inventory", f"bad route in inventory: {name!r}")
        clean[name] = {"models": [str(m) for m in spec.get("models", [])][:32], "cap": int(spec.get("cap", 1)),
                       "cli": str(spec.get("cli", "")), "account": str(spec.get("account", ""))}
    state.inventory = clean
    state.inventory_at = now.isoformat()
    state.events += 1
    return {"routes": len(clean), "historical": sorted((set(state.routes) | set(state.controls)) - set(clean))}


def admit(state, route: str, now: datetime) -> dict:
    """The final check before an agent starts its CLI. Denies a route that is not configured or
    that the operator has paused or cooled; provider cooldowns do not deny (an attempt already
    chosen, or moved on purpose, is not stopped by a provider report). Pure."""
    if state.inventory is None:   # a router that was recreated or never synced knows no controls: deny
        return {"admitted": False, "code": "inventory_unsynced", "until": None,
                "reason": "the router has not been told the configured routes yet"}
    if route not in state.inventory:
        return {"admitted": False, "code": "not_configured", "reason": f"{route} is not a configured route", "until": None}
    control = control_of(state.controls, route)
    mode = active_mode(control, now)
    if mode == "paused":
        return {"admitted": False, "code": "operator_paused", "until": None,
                "reason": _operator_text("paused", control)}
    if mode == "cooldown":
        return {"admitted": False, "code": "operator_cooldown", "until": control.until,
                "reason": _operator_text("cooling down", control)}
    return {"admitted": True, "code": "admitted", "reason": "", "until": None}


def _operator_text(what: str, control: OperatorControl) -> str:
    text = f"operator {what}"
    if control.changed_by:
        text += f" ({control.changed_by})"
    if control.reason:
        text += f": {control.reason}"
    return text


# ---- the effective view --------------------------------------------------------------------
def provider_view(health, now: datetime) -> dict:
    """What the provider reports, and nothing the operator did. 'unknown' means no report has
    verified the route; it is never shown as healthy."""
    if health is None or not (health.last_status or health.cooling_until):
        return {"state": "unknown", "verified": False, "last_status": "", "last_seen": "", "cooling_until": "",
                "cooling": False, "reason": "", "failures": 0, "used_percent": None, "weekly": False}
    cooling = bool(health.cooling_until) and parse_utc(health.cooling_until) > now
    status = health.last_status
    if cooling:
        state = "login_needed" if status == "login" else "cooling"
    elif status in ("ok", "max_turns"):
        state = "ok"
    elif status in ("cleared", "", "operator_enabled"):   # operator_enabled: written by the old manual workaround
        state = "unknown"
    else:
        state = "degraded"   # the last report failed and its cooldown has ended: not verified since
    return {"state": state, "verified": state == "ok", "last_status": status, "last_seen": health.last_seen,
            "cooling_until": health.cooling_until if cooling else "", "cooling": cooling, "reason": health.reason,
            "failures": health.failures, "used_percent": health.used_percent, "weekly": health.weekly}


def effective(route: str, configured: bool | None, control: OperatorControl | None, health, now: datetime) -> dict:
    """May this route receive new work now, and why not. `configured` is None while the router
    has no inventory (treated as configured, flagged unknown by the caller)."""
    control = control or OperatorControl()
    blockers = []
    if configured is False:
        blockers.append({"code": "not_configured", "until": None,
                         "reason": "not in the current configuration (historical state only)"})
    mode = active_mode(control, now)
    if mode == "paused":
        blockers.append({"code": "operator_paused", "until": None, "reason": _operator_text("paused", control)})
    elif mode == "cooldown":
        blockers.append({"code": "operator_cooldown", "until": control.until,
                         "reason": _operator_text("cooling down", control)})
    provider = provider_view(health, now)
    if provider["cooling"]:
        blockers.append({"code": "provider_cooldown", "until": provider["cooling_until"],
                         "reason": f"provider: {provider['reason'] or provider['last_status']}"})
    eligible = not blockers
    open_at, indefinite = None, False
    if blockers:
        ends = [b["until"] for b in blockers]
        indefinite = any(e is None for e in ends)
        if not indefinite:
            open_at = max(ends, key=parse_utc)
    return {"eligible": eligible,
            "reason_code": blockers[0]["code"] if blockers else "available",
            "reason": blockers[0]["reason"] if blockers else "eligible for new assignments",
            "blockers": blockers, "open_at": open_at, "indefinite": indefinite, "provider": provider,
            "operator_active": mode}


def gate(candidates: list[str], snapshot: dict, now: datetime) -> dict:
    """Which of a role's candidate routes may start now, in the order to try them, and for
    the rest when one might open. `snapshot` is the Router's `route_state` query result.

    Returns {open, blocked: {route: {code, reason, until}}, wait_seconds, indefinite,
    operator_held, reason}. wait_seconds is the time to the earliest route that will open on
    its own (an operator pause and an absent route never do). Routes not in the configuration
    are listed as blocked and never counted as something to wait for."""
    from pac.router import RouteHealth

    health = {k: RouteHealth(**v) for k, v in (snapshot.get("health") or {}).items()}
    controls = {k: OperatorControl(**v) for k, v in (snapshot.get("controls") or {}).items()}
    inventory = snapshot.get("inventory")
    open_routes, blocked = [], {}
    for route in candidates:
        eff = effective(route, None if inventory is None else route in inventory, controls.get(route),
                        health.get(route), now)
        if eff["eligible"]:
            open_routes.append(route)
        else:
            first = eff["blockers"][0]
            blocked[route] = {"code": first["code"], "reason": first["reason"], "until": eff["open_at"],
                              "indefinite": eff["indefinite"], "operator": eff["operator_active"] != "available",
                              "codes": [b["code"] for b in eff["blockers"]]}
    open_routes.sort(key=lambda r: ((health.get(r) or RouteHealth()).used_percent or 0.0))
    waitable = {r: b for r, b in blocked.items() if "not_configured" not in b["codes"]}
    finite = [parse_utc(b["until"]) for b in waitable.values() if b["until"]]
    wait_seconds = max(1, int((min(finite) - now).total_seconds()) + 1) if finite else None
    indefinite = bool(waitable) and wait_seconds is None
    reasons = [f"{r}: {b['reason']}" for r, b in blocked.items()]
    return {"open": open_routes, "blocked": blocked, "wait_seconds": wait_seconds, "indefinite": indefinite,
            "operator_held": any(b["operator"] for b in waitable.values()),
            "nothing_configured": bool(candidates) and not waitable and not open_routes,
            "reason": "; ".join(reasons)[:600]}


def build_view(snapshot: dict, now: datetime, workers: dict | None = None) -> dict:
    """The control panel's data: every configured route (used or not), then historical routes.
    `workers` maps route -> {'available': bool|None, 'observed_at': iso|None, 'error': str}."""
    from pac.router import RouteHealth

    health = {k: RouteHealth(**v) for k, v in (snapshot.get("health") or {}).items()}
    controls = {k: OperatorControl(**v) for k, v in (snapshot.get("controls") or {}).items()}
    inventory = snapshot.get("inventory")
    workers = workers or {}
    rows = []
    for route, spec in sorted((inventory or {}).items()):
        rows.append(_row(route, spec, True, controls.get(route), health.get(route), workers.get(route), now))
    historical = [_row(route, None, False, controls.get(route), health.get(route), None, now)
                  for route in sorted((set(health) | set(controls)) - set(inventory or {}))]
    return {"now": now.isoformat(), "inventory_synced": inventory is not None,
            "inventory_at": snapshot.get("inventory_at", ""), "routes": rows, "historical": historical}


def _row(route, spec, configured, control, health, worker, now) -> dict:
    eff = effective(route, configured, control, health, now)
    control = control or OperatorControl()
    if worker is None:
        worker_view = {"state": "unknown", "observed_at": None, "stale": None, "active_attempts": None,
                       "active_attempts_note": "not tracked by the router"}
    else:
        observed = worker.get("observed_at")
        stale = None
        if observed:
            stale = (now - parse_utc(observed)).total_seconds() > WORKER_FRESH_SECONDS
        state = "unknown" if worker.get("available") is None else (
            "stale" if stale else ("up" if worker["available"] else "down"))
        worker_view = {"state": state, "observed_at": observed, "stale": stale, "active_attempts": None,
                       "active_attempts_note": "not tracked by the router", "error": worker.get("error", "")}
    return {"route": route, "route_id": route_id(route), "configured": configured,
            "models": (spec or {}).get("models", []), "cap": (spec or {}).get("cap"),
            "operator": {**asdict(control), "active": eff["operator_active"]},
            "provider": eff["provider"],
            "effective": {k: eff[k] for k in ("eligible", "reason_code", "reason", "blockers", "open_at", "indefinite")},
            "worker": worker_view}
