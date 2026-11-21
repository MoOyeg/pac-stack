"""Durable history of operator route actions, outside the Router workflow's state.

One JSON object per line under <state_dir>/route-audit/. The control worker appends (the
Router workflow asks it to, through the route_audit_append activity); the control API reads.
Appends are idempotent on `seq` (the router's own counter), so an activity retry or a
re-flushed outbox never writes an event twice. The file rotates at ROTATE_BYTES; rotated files
are kept and read, so the history is not truncated.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

ROTATE_BYTES = 8 * 1024 * 1024
MAX_PAGE = 200


def _dir(state_dir) -> Path:
    return Path(state_dir) / "route-audit"


def _files(state_dir) -> list[Path]:
    """Oldest first: events.1.jsonl, events.2.jsonl, ..., events.jsonl."""
    d = _dir(state_dir)
    rotated = sorted((p for p in d.glob("events.*.jsonl")), key=lambda p: int(p.name.split(".")[1]))
    live = d / "events.jsonl"
    return rotated + ([live] if live.exists() else [])


def last_seq(state_dir) -> int:
    for path in reversed(_files(state_dir)):
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 8192))
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        for ln in reversed(lines):
            try:
                return int(json.loads(ln)["seq"])
            except (ValueError, KeyError):
                continue
    return 0


def append(state_dir, event: dict) -> bool:
    """Append one event; False when its seq is already there (a retry)."""
    d = _dir(state_dir)
    d.mkdir(parents=True, exist_ok=True)
    lock = d / ".lock"
    with open(lock, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if int(event["seq"]) <= last_seq(state_dir):
            return False
        live = d / "events.jsonl"
        if live.exists() and live.stat().st_size >= ROTATE_BYTES:
            n = max([int(p.name.split(".")[1]) for p in d.glob("events.*.jsonl")] + [0]) + 1
            live.rename(d / f"events.{n}.jsonl")
        with open(live, "a") as f:
            f.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return True


def read_page(state_dir, route: str, before: int | None = None, limit: int = 50) -> dict:
    """Newest first. `before` is a seq cursor: events with a smaller seq. Returns
    {events, next_before}; next_before is None on the last page."""
    limit = max(1, min(int(limit), MAX_PAGE))
    out, more = [], False
    for path in reversed(_files(state_dir)):
        with open(path) as f:
            events = []
            for ln in f:
                try:
                    ev = json.loads(ln)
                except ValueError:
                    continue
                if ev.get("route") == route and (before is None or ev["seq"] < before):
                    events.append(ev)
        for ev in reversed(events):
            if len(out) == limit:
                more = True
                break
            out.append(ev)
        if more:
            break
    return {"events": out, "next_before": out[-1]["seq"] if more and out else None}
