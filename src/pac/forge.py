"""Forge adapter: git plumbing plus Gitea's API (pull requests, commit status).

The forge is the artifact store: an attempt is a commit on pac/<item>/<run>, a result is a
pull request, CI's verdict is a commit status. Credentials come from a git-credential
file (one URL, user:token@host) readable by the control worker only.

A run's checkout (runs/<run>/repo) is written by agents and by checks, so nothing in it is
trusted, `.git` included. Its git metadata lives beside it, in runs/<run>/git: owned by the
control worker, readable by the agent group, writable by no one else. The checkout holds
only a `.git` file pointing there, for the agents' own read-only git use. The control
worker never lets git discover a repository from the checkout: every git command on it
names the metadata directory and the work tree (_checkout_git), after checking that no one
but this user can replace the metadata or a directory above it (trusted_git_dir), with
fsmonitor and hooks off, and without looking inside a submodule's work tree (SUBMODULES,
commit_push): a submodule there is the checkout's, and its own config can run programs.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from pac.verify import in_scope

COMMIT = re.compile(r"^[0-9a-f]{40}$")
GIT_DIR = "git"  # runs/<run>/git, beside the checkout runs/<run>/repo
# Defence in depth on top of the trusted metadata: nothing a work tree holds (a nested
# repository, a submodule's own .git) gets to run a program through these. Submodules are
# compared by the commit their HEAD names ("dirty": read in-process, a submodule update still
# counts as a change), never by their work tree: that means a git status inside the
# submodule, under the submodule's own config (a clean filter there runs as this user).
SUBMODULES = "dirty"
HARDENED = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "submodule.recurse=false",
            "-c", f"diff.ignoreSubmodules={SUBMODULES}", "-c", "status.submoduleSummary=false",
            "-c", "core.untrackedCache=false", "-c", "protocol.ext.allow=never")
METADATA_MODE = "0640"  # core.sharedRepository: group-readable, never group-writable


class ForgeError(Exception):
    pass


def _git(*args, cwd=None, env=None, check=True) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise ForgeError(f"git {' '.join(str(a) for a in args[:3])}: {result.stderr.strip()[-400:]}")
    return result.stdout


def git_dir(dest: Path) -> Path:
    """The checkout's metadata directory: beside it, never inside it."""
    return dest.parent / GIT_DIR


def _secure_dir(path: Path, owners: set[int]) -> None:
    """A real directory (not a link), owned by one of `owners`, that no group or other may
    write: no one else can replace what is in it."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise ForgeError(f"{path} does not exist") from None
    if not stat.S_ISDIR(st.st_mode):
        raise ForgeError(f"{path} is not a directory (a link or a file was put in its place)")
    if st.st_uid not in owners:
        raise ForgeError(f"{path} is owned by uid {st.st_uid}, not by this worker")
    if st.st_mode & 0o022:
        raise ForgeError(f"{path} is writable by group or others (mode {oct(st.st_mode & 0o7777)})")


def _secure_parents(dest: Path) -> None:
    """The runs directory and the run's directory: nothing but this worker (or root, for the
    runs directory) can rename the checkout or the metadata, or put another in their place."""
    uid = os.geteuid()
    _secure_dir(dest.parent.parent, {uid, 0})
    _secure_dir(dest.parent, {uid})


def trusted_git_dir(dest: Path) -> Path:
    """The checkout's metadata directory, once it is known that only this worker can have
    written it. A checkout made before the metadata moved out (a run in flight across an
    upgrade) is adopted first (_adopt_legacy)."""
    _secure_parents(dest)
    gitdir = git_dir(dest)
    if not os.path.lexists(gitdir):
        # Lock the protected run directory across adoption, including recovery from a
        # partially completed move. Another caller may already have published the sidecar.
        fd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if not os.path.lexists(gitdir):
                _adopt_legacy(dest)
        finally:
            os.close(fd)
    _secure_dir(gitdir, {os.geteuid()})
    return gitdir


def _git_in(gitdir: Path, dest: Path, *args, env=None) -> str:
    return _git("--git-dir", str(gitdir), "--work-tree", str(dest), *HARDENED, *args, cwd=dest, env=env)


def _checkout_git(dest: Path, *args, env=None) -> str:
    """git on a run's checkout: its trusted metadata named explicitly, never discovered."""
    return _git_in(trusted_git_dir(dest), dest, *args, env=env)


def _new_metadata(path: Path) -> None:
    _git("init", "--quiet", "--bare", f"--shared={METADATA_MODE}", str(path))
    _git("--git-dir", str(path), "config", "core.bare", "false")


def _point_at(dest: Path, gitdir: Path) -> None:
    """The checkout's .git file, for the agents' own (read-only) git commands. Nothing of the
    control worker's reads it."""
    # The checkout is writable by the agent group. Replace its entry atomically rather
    # than opening a .git path that an agent could replace with a symlink.
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        pointer = Path(tmp) / "git-pointer"
        pointer.write_text(f"gitdir: {gitdir}\n")
        pointer.chmod(0o644)
        pointer.replace(dest / ".git")


def _check_legacy_dir(path: Path) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        raise ForgeError(f"{path} has no legacy git metadata") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise ForgeError(f"{path} is not a legacy git directory owned by this worker")


def _adopt_legacy(dest: Path) -> None:
    """Move the worker-owned legacy directory to a protected path before reading it.

    The old contents were group-shared. Use upload-pack to import HEAD without loading
    legacy hooks or retaining config. Publish the sidecar only after installing the
    checkout pointer. A failed adoption leaves the retired directory for retry.
    """
    legacy = dest / ".git"
    _check_legacy_dir(dest)
    retired = dest.parent / f"{GIT_DIR}.legacy"
    if not os.path.lexists(retired):
        _check_legacy_dir(legacy)
        try:
            legacy.rename(retired)
        except OSError as exc:
            raise ForgeError(f"cannot retire {legacy}: {exc.strerror}") from exc
    # Recheck at the protected path in case the entry was replaced during the move.
    _check_legacy_dir(retired)
    # upload-pack accepts a bare Git directory, and the retired legacy repository's
    # administrative directory has the same layout.
    url = retired.as_uri()
    staging = dest.parent / f"{GIT_DIR}.adopting"
    shutil.rmtree(staging, ignore_errors=True)
    _new_metadata(staging)
    heads = _git("--git-dir", str(staging), *HARDENED, "ls-remote", "--symref", url, "HEAD")
    branch = next((line.split()[1] for line in heads.splitlines() if line.startswith("ref: refs/heads/")), "")
    _git("--git-dir", str(staging), *HARDENED, "fetch", "--quiet", "--no-tags", "--update-shallow", url, "HEAD")
    sha = _git("--git-dir", str(staging), "rev-parse", "--verify", "FETCH_HEAD^{commit}").strip()
    if branch:
        _git("check-ref-format", branch)
        _git("--git-dir", str(staging), "update-ref", branch, sha)
        _git("--git-dir", str(staging), "symbolic-ref", "HEAD", branch)
    else:
        _git("--git-dir", str(staging), "update-ref", "--no-deref", "HEAD", sha)
    _git_in(staging, dest, "read-tree", "HEAD")
    _point_at(dest, git_dir(dest))
    staging.rename(git_dir(dest))
    shutil.rmtree(retired, ignore_errors=True)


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
    if the mirror lacks it), never the mirror's history (a full copy per run fills disks).
    The metadata goes beside the checkout (git_dir), group-readable only."""
    if not COMMIT.match(base_commit):
        raise ForgeError("base commit must be 40 hex")
    dest.parent.mkdir(parents=True, exist_ok=True)
    free = free_bytes(dest.parent)
    if free < MIN_FREE_BYTES:
        raise ForgeError(f"only {free / 1024 ** 3:.1f} GiB free under {dest.parent}; need {MIN_FREE_BYTES / 1024 ** 3:.0f}")
    _secure_parents(dest)
    gitdir = git_dir(dest)
    for old in (dest, gitdir):
        remove_checkout(old)
    _new_metadata(gitdir)
    dest.mkdir()
    _git_in(gitdir, dest, "remote", "add", "origin", remote)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        _git_in(gitdir, dest, "-c", "uploadpack.allowReachableSHA1InWant=true", "-c", "uploadpack.allowAnySHA1InWant=true",
                "fetch", "--quiet", "--depth", "1", f"file://{mirror}", base_commit, env=env)
    except ForgeError:
        _git_in(gitdir, dest, *_credential_args(credentials_file), "fetch", "--quiet", "--depth", "1", "origin",
                base_commit, env=env)
    _git_in(gitdir, dest, "checkout", "--quiet", "-b", branch, base_commit)
    _point_at(dest, gitdir)
    share_with_group(dest, group)


def remove_checkout(dest: Path):
    """Drop a run's checkout or its metadata (prompts, outputs and logs stay). A link in its
    place is removed, never followed."""
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    elif dest.exists():
        shutil.rmtree(dest, ignore_errors=True)


def changed_paths(dest: Path) -> list[str]:
    """Every path that differs from HEAD, untracked included (git status, porcelain v1). A
    submodule counts when its HEAD names another commit; what is uncommitted inside it is not
    looked at (SUBMODULES), and could not be committed here anyway."""
    out = _checkout_git(dest, "--no-optional-locks", "status", "--porcelain", "-z", "--no-renames",
                        "--untracked-files=all", f"--ignore-submodules={SUBMODULES}")
    paths = []
    for entry in out.split("\0"):
        if entry:
            paths.append(entry[3:] if len(entry) > 3 else entry)
    return sorted(set(paths))


def _gitlinks(dest: Path) -> list[str]:
    """The submodules the trusted index records (mode 160000)."""
    out = _checkout_git(dest, "ls-files", "--stage", "-z")
    return [entry.split("\t", 1)[1] for entry in out.split("\0") if entry.startswith("160000 ")]


# How submodule_head starts upload-pack. git starts it for a local URL without this
# process's -c settings, so its own command line carries the one it needs: a submodule's
# repository is the agent's (another user), which git otherwise refuses as of dubious
# ownership. upload-pack is the one git command kept safe to run against an untrusted
# repository (git(1) SECURITY), and it is the only one this exception is given to.
UPLOAD_PACK_ANY_OWNER = "git -c 'safe.directory=*' upload-pack"


def submodule_head(dest: Path, path: str) -> str | None:
    """The commit a submodule's own HEAD names, read through upload-pack. None only for a
    submodule never initialized: an empty directory, as checking out the superproject leaves
    it. Everything else that doesn't give a commit raises ForgeError, so an update is never
    dropped without a word: a link or a file in its place, files but no repository, a
    repository this worker can't read, a HEAD that names no commit."""
    sub = dest / path
    if sub.is_symlink() or not sub.is_dir():
        raise ForgeError(f"submodule {path}: not a directory (a link or a file is in its place)")
    if not os.path.lexists(sub / ".git"):
        if any(sub.iterdir()):
            raise ForgeError(f"submodule {path}: files but no repository; its commit can't be recorded")
        return None
    gitdir = trusted_git_dir(dest)
    try:
        out = _git("--git-dir", str(gitdir), *HARDENED, "ls-remote", f"--upload-pack={UPLOAD_PACK_ANY_OWNER}",
                   f"file://{sub}", "HEAD", cwd=gitdir)
    except ForgeError as exc:
        raise ForgeError(f"submodule {path}: can't read the commit its HEAD names: {exc}") from None
    sha = out.split()[0] if out.split() else ""
    if not COMMIT.match(sha):
        raise ForgeError(f"submodule {path}: its HEAD names no commit")
    return sha


def _stage_submodules(dest: Path, gitlinks: list[str]) -> None:
    """Record each submodule at the commit its HEAD names, or its removal when it is gone."""
    recorded = {}
    for entry in _checkout_git(dest, "ls-files", "--stage", "-z", "--", *gitlinks).split("\0") if gitlinks else []:
        if entry.startswith("160000 "):
            meta, path = entry.split("\t", 1)
            recorded[path] = meta.split()[1]
    for path in gitlinks:
        if not os.path.lexists(dest / path):
            _checkout_git(dest, "update-index", "--force-remove", "--", path)
            continue
        sha = submodule_head(dest, path)
        if sha and sha != recorded.get(path):
            _checkout_git(dest, "update-index", "--cacheinfo", f"160000,{sha},{path}")


def commit_push(dest: Path, paths: list[str], message: str, branch: str, remote: str,
                credentials_file: str, author: str) -> str:
    """Stage exactly `paths`, commit as `author`, push the branch (fast-forward only).
    Returns the commit id, or the current HEAD when there was nothing to commit.

    Submodules never reach `git add`, which looks inside a submodule's work tree (a git
    status there, under the submodule's own config: a clean filter in it would run as this
    user). Each submodule in Scope is staged by plumbing instead (_stage_submodules). Whether
    there is something to commit is decided on the trusted index alone: its tree against
    HEAD's, so a commit that only moves a submodule is made like any other. The commit is
    plumbing too (commit-tree, update-ref): no hooks, no status of the work tree."""
    gitlinks = _gitlinks(dest)
    present = [p for p in paths if (dest / p.rstrip("/")).exists()
               and not any(p.rstrip("/") == g or p.startswith(g + "/") for g in gitlinks)]
    if present:
        _checkout_git(dest, "add", "-A", "--", *present, *(f":(exclude,top,literal){g}" for g in gitlinks))
    _stage_submodules(dest, [g for g in gitlinks if in_scope(g, paths)])
    head = _checkout_git(dest, "rev-parse", "--verify", "HEAD^{commit}").strip()
    tree = _checkout_git(dest, "write-tree").strip()
    if tree != _checkout_git(dest, "rev-parse", "--verify", "HEAD^{tree}").strip():
        name, _, email = author.partition(" <")
        env = {**os.environ, "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email.rstrip(">"),
               "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email.rstrip(">")}
        commit = _checkout_git(dest, "commit-tree", tree, "-p", head, "-m", message, env=env).strip()
        _checkout_git(dest, "update-ref", "-m", "pac: commit", "HEAD", commit, head)
    sha = _checkout_git(dest, "rev-parse", "HEAD").strip()
    _checkout_git(dest, *_credential_args(credentials_file), "push", "--quiet", "--no-verify", remote,
                  f"HEAD:refs/heads/{branch}", env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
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
