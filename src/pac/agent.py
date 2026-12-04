"""pac-agent: one interface over the agent CLIs.

run(cli, model, prompt, workdir, ...) → a classified result: ok | quota | login |
max_turns | model_unavailable | tool_unavailable | error, with the agent's final reply,
usage where the CLI reports it, and the reset time when a limit message gives one. The
patterns come from the CLIs' real output; the attempt's model decides which pool a quota
failure cools.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

# Ordered; first match wins. Numeric HTTP codes count only in HTTP context.
DIAGNOSTICS = (
    ("tool_unavailable", (r"code-mode host", r"codex-code-mode-host", r"code mode is unavailable")),
    ("model_unavailable", (
        r"model_not_found", r"unrecognized_model", r"issue with the selected model",
        r"invalid model selection", r"not recognized as a known model", r"model is not supported",
        r"model .{0,80} does not exist",
    )),
    ("login", (
        r"(http|status|code)\W{0,3}401\b", r"\b401 unauthorized", r"unauthorized",
        r"not logged in", r"login required", r"please run /login",
    )),
    ("max_turns", (r'"subtype"\s*:\s*"error_max_turns"', r'"terminal_reason"\s*:\s*"max_turns"')),
    ("quota", (
        r"usage limit", r"rate.?limit", r"(http|status|code)\W{0,3}429\b", r"too many requests",
        r"resource_exhausted", r"quota", r"hit your limit", r"out of (?:credits|capacity)",
    )),
)
RESET_AT = re.compile(r"resets?\s+(?:at\s+|in\s+)?([0-9]{1,2}(?::[0-9]{2})?\s*(?:am|pm)?)", re.I)
RESET_IN = re.compile(r"(?:resets?|retry|try again)\s+(?:in|after)\s+(\d+)\s*(second|minute|hour|s|m|h)", re.I)
REPORT_LIMIT = 60_000


@dataclass
class Budget:
    """What one attempt may use, enforced while it runs. scratch: the paths it owns (its checkout
    and its TMPDIR), summed at most every `every` seconds; floor_path/floor_bytes: the free space
    the host keeps whatever the attempt does; marker: the value of PAC_ATTEMPT in the attempt's
    environment, which finds its processes, also the ones it left running in the background."""
    scratch: list[str]
    max_bytes: int
    floor_path: str
    floor_bytes: int
    marker: str
    every: float = 300.0


def scratch_bytes(paths: list[str], timeout: int = 120) -> int | None:
    """Bytes under `paths` (one filesystem each), or None when du could not tell in time."""
    existing = [p for p in paths if os.path.exists(p)]
    if not existing:
        return 0
    try:
        out = subprocess.run(["du", "-sxb", "--", *existing], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    return sum(int(line.split()[0]) for line in out.stdout.splitlines() if line.split() and line.split()[0].isdigit())


def over_budget(budget: Budget, last_du: float, now: float) -> tuple[str, float]:
    """("why", time of this du) when the attempt must stop, else ("", last du time)."""
    st = os.statvfs(budget.floor_path)
    free = st.f_bavail * st.f_frsize
    if free < budget.floor_bytes:
        return (f"free space on {budget.floor_path} fell to {free / 2**30:.1f} GiB, below the "
                f"{budget.floor_bytes / 2**30:.0f} GiB floor"), last_du
    if now - last_du < budget.every:
        return "", last_du
    used = scratch_bytes(budget.scratch)
    if used is not None and used > budget.max_bytes:
        return (f"the attempt's scratch ({', '.join(budget.scratch)}) reached {used / 2**30:.1f} GiB, over its "
                f"{budget.max_bytes / 2**30:.0f} GiB budget"), now
    return "", now


def marked_pids(marker: str) -> list[int]:
    """This user's processes whose environment carries PAC_ATTEMPT=<marker>."""
    want = f"PAC_ATTEMPT={marker}".encode()
    me, out = os.getuid(), []
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            if os.stat(f"/proc/{entry}").st_uid != me:
                continue
            with open(f"/proc/{entry}/environ", "rb") as f:
                if want in f.read().split(b"\0"):
                    out.append(int(entry))
        except OSError:
            continue
    return out


def kill_marked(marker: str) -> int:
    """End every process of the attempt that is still alive (TERM, then KILL). Returns how many."""
    pids = marked_pids(marker)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        if sig == signal.SIGTERM and pids:
            time.sleep(5)
            pids = marked_pids(marker)
    return len(pids)


@dataclass
class Result:
    status: str  # ok | quota | login | max_turns | model_unavailable | tool_unavailable | budget | error
    message: str = ""  # the agent's final reply
    detail: str = ""  # why, for failures
    returncode: int = 0
    seconds: float = 0.0
    usage: dict = field(default_factory=dict)
    reset_in_seconds: int | None = None


def argv(cli: str, model: str, prompt: str, workdir: str, timeout: int, *, read_only: bool,
         max_turns: int) -> list[str]:
    """The CLI command, non-privileged tier. read_only: a reviewer (Codex's read-only sandbox
    enforces the role; Claude and agy are told in the prompt)."""
    if cli == "codex":
        return ["codex", "-a", "never", "-c", 'forced_login_method="chatgpt"', "exec",
                "--ignore-user-config", "--model", model,
                "--sandbox", "read-only" if read_only else "workspace-write",
                "--skip-git-repo-check", "--ephemeral", "--json", "-C", workdir, prompt]
    if cli == "claude":
        return ["claude", "-p", prompt, "--model", model, "--output-format", "json",
                "--max-turns", str(max_turns), "--no-session-persistence",
                "--dangerously-skip-permissions", "--strict-mcp-config", "--mcp-config",
                '{"mcpServers":{}}', "--setting-sources", "", "--settings",
                '{"disableAllHooks":true}', "--disable-slash-commands"]
    if cli == "agy":
        return ["agy", "-p", prompt, "--model", model, "--dangerously-skip-permissions",
                "--disable-slash-commands", "--output-format", "json", "--print-timeout", f"{timeout}s"]
    raise ValueError(f"unknown cli {cli!r}")


def final_message(cli: str, stdout: str) -> str | None:
    """The agent's final reply, from each CLI's machine-readable output."""
    text = None
    try:
        if cli == "codex":
            for line in stdout.splitlines():
                if '"item.completed"' in line:
                    item = json.loads(line).get("item", {})
                    if item.get("type") == "agent_message":
                        text = item.get("text")
        elif cli == "claude":
            text = json.loads(stdout).get("result")
        else:
            text = json.loads(stdout).get("response")
    except (ValueError, AttributeError):
        return None
    return text[-REPORT_LIMIT:] if isinstance(text, str) else None


def usage_of(cli: str, stdout: str) -> dict:
    """Tokens where the CLI reports them: Claude's modelUsage; Codex's token counts."""
    try:
        if cli == "claude":
            data = json.loads(stdout)
            out = {}
            for model, u in (data.get("modelUsage") or {}).items():
                out[model] = {k: u.get(k) for k in ("inputTokens", "outputTokens",
                                                     "cacheReadInputTokens", "cacheCreationInputTokens")}
            if data.get("total_cost_usd") is not None:
                out["total_cost_usd"] = data["total_cost_usd"]
            return out
        if cli == "codex":
            last = {}
            for line in stdout.splitlines():
                if '"token_count"' in line or '"rate_limits"' in line:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    for key in ("token_count", "rate_limits", "usage"):
                        if key in ev:
                            last[key] = ev[key]
            return last
    except (ValueError, AttributeError):
        pass
    return {}


def reported_error(cli: str, stdout: str) -> bool:
    """The CLI's own machine-readable verdict that the turn failed."""
    try:
        if cli == "claude":
            return bool(json.loads(stdout).get("is_error"))
        if cli == "codex":
            completed = any('"turn.completed"' in line for line in stdout.splitlines())
            return not completed
        if cli == "agy":
            return bool(json.loads(stdout).get("error"))
    except (ValueError, AttributeError):
        return True
    return False


def classify(stdout: str, stderr: str, returncode: int, timed_out: bool, clean: bool) -> tuple[str, str]:
    """(status, detail). clean: exit 0, a final reply, and no error reported by the CLI
    itself; that is ok whatever the reply says (a review may well discuss rate limits).
    Otherwise the first matching diagnostic, else error."""
    if timed_out:
        return "error", "timed out"
    if clean:
        return "ok", ""
    text = (stderr or "") + "\n" + (stdout or "")[-20_000:]
    low = text.lower()
    for status, patterns in DIAGNOSTICS:
        for pattern in patterns:
            match = re.search(pattern, low)
            if match:
                start = max(match.start() - 80, 0)
                return status, " ".join(text[start:match.end() + 120].split())
    if returncode != 0:
        return "error", f"exit {returncode}: " + " ".join((stderr or stdout or "")[-300:].split())
    return "error", "the CLI reported an error or gave no final reply"


def reset_seconds(text: str, now: datetime | None = None) -> int | None:
    """Seconds until the limit resets, when the message says ('resets in 2 hours',
    'resets at 3pm'). None when it doesn't."""
    m = RESET_IN.search(text or "")
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()[0]
        return n * {"s": 1, "m": 60, "h": 3600}[unit]
    m = RESET_AT.search(text or "")
    if m:
        now = now or datetime.now(timezone.utc)
        raw = m.group(1).lower().replace(" ", "")
        hm, ampm = re.match(r"(\d{1,2}(?::\d{2})?)(am|pm)?", raw).groups()
        hour, _, minute = hm.partition(":")
        hour, minute = int(hour), int(minute or 0)
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            return None
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return int((target - now).total_seconds())
    return None


def run(cli: str, model: str, prompt: str, workdir: str, env: dict, timeout: int, *,
        read_only: bool, max_turns: int, log_path: str | None = None,
        heartbeat=None, heartbeat_every: float = 20.0, budget: Budget | None = None) -> Result:
    """Run one attempt. The CLI runs in its own process group with a scrubbed environment;
    `heartbeat(elapsed)` is called every `heartbeat_every` seconds and may raise to cancel.
    With a budget, the attempt is stopped (status "budget") when it goes over it, and whatever
    it started is ended when it finishes, however it finishes."""
    if budget is not None:
        env = {**env, "PAC_ATTEMPT": budget.marker}
    command = argv(cli, model, prompt, workdir, timeout, read_only=read_only, max_turns=max_turns)
    started = time.monotonic()
    proc = subprocess.Popen(
        command, cwd=workdir, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True, text=True,
    )
    timed_out, exceeded, last_du = False, "", started
    try:
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=heartbeat_every)
                break
            except subprocess.TimeoutExpired:
                elapsed = time.monotonic() - started
                if budget is not None and not exceeded:
                    exceeded, last_du = over_budget(budget, last_du, time.monotonic())
                if elapsed > timeout or exceeded:
                    timed_out = not exceeded
                    os.killpg(proc.pid, signal.SIGTERM)
                    try:
                        stdout, stderr = proc.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        stdout, stderr = proc.communicate()
                    break
                if heartbeat is not None:
                    heartbeat(elapsed)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if budget is not None:
            kill_marked(budget.marker)
        raise
    left = kill_marked(budget.marker) if budget is not None else 0
    return outcome(cli, command, stdout, stderr, proc.returncode, time.monotonic() - started,
                   timed_out=timed_out, exceeded=exceeded, left=left, log_path=log_path)


def log_text(command: list[str], stdout: str, stderr: str) -> str:
    """An attempt's log, as run_agent writes it next to the run (logs/<stage>.log)."""
    return f"$ {' '.join(command[:8])} …\n--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}\n"


def outcome(cli: str, command: list[str], stdout: str, stderr: str, returncode: int, seconds: float, *,
            timed_out: bool = False, exceeded: str = "", left: int = 0, log_path: str | None = None,
            note: str = "") -> Result:
    """The classified result of one finished attempt, however it ran: in this process (run)
    or in a container of its own (pac.attempt). Writes the attempt's log when log_path is set.
    note: the runtime's own words on why the CLI never ran (a container that could not start)."""
    if log_path:
        with open(log_path, "w") as log:
            log.write(log_text(command, stdout, stderr))
    message = final_message(cli, stdout) or ""
    clean = returncode == 0 and bool(message) and not reported_error(cli, stdout)
    status, detail = classify(stdout, stderr, returncode, timed_out, clean)
    if note:
        status, detail = "error", note
    if exceeded:
        status, detail = "budget", f"stopped by the coordinator: {exceeded}"
    if left:
        detail = (detail + "; " if detail else "") + f"ended {left} process(es) the attempt left running"
    return Result(status=status, message=message, detail=readable_detail(status, detail, message),
                  returncode=returncode, seconds=seconds, usage=usage_of(cli, stdout),
                  reset_in_seconds=quota_reset(status, message, stdout, stderr))


def readable_detail(status: str, detail: str, message: str) -> str:
    """For a no-work failure the CLI's own final reply ("You've hit your 5-hour limit · resets
    7:30pm (UTC)") says it best; the matched excerpt is a fragment of JSON."""
    if status in ("quota", "login", "model_unavailable", "tool_unavailable") and message.strip():
        return " ".join(message.split())[:300]
    return detail


def quota_reset(status: str, message: str, stdout: str, stderr: str) -> int | None:
    """When a quota resets, read from the whole output, the final reply first. Parsing only the
    excerpt cut "resets 7:30pm" to "resets 7:30" and cooled a route twelve hours too long."""
    if status != "quota":
        return None
    for text in (message, stderr, (stdout or "")[-20_000:]):
        seconds = reset_seconds(text or "")
        if seconds is not None:
            return seconds
    return None
