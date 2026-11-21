"""Forge adapter: git plumbing plus Gitea's API (pull requests, commit status).

The forge is the artifact store: an attempt is a commit on pac/<item>/<run>, a result is a
pull request, CI's verdict is a commit status. Credentials come from a git-credential
file (one URL, user:token@host) readable by the control worker only.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

COMMIT = re.compile(r"^[0-9a-f]{40}$")


class ForgeError(Exception):
    pass


def _git(*args, cwd=None, env=None, check=True) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise ForgeError(f"git {' '.join(args[:3])}: {result.stderr.strip()[-400:]}")
    return result.stdout


def _credential_args(credentials_file: str) -> list[str]:
    return ["-c", "credential.helper=", "-c", f"credential.helper=store --file={credentials_file}"]


def share_with_group(path: Path, group: str):
    """Group-owned, setgid directories, group-writable files, so the agent user (same
    group) can edit the checkout the control worker owns."""
    subprocess.run(["chgrp", "-R", group, str(path)], check=True)
    for root, dirs, files in os.walk(path):
        for d in dirs:
            p = Path(root) / d
            p.chmod((p.stat().st_mode & 0o7777) | stat.S_IRWXG | stat.S_ISGID)
        for f in files:
            p = Path(root) / f
            p.chmod((p.stat().st_mode & 0o7777) | stat.S_IRGRP | stat.S_IWGRP)
    path.chmod((path.stat().st_mode & 0o7777) | stat.S_IRWXG | stat.S_ISGID)


MIN_FREE_BYTES = 6 * 1024 ** 3  # a checkout of this app is ~2 GB; refuse to start without headroom


def free_bytes(path: Path) -> int:
    st = os.statvfs(str(path))
    return st.f_bavail * st.f_frsize


def clone(mirror: str, remote: str, base_commit: str, dest: Path, branch: str,
          credentials_file: str, group: str):
    """A standalone, shallow checkout of base_commit on a new branch, shared with the agent
    group: one commit's objects (fetched with depth 1 from the local mirror, or from the remote
    if the mirror lacks it), never the mirror's history (a full copy per run fills disks)."""
    if not COMMIT.match(base_commit):
        raise ForgeError("base commit must be 40 hex")
    dest.parent.mkdir(parents=True, exist_ok=True)
    free = free_bytes(dest.parent)
    if free < MIN_FREE_BYTES:
        raise ForgeError(f"only {free / 1024 ** 3:.1f} GiB free under {dest.parent}; need {MIN_FREE_BYTES / 1024 ** 3:.0f}")
    _git("init", "--quiet", str(dest))
    _git("config", "core.sharedRepository", "group", cwd=dest)
    _git("remote", "add", "origin", remote, cwd=dest)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    local = subprocess.run(
        ["git", "-c", "uploadpack.allowReachableSHA1InWant=true", "-c", "uploadpack.allowAnySHA1InWant=true",
         "fetch", "--quiet", "--depth", "1", f"file://{mirror}", base_commit],
        cwd=dest, env=env, capture_output=True, text=True)
    if local.returncode != 0:
        _git(*_credential_args(credentials_file), "fetch", "--quiet", "--depth", "1", "origin", base_commit,
             cwd=dest, env=env)
    _git("checkout", "--quiet", "-b", branch, base_commit, cwd=dest)
    share_with_group(dest, group)


def remove_checkout(dest: Path):
    """Drop a run's repository checkout (prompts, outputs and logs stay)."""
    import shutil

    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)


def changed_paths(dest: Path) -> list[str]:
    """Every path that differs from HEAD, untracked included (git status, porcelain v1)."""
    out = _git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", cwd=dest)
    paths = []
    for entry in out.split("\0"):
        if entry:
            paths.append(entry[3:] if len(entry) > 3 else entry)
    return sorted(set(paths))


def commit_push(dest: Path, paths: list[str], message: str, branch: str, remote: str,
                credentials_file: str, author: str) -> str:
    """Stage exactly `paths`, commit as `author`, push the branch (fast-forward only).
    Returns the commit id, or the current HEAD when there was nothing to commit."""
    present = [p for p in paths if (dest / p.rstrip("/")).exists()]
    if present:
        _git("add", "-A", "--", *present, cwd=dest)
    staged = _git("diff", "--cached", "--name-only", cwd=dest).strip()
    if staged:
        name, _, email = author.partition(" <")
        env = {**os.environ, "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email.rstrip(">"),
               "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email.rstrip(">")}
        _git("commit", "--quiet", "-m", message, cwd=dest, env=env)
    sha = _git("rev-parse", "HEAD", cwd=dest).strip()
    _git(*_credential_args(credentials_file), "push", "--quiet", remote, f"HEAD:refs/heads/{branch}",
         cwd=dest, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    return sha


def contained(mirror: str, sha: str, base: str) -> bool:
    """Whether commit `sha` is already on `base` in the local mirror (its work is in, whatever
    the forge says about the pull request). Unknown (commit not in the mirror) is False."""
    if not COMMIT.match(sha or ""):
        return False
    result = subprocess.run(["git", "-C", mirror, "merge-base", "--is-ancestor", sha, f"refs/heads/{base}"],
                            capture_output=True, text=True)
    return result.returncode == 0


def commit_message(mirror: str, sha: str) -> str:
    """The commit's message from the local mirror, or "" when the mirror lacks it."""
    if not COMMIT.match(sha or ""):
        return ""
    result = subprocess.run(["git", "-C", mirror, "log", "-1", "--format=%B", sha], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else ""


class Forge:
    """Gitea's API with the publisher token from a git-credential file."""

    def __init__(self, api: str, owner: str, repo: str, credentials_file: str):
        self.api = api.rstrip("/")
        self.owner, self.repo = owner, repo
        url = Path(credentials_file).read_text().split()[0]
        parts = urllib.parse.urlsplit(url)
        if not parts.password:
            raise ForgeError("credentials file holds no token")
        self.token = urllib.parse.unquote(parts.password)

    def _call(self, method, path, body=None):
        req = urllib.request.Request(
            f"{self.api}/repos/{self.owner}/{self.repo}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": "token " + self.token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                text = r.read()
                return json.loads(text) if text else {}
        except urllib.error.HTTPError as exc:
            raise ForgeError(f"{method} {path}: HTTP {exc.code} {exc.read()[:300].decode(errors='replace')}") from None

    def open_pull(self, head: str, base: str, title: str, body: str) -> dict:
        """Open the pull request, or return the open one for this head."""
        for pull in self._call("GET", "/pulls?state=open&limit=50"):
            names = {pull["head"].get("ref"), (pull["head"].get("label") or "").split(":")[-1]}
            if head in names and pull["base"]["ref"] == base:
                return {"number": pull["number"], "url": pull["html_url"], "existing": True}
        pull = self._call("POST", "/pulls", {"head": head, "base": base, "title": title, "body": body})
        return {"number": pull["number"], "url": pull["html_url"], "existing": False}

    def combined_status(self, sha: str) -> str:
        """'pending', 'success', 'failure', 'error' or '' (no status yet)."""
        data = self._call("GET", f"/commits/{sha}/status")
        return (data or {}).get("state") or ""

    def status_of(self, sha: str, context: str) -> str:
        detail = self.status_detail(sha, context)
        return detail["state"] if detail else ""

    def status_detail(self, sha: str, context: str) -> dict | None:
        """The newest status under `context` on a commit: state, description, target_url, id,
        updated_at. CI posts several (pending, then the result; a rerun posts again), so the
        highest id wins, whatever order the forge lists them in."""
        mine = [s for s in self._call("GET", f"/commits/{sha}/statuses?limit=50") or []
                if s.get("context") == context]
        if not mine:
            return None
        s = max(mine, key=lambda s: int(s.get("id") or 0))
        return {"state": s.get("status") or s.get("state") or "", "description": s.get("description") or "",
                "target_url": s.get("target_url") or "", "id": int(s.get("id") or 0), "context": context,
                "updated_at": s.get("updated_at") or s.get("created_at") or ""}

    @staticmethod
    def _pull_summary(pull: dict) -> dict:
        head, base = pull.get("head") or {}, pull.get("base") or {}
        return {
            "number": pull["number"], "url": pull["html_url"], "head": head.get("ref") or "",
            "head_sha": head.get("sha") or "", "base": base.get("ref") or "",
            "state": pull.get("state") or "", "merged": bool(pull.get("merged")),
            "merged_at": pull.get("merged_at") or "", "merge_commit": pull.get("merge_commit_sha") or "",
            "merged_by": ((pull.get("merged_by") or {}).get("login") or ""),
            "created_at": pull.get("created_at") or "",
        }

    def close_pull(self, number: int, comment: str) -> bool:
        """Close the pull request (reopenable; the branch stays), then say why on it if the token
        may comment (write:issue; the publisher's token has only write:repository). Returns
        whether the comment was posted."""
        self._call("PATCH", f"/pulls/{int(number)}", {"state": "closed"})
        try:
            self._call("POST", f"/issues/{int(number)}/comments", {"body": comment})
            return True
        except ForgeError:
            return False

    def pull(self, number: int) -> dict:
        """One pull request, reduced as in pulls(), with its current head commit."""
        return self._pull_summary(self._call("GET", f"/pulls/{int(number)}"))

    def pulls(self, state: str = "all") -> list[dict]:
        """Every pull request (open, merged and closed), reduced to what closing an item needs."""
        out, page = [], 1
        while True:
            batch = self._call("GET", f"/pulls?state={state}&limit=50&page={page}") or []
            out.extend(self._pull_summary(pull) for pull in batch)
            if len(batch) < 50:
                return out
            page += 1
