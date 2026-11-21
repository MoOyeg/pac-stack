"""Create or update the read-only mirror of every app's repository.

  python -m pac_tools.repo_sync --apps /etc/pac/apps --credentials FILE [--app NAME ...]

For each app contract in --apps: `mirror` is cloned from `remote` with `git clone --mirror`
the first time and fetched with --prune after that. Pushing from a mirror is disabled, and
uploadpack.allowAnySHA1InWant lets a run fetch exactly one base commit by ID. The
credentials file is a git-credentials file of a read-only account. Never pushes.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from pac.config import load_apps


def git(*args: str, credentials: str, cwd: str | None = None) -> None:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    subprocess.run(["git", "-c", "credential.helper=", "-c", f"credential.helper=store --file={credentials}", *args],
                   cwd=cwd, env=env, check=True, timeout=1800)


def sync(mirror: str, remote: str, credentials: str) -> str:
    path = Path(mirror)
    if not (path / "HEAD").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", "--mirror", remote, str(path), credentials=credentials)
        subprocess.run(["git", "-C", str(path), "config", "remote.origin.pushurl", "DISABLED"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "uploadpack.allowAnySHA1InWant", "true"], check=True)
        return "cloned"
    git("-C", str(path), "fetch", "-q", "--prune", "origin", credentials=credentials)
    return "fetched"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apps", default=os.environ.get("PAC_APPS", "/etc/pac/apps"))
    ap.add_argument("--credentials", default=os.environ.get("PAC_GITEA_READER_CREDENTIALS"), required=False)
    ap.add_argument("--app", action="append", help="only these apps (default: all)")
    args = ap.parse_args(argv)
    if not args.credentials:
        ap.error("--credentials (or PAC_GITEA_READER_CREDENTIALS) is required")
    os.umask(0o027)
    failed = 0
    for name, app in sorted(load_apps(args.apps).items()):
        if args.app and name not in args.app:
            continue
        try:
            print(f"{name}: {sync(app.mirror, app.remote, args.credentials)} {app.mirror}", flush=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            failed += 1
            print(f"{name}: FAILED ({exc.__class__.__name__})", file=sys.stderr, flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
