"""verify: what changed must be inside Scope, and the Checks must pass."""

from __future__ import annotations

from dataclasses import dataclass, field


def in_scope(path: str, scope) -> bool:
    for allowed in scope:
        allowed = allowed.strip()
        if allowed.endswith("/"):
            if path.startswith(allowed) or path == allowed.rstrip("/"):
                return True
        elif path == allowed:
            return True
    return False


def scope_violations(changed, scope) -> list[str]:
    return [p for p in changed if not in_scope(p, scope)]


@dataclass
class CheckResult:
    command: list[str]
    returncode: int
    output: str  # tail of stdout+stderr


@dataclass
class VerifyResult:
    changed: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    checks: list[CheckResult] = field(default_factory=list)
    note: str = ""  # why the checks did not run, or what they did to the scope

    @property
    def ok(self) -> bool:
        return not self.violations and all(c.returncode == 0 for c in self.checks)

    def summary(self) -> str:
        lines = [f"changed: {len(self.changed)} path(s)"]
        if self.violations:
            lines.append("outside scope: " + ", ".join(self.violations[:20]))
        if self.note:
            lines.append(self.note)
        for c in self.checks:
            lines.append(f"$ {' '.join(c.command)}\nexit {c.returncode}" + (f"\n{c.output}" if c.output else ""))
        return "\n".join(lines)


# The workers run with umask 0002 so that the control and agent users can share a run's
# files; an item's Checks are ordinary test commands and expect the conventional 022
# (a permissions test would otherwise fail on a group-writable mkdir).
CHECK_UMASK = "022"


# A check reported as not run (activities.run_verify): 126, as a shell reports a command it
# could not execute. Checks run only in pac.sandbox; nothing in PAC runs them in-process.
EXIT_NOT_RUN = 126
NOT_RUN_OUTSIDE_SANDBOX = (
    "not run: this run reached verify before checks moved to the sandbox, and checks no longer run "
    "in the control worker. No change to the files can make this pass: the owner stops this run "
    "and starts the item again, and the new run verifies in the sandbox.")
