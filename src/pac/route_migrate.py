"""Migration of live router state to operator controls. Read-only unless `apply` is run.

  python -m pac.route_migrate snapshot --routes /etc/pac/routes.yaml --out before.json
  python -m pac.route_migrate plan     --routes ... --convert claude/a/standard --convert codex/a/default
  python -m pac.route_migrate apply    --routes ... --convert ... --actor migration:<you>
  python -m pac.route_migrate verify   --routes ... --convert ... --snapshot before.json
  python -m pac.route_migrate reconcile --live /etc/pac/routes.yaml --source routes.yaml

What it changes, exactly: `apply` sends one `set_availability` command (an operator cooldown
ending when the old cooldown ends) per route named with --convert whose provider cooldown has
not expired. Nothing else: it never edits routes.yaml or any file, never rewrites or removes
provider reports, never touches routes that were not named, and never sends `clear` unless
--clear-provider-cooldown is given (which resets that route's provider counters; off by default).
Re-running `apply` is safe: command ids are derived from the route and expiry.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from pac import route_control as rc
from pac.config import Routes, load_routes

SUGGEST = re.compile(r"(?i)manual|operator|requested|cooldown set by")


def plan(health: dict, routes: Routes, convert: list[str], now: datetime) -> dict:
    """What `apply` would do, from the router's `health` query and the live configuration."""
    items, skipped, suggested = [], [], []
    for route in convert:
        h = health.get(route)
        if route not in routes.pools:
            skipped.append({"route": route, "why": "not a configured route in this routes.yaml"})
        elif not h or not h.get("cooling_until"):
            skipped.append({"route": route, "why": "no provider cooldown recorded"})
        elif rc.parse_utc(h["cooling_until"]) <= now:
            skipped.append({"route": route, "why": f"cooldown already ended {h['cooling_until']}"})
        else:
            items.append({"route": route, "until": h["cooling_until"], "was_status": h.get("last_status", ""),
                          "was_reason": h.get("reason", ""), "failures_before": h.get("failures", 0),
                          "command_id": command_id(route, h["cooling_until"]),
                          "reason": ("migrated from a manual cooldown recorded as a provider failure: "
                                     + (h.get("reason") or h.get("last_status", "")))[:rc.MAX_REASON]})
    for route, h in sorted(health.items()):
        if (route not in convert and h.get("last_status") == "tool_unavailable" and h.get("cooling_until")
                and rc.parse_utc(h["cooling_until"]) > now and SUGGEST.search(h.get("reason", ""))):
            suggested.append({"route": route, "reason": h.get("reason", ""), "until": h["cooling_until"]})
    historical = sorted(set(health) - set(routes.pools))
    return {"convert": items, "skipped": skipped, "suggested_not_converted": suggested,
            "historical_kept_as_state": historical}


def command_id(route: str, until: str) -> str:
    return "migrate-" + hashlib.sha256(f"{route}|{until}".encode()).hexdigest()[:24]


def reconcile(live: Routes, source: Routes) -> dict:
    """How the source tree's routes.yaml differs from the live one. Read-only: the operator
    decides each difference; nothing is overwritten."""
    out = {"only_live": sorted(set(live.pools) - set(source.pools)),
           "only_source": sorted(set(source.pools) - set(live.pools)), "differs": {}}
    for route in sorted(set(live.pools) & set(source.pools)):
        a, b = live.pools[route], source.pools[route]
        if (a.cap, a.models) != (b.cap, b.models):
            out["differs"][route] = {"live": {"cap": a.cap, "models": list(a.models)},
                                     "source": {"cap": b.cap, "models": list(b.models)}}
    return out


async def _client(routes: Routes):
    from temporalio.client import Client

    return await Client.connect(routes.temporal_address, namespace=routes.namespace)


async def _snapshot(routes: Routes) -> tuple[dict, dict | None]:
    handle = (await _client(routes)).get_workflow_handle("pac-router")
    health = await handle.query("health")
    try:
        state = await handle.query("route_state")
    except Exception:  # noqa: BLE001 - the router still runs the old code
        state = None
    return health, state


async def apply_plan(client, items: list[dict], actor: str, clear: bool = False) -> list[dict]:
    handle = client.get_workflow_handle("pac-router")
    results = []
    for item in items:
        state = await handle.query("route_state")
        current = state["controls"].get(item["route"], {})
        if current.get("command_id") == item["command_id"]:   # an earlier run already did this one
            results.append({"ok": True, "duplicate": True, "route": item["route"], "revision": current["revision"],
                            "command_id": item["command_id"], "mode": current["mode"], "until": current["until"]})
            continue
        rev = current.get("revision", 0)
        cmd = rc.RouteCommand(command_id=item["command_id"], route=item["route"], mode="cooldown",
                              expected_revision=rev, actor=actor, reason=item["reason"], until=item["until"])
        ack = await handle.execute_update("set_availability", cmd, result_type=dict)
        results.append(ack)
        if clear:
            await handle.signal("clear", item["route"])
    return results


async def _apply_live(routes, items, actor, clear):
    return await apply_plan(await _client(routes), items, actor, clear)


def verify(state: dict, before_health: dict, routes: Routes, converted: list[dict], now: datetime) -> list[str]:
    """Problems found (empty = verified). Compares the router's state with the snapshot."""
    problems = []
    inventory = state.get("inventory") or {}
    for route, pool in routes.pools.items():
        if route not in inventory:
            problems.append(f"{route} is configured but not in the router's inventory (restart the control worker)")
        elif inventory[route]["cap"] != pool.cap:
            problems.append(f"{route}: router cap {inventory[route]['cap']} != configured {pool.cap}")
    for item in converted:
        control = state["controls"].get(item["route"])
        if not control or control["mode"] != "cooldown" or control["until"] != rc.parse_utc(item["until"]).isoformat():
            problems.append(f"{item['route']}: operator cooldown missing or ends at a different time")
    names = {i["route"] for i in converted}
    for route, old in before_health.items():
        new = state["health"].get(route)
        if new is None:
            problems.append(f"{route}: provider history disappeared")
        elif route not in names and new != old and new.get("last_seen") == old.get("last_seen"):
            problems.append(f"{route}: provider state changed although it was not migrated")
        elif route in names and new.get("last_seen") != old.get("last_seen"):
            pass  # a real attempt reported meanwhile: legitimate
    for route in sorted(set(state["health"]) - set(routes.pools)):
        eff = rc.effective(route, False, None, None, now)
        if eff["eligible"]:
            problems.append(f"{route}: historical route is eligible for work")
    return problems


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["snapshot", "plan", "apply", "verify", "reconcile"])
    p.add_argument("--routes", help="the live routes.yaml")
    p.add_argument("--convert", action="append", default=[], help="route whose provider cooldown was set by hand")
    p.add_argument("--out")
    p.add_argument("--snapshot")
    p.add_argument("--actor", default="")
    p.add_argument("--clear-provider-cooldown", action="store_true")
    p.add_argument("--live")
    p.add_argument("--source")
    a = p.parse_args(argv)
    now = datetime.now(timezone.utc)
    if a.command == "reconcile":
        print(json.dumps(reconcile(load_routes(a.live), load_routes(a.source)), indent=1))
        return 0
    routes = load_routes(a.routes)
    health, state = asyncio.run(_snapshot(routes))
    if a.command == "snapshot":
        Path(a.out).write_text(json.dumps({"taken_at": now.isoformat(), "health": health, "route_state": state}, indent=1))
        print(f"wrote {a.out}: {len(health)} routes of provider history")
        return 0
    doc = plan(health, routes, a.convert, now)
    if a.command == "plan":
        print(json.dumps(doc, indent=1))
        return 0
    if a.command == "apply":
        if state is None or state.get("inventory") is None:
            print("refusing: the router does not run the new code or has no inventory yet; deploy and restart "
                  "the control worker first", file=sys.stderr)
            return 2
        if not a.actor.strip():
            print("refusing: --actor is required (it is recorded in the audit log)", file=sys.stderr)
            return 2
        print(json.dumps(asyncio.run(_apply_live(routes, doc["convert"], a.actor, a.clear_provider_cooldown)), indent=1))
        return 0
    before = json.loads(Path(a.snapshot).read_text())["health"]
    # The converted routes and their expiry come from the snapshot taken before `apply`.
    problems = verify(state or {"controls": {}, "health": health, "inventory": {}}, before, routes,
                      plan(before, routes, a.convert, now)["convert"], now)
    print("\n".join(problems) or "verified: operator cooldowns match, provider history intact, caps and inventory agree")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
