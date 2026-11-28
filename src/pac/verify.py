"""verify: what changed must be inside Scope, and the Checks must pass."""

from __future__ import annotations

import subprocess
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


def run_checks(workdir: str, checks, env: dict | None = None, timeout: int = 1800) -> list[CheckResult]:
    """In-process checks. Runs that started before the sandbox (activities.run_verify) still
    use this; new runs run their checks in pac.sandbox, in a container of their own."""
    results = []
    for command in checks:
        wrapped = ["sh", "-c", f'umask {CHECK_UMASK}; exec "$@"', "sh", *command]
        try:
            done = subprocess.run(wrapped, cwd=workdir, env=env, capture_output=True,
                                  text=True, timeout=timeout)
            out = (done.stdout + done.stderr)[-2000:]
            results.append(CheckResult(list(command), done.returncode, out.strip()))
        except subprocess.TimeoutExpired:
            results.append(CheckResult(list(command), 124, "timed out"))
        except OSError as exc:
            results.append(CheckResult(list(command), 127, str(exc)))
    return results
