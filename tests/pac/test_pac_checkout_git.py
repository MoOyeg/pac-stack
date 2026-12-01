"""The control worker's git on a run's checkout (pac.forge) with real git: the metadata lives
beside the checkout where no agent or check can write it, and nothing a checkout holds (its
`.git`, a nested repository, a submodule's own config) gets the control worker to run a
program. Also the run directory's own permissions (activities.secure_run_dir) and reading
an agent's transcript without following a link (activities.read_agent_file)."""

import grp
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pac import activities, forge  # noqa: E402

GROUP = grp.getgrgid(os.getgid()).gr_name


def git(*args, cwd=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A mirror with one commit, a bare remote to push to, and a runs directory as the control
    worker keeps it. Returns (runs, mirror, remote, base_commit)."""
    monkeypatch.setattr(forge, "MIN_FREE_BYTES", 0)
    mirror = tmp_path / "mirror"
    git("init", "-q", "-b", "main", str(mirror))
    (mirror / "src").mkdir()
    (mirror / "src" / "app.py").write_text("print('hi')\n")
    (mirror / "README").write_text("readme\n")
    git("add", ".", cwd=mirror)
    git("commit", "-qm", "base", cwd=mirror)
    remote = tmp_path / "remote.git"  # the forge: it has the base commit, as Gitea does
    git("clone", "-q", "--bare", str(mirror), str(remote))
    runs = tmp_path / "runs"
    runs.mkdir(mode=0o755)
    return runs, mirror, remote, git("rev-parse", "HEAD", cwd=mirror)


def new_run(runs: Path, name="run1") -> Path:
    base = runs / name
    base.mkdir()
    activities.secure_run_dir(base)
    return base / "repo"


def clone(world, name="run1") -> Path:
    runs, mirror, remote, base = world
    dest = new_run(runs, name)
    forge.clone(str(mirror), f"file://{remote}", base, dest, "pac/x/1", "/dev/null", GROUP)
    return dest


def planted(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """A program that leaves a marker when run, and the marker. It also records the
    environment it saw, as a credential-stealing hook would."""
    marker = tmp_path / f"{name}.ran"
    program = tmp_path / f"{name}.sh"
    program.write_text(f"#!/bin/sh\nenv > {marker}\ncat\n")
    program.chmod(0o755)
    return program, marker


def test_the_metadata_is_beside_the_checkout_and_closed_to_the_agents(world):
    dest = clone(world)
    gitdir = forge.git_dir(dest)
    assert gitdir == dest.parent / "git" and gitdir.is_dir()
    assert (dest / ".git").read_text() == f"gitdir: {gitdir}\n"  # a pointer, for the agents' own git
    assert (dest / "src" / "app.py").read_text() == "print('hi')\n"
    for root, dirs, files in os.walk(gitdir):  # readable by the group, writable by no one else
        for p in [Path(root), *(Path(root) / f for f in files)]:
            assert not p.stat().st_mode & 0o022, p
    assert (dest / "src").stat().st_mode & stat.S_IWGRP  # the checkout itself is the agents'
    # The agents' git (discovery through the pointer) reads it.
    assert git("log", "--format=%s", cwd=dest) == "base"
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=dest) == "pac/x/1"
    assert forge.changed_paths(dest) == []


def test_nothing_in_the_checkout_runs_a_program_in_the_control_worker(world, tmp_path, monkeypatch):
    """What a check (or an agent) can do to the checkout it holds: replace `.git` with a
    repository of its own whose config runs a program, plant a nested repository and a
    submodule-like repository that do the same. Scope checks and the commit run none of it."""
    monkeypatch.setenv("PAC_DUMMY_SECRET", "SENTINEL-CREDENTIAL")
    dest = clone(world)
    remote = world[2]
    program, marker = planted(tmp_path, "fsmonitor")
    # 1. The checkout's own .git: a directory now, with fsmonitor, a hook and a filter.
    (dest / ".git").unlink()
    git("init", "-q", str(dest))
    git("config", "core.fsmonitor", str(program), cwd=dest)
    git("config", "filter.x.clean", str(program), cwd=dest)
    (dest / ".git" / "hooks" / "pre-commit").write_text(f"#!/bin/sh\n{program}\n")
    (dest / ".git" / "hooks" / "pre-commit").chmod(0o755)
    (dest / ".gitattributes").write_text("* filter=x\n")
    # 2. A nested repository inside Scope, with its own fsmonitor and clean filter.
    nested = dest / "src" / "vendored"
    nested.mkdir()
    (nested / "f").write_text("x\n")
    git("init", "-q", str(nested))
    git("-c", "core.fsmonitor=false", "add", "f", cwd=nested)
    git("-c", "core.fsmonitor=false", "commit", "-qm", "n", cwd=nested)
    git("config", "core.fsmonitor", str(program), cwd=nested)
    git("config", "filter.x.clean", str(program), cwd=nested)
    (nested / ".git" / "info" / "attributes").write_text("f filter=x\n")
    os.utime(nested / "f", (1, 1))  # stat-dirty: a git looking inside it would run the filter
    (dest / "src" / "app.py").write_text("print('changed')\n")

    changed = forge.changed_paths(dest)
    assert "src/app.py" in changed and ".gitattributes" in changed and not any(p.startswith(".git/") for p in changed)
    sha = forge.commit_push(dest, ["src"], "attempt", "pac/x/1", f"file://{remote}", "/dev/null", "t <t@t>")
    assert not marker.exists(), marker.read_text()
    assert git("--git-dir", str(remote), "rev-parse", "refs/heads/pac/x/1") == sha
    committed = git("--git-dir", str(remote), "show", "--name-only", "--format=", sha).split()
    assert "src/app.py" in committed and ".gitattributes" not in committed  # outside Scope: not committed
    # The checkout's .git told the control worker nothing: the commit is on the trusted metadata.
    assert git("--git-dir", str(forge.git_dir(dest)), "rev-parse", "HEAD") == sha


def with_submodule(world) -> tuple[Path, str]:
    """A run on a base commit with a submodule `sub` (recorded at the mirror's first commit),
    and in the checkout a repository at `sub` checked out at exactly that commit, as
    `git submodule update` would leave it. Returns (dest, the recorded commit)."""
    runs, mirror, remote, first = world
    git("update-index", "--add", "--cacheinfo", f"160000,{first},sub", cwd=mirror)
    (mirror / ".gitmodules").write_text('[submodule "sub"]\n\tpath = sub\n\turl = ./sub\n')
    git("add", ".gitmodules", cwd=mirror)
    git("commit", "-qm", "with a submodule", cwd=mirror)
    git("push", "-q", str(remote), "main", cwd=mirror)
    dest = new_run(runs)
    forge.clone(str(mirror), f"file://{remote}", git("rev-parse", "HEAD", cwd=mirror), dest, "pac/x/1",
                "/dev/null", GROUP)
    sub = dest / "sub"
    git("init", "-q", str(sub))
    git("fetch", "-q", str(mirror), first, cwd=sub)
    git("-c", "advice.detachedHead=false", "checkout", "-q", first, cwd=sub)
    return dest, first


def plant_filter(sub: Path, program: Path) -> None:
    """The submodule's own config runs `program` as the clean filter of its README, and the
    README is stat-dirty with the same content: a git that looks at the submodule's work
    tree (a status inside it) has to run the filter to compare it."""
    git("config", "filter.x.clean", str(program), cwd=sub)
    (sub / ".git" / "info" / "attributes").write_text("README filter=x\n")
    git("config", "core.fsmonitor", str(program), cwd=sub)
    os.utime(sub / "README", (1, 1))


def test_a_submodules_own_config_is_never_run(world, tmp_path):
    """A check can put a repository at a submodule's path whose config runs a program when git
    looks inside it. The control worker's git compares the submodule by its HEAD only."""
    dest, _ = with_submodule(world)
    program, marker = planted(tmp_path, "submodule")
    plant_filter(dest / "sub", program)
    (dest / "README").write_text("changed\n")
    assert forge.changed_paths(dest) == ["README"]  # the submodule is where it was recorded
    remote = world[2]
    forge.commit_push(dest, ["sub", "README"], "attempt", "pac/x/1", f"file://{remote}", "/dev/null", "t <t@t>")
    assert not marker.exists()
    # The same submodule, seen by a git that does look inside it, runs the program: the
    # check above means something.
    subprocess.run(["git", "--git-dir", str(forge.git_dir(dest)), "--work-tree", str(dest), "status",
                    "--porcelain", "--ignore-submodules=none"], cwd=dest, capture_output=True, check=True)
    assert marker.exists()


def test_a_submodule_only_update_is_committed_and_published(world, tmp_path):
    """An attempt whose only change moves a submodule to another commit: it is a change (in
    Scope, it is committed and pushed; outside Scope, it is a violation), and the submodule's
    own config still runs nothing."""
    dest, first = with_submodule(world)
    remote = world[2]
    sub = dest / "sub"
    (sub / "NEW").write_text("in the submodule\n")
    git("add", "NEW", cwd=sub)
    git("commit", "-qm", "submodule update", cwd=sub)
    moved = git("rev-parse", "HEAD", cwd=sub)
    program, marker = planted(tmp_path, "update")
    plant_filter(sub, program)

    changed = forge.changed_paths(dest)
    assert changed == ["sub"]
    assert activities.verify.scope_violations(changed, ["src"]) == ["sub"]  # outside Scope: seen
    before = git("--git-dir", str(forge.git_dir(dest)), "rev-parse", "HEAD")
    sha = forge.commit_push(dest, ["sub"], "attempt", "pac/x/1", f"file://{remote}", "/dev/null", "t <t@t>")
    assert sha != before
    assert git("--git-dir", str(remote), "rev-parse", "refs/heads/pac/x/1") == sha
    assert git("--git-dir", str(remote), "rev-parse", f"{sha}~1") == before
    assert git("--git-dir", str(remote), "ls-tree", sha, "sub").split()[2] == moved != first
    assert git("--git-dir", str(remote), "log", "-1", "--format=%an <%ae>%n%s", sha) == "t <t@t>\nattempt"
    assert forge.changed_paths(dest) == []  # the trusted index and HEAD agree again
    assert not marker.exists()
    # Nothing staged: no new commit, the same HEAD pushed.
    assert forge.commit_push(dest, ["sub"], "again", "pac/x/1", f"file://{remote}", "/dev/null", "t <t@t>") == sha


def test_metadata_someone_else_could_have_replaced_is_refused(world, tmp_path):
    dest = clone(world)
    base, gitdir = dest.parent, forge.git_dir(dest)
    base.chmod(0o2775)  # the agent group could rename git/ and put its own there
    with pytest.raises(forge.ForgeError, match="writable by group"):
        forge.changed_paths(dest)
    base.chmod(0o2755)
    base.parent.chmod(0o775)
    with pytest.raises(forge.ForgeError, match="writable by group"):
        forge.changed_paths(dest)
    base.parent.chmod(0o755)
    gitdir.rename(base / "git.real")
    gitdir.symlink_to(base / "git.real")
    with pytest.raises(forge.ForgeError, match="not a directory"):
        forge.changed_paths(dest)
    gitdir.unlink()
    (base / "git.real").rename(gitdir)
    gitdir.chmod(0o2770)
    with pytest.raises(forge.ForgeError, match="writable by group"):
        forge.changed_paths(dest)
    gitdir.chmod(0o2750)
    assert forge.changed_paths(dest) == []


def legacy_clone(world, name="run1") -> Path:
    """A checkout as clones made it before the metadata moved out: .git inside, group-shared,
    with one attempt committed and an uncommitted change."""
    runs, mirror, _, base = world
    root = runs / name
    root.mkdir()
    root.chmod(0o2775)  # as prepare left run directories then
    dest = root / "repo"
    git("init", "-q", str(dest))
    git("config", "core.sharedRepository", "group", cwd=dest)
    git("-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "-q", "--depth", "1", f"file://{mirror}", base, cwd=dest)
    git("checkout", "-q", "-b", "pac/x/1", base, cwd=dest)
    (dest / "src" / "app.py").write_text("print('attempt 1')\n")
    git("commit", "-qam", "attempt 1", cwd=dest)
    (dest / "src" / "new.py").write_text("new\n")
    return dest


def test_a_checkout_from_before_is_adopted_without_trusting_its_metadata(world, tmp_path):
    remote = world[2]
    dest = legacy_clone(world)
    attempt = git("rev-parse", "HEAD", cwd=dest)
    program, marker = planted(tmp_path, "legacy")
    git("config", "core.fsmonitor", str(program), cwd=dest)  # what an agent could have left there
    git("config", "url.file:///nowhere/.pushInsteadOf", f"file://{remote}", cwd=dest)
    (dest / ".git" / "hooks" / "pre-commit").write_text(f"#!/bin/sh\n{program}\n")
    (dest / ".git" / "hooks" / "pre-commit").chmod(0o755)

    activities.secure_run_dir(dest.parent)  # what checkout_of does first
    assert forge.changed_paths(dest) == ["src/new.py"]
    assert not marker.exists()
    gitdir = forge.git_dir(dest)
    assert gitdir.is_dir() and (dest / ".git").is_file() and not (dest.parent / "git.legacy").exists()
    assert git("--git-dir", str(gitdir), "symbolic-ref", "HEAD") == "refs/heads/pac/x/1"
    assert git("--git-dir", str(gitdir), "rev-parse", "HEAD") == attempt
    assert "fsmonitor" not in (gitdir / "config").read_text() and "insteadOf" not in (gitdir / "config").read_text()
    sha = forge.commit_push(dest, ["src"], "attempt 2", "pac/x/1", f"file://{remote}", "/dev/null", "t <t@t>")
    assert not marker.exists()
    assert git("--git-dir", str(remote), "rev-parse", "refs/heads/pac/x/1") == sha  # pushed where it was told
    assert git("--git-dir", str(remote), "rev-parse", f"{sha}~1") == attempt


def test_legacy_adoption_retries_after_pointer_install_fails(world, monkeypatch):
    dest = legacy_clone(world)
    activities.secure_run_dir(dest.parent)
    original = forge._point_at

    def refuse(*_):
        raise PermissionError("cannot install the pointer")

    monkeypatch.setattr(forge, "_point_at", refuse)
    with pytest.raises(PermissionError, match="cannot install the pointer"):
        forge.changed_paths(dest)
    assert not forge.git_dir(dest).exists()
    assert (dest.parent / "git.legacy").is_dir()

    monkeypatch.setattr(forge, "_point_at", original)
    assert forge.changed_paths(dest) == ["src/new.py"]


def test_legacy_adoption_retries_after_retire_fails(world, monkeypatch):
    dest = legacy_clone(world)
    activities.secure_run_dir(dest.parent)
    original = Path.rename

    def rename(path, target):
        if path == dest / ".git":
            raise PermissionError(13, "cannot retire this checkout")
        return original(path, target)

    monkeypatch.setattr(Path, "rename", rename)
    for _ in range(2):
        with pytest.raises(forge.ForgeError, match="cannot retire this checkout"):
            forge.changed_paths(dest)
        assert not forge.git_dir(dest).exists()
        assert (dest / ".git").is_dir()


def test_legacy_adoption_checks_the_retired_directory_before_reading_it(world, monkeypatch):
    from types import SimpleNamespace

    dest = legacy_clone(world)
    activities.secure_run_dir(dest.parent)
    retired = dest.parent / "git.legacy"
    original = Path.lstat

    def lstat(path):
        info = original(path)
        if path == retired:
            return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1)
        return info

    def unexpected_git(*_args, **_kwargs):
        pytest.fail("adoption invoked Git before accepting the legacy directory")

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(forge, "_git", unexpected_git)
    for _ in range(2):
        with pytest.raises(forge.ForgeError, match="owned by this worker"):
            forge.changed_paths(dest)
        assert not forge.git_dir(dest).exists()
        assert retired.is_dir()


def test_a_run_directory_from_before_is_closed_and_its_links_removed(tmp_path):
    base = tmp_path / "run1"
    base.mkdir()
    base.chmod(0o2775)
    target = tmp_path / "state"
    target.mkdir(mode=0o750)
    (base / "prompts").symlink_to(target)  # an agent's link: the control worker would write there
    (base / "out").write_text("not a directory")
    activities.secure_run_dir(base)
    assert stat.S_IMODE(base.stat().st_mode) == 0o2755
    for sub in activities.RUN_SUBDIRS:
        path = base / sub
        assert path.is_dir() and not path.is_symlink() and stat.S_IMODE(path.stat().st_mode) == 0o2775
    assert stat.S_IMODE(target.stat().st_mode) == 0o750  # never touched through the link


def test_secure_runs_dir_closes_a_group_writable_runs_directory(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    runs.chmod(0o2775)
    activities.secure_runs_dir(str(runs))
    assert stat.S_IMODE(runs.stat().st_mode) == 0o2755


def test_an_agents_transcript_is_read_without_following_a_link(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "publisher.credentials").write_text("https://pac:SENTINEL@gitea\n")
    (logs / "implement.log").symlink_to(tmp_path / "publisher.credentials")
    assert activities.read_agent_file(logs / "implement.log", 1024) is None
    (logs / "review.log").write_text("transcript")
    assert activities.read_agent_file(logs / "review.log", 1024) == b"transcript"
    assert activities.read_agent_file(logs / "missing.log", 1024) is None
    os.mkfifo(logs / "fifo.log")
    assert activities.read_agent_file(logs / "fifo.log", 1024) is None


# ---- a submodule whose commit can't be read: an error, never a silent omission ---------------
def _branch_on(remote: Path, branch="pac/x/1") -> str:
    return subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                          capture_output=True, text=True, check=False).stdout.strip()


def _break_link(sub: Path, tmp: Path):
    sub.rename(tmp / "sub.moved")
    sub.symlink_to(tmp / "sub.moved")


def _break_file(sub: Path, tmp: Path):
    shutil.rmtree(sub)
    sub.write_text("a file where the submodule was\n")


def _break_no_repository(sub: Path, tmp: Path):
    shutil.rmtree(sub / ".git")  # its files stay, its repository is gone


def _break_gitfile(sub: Path, tmp: Path):
    shutil.rmtree(sub / ".git")
    (sub / ".git").write_text(f"gitdir: {tmp / 'nowhere'}\n")


def _break_unborn(sub: Path, tmp: Path):
    shutil.rmtree(sub)
    sub.mkdir()
    git("init", "-q", str(sub))  # a repository whose HEAD names no commit


@pytest.mark.parametrize("breaks, message", [
    (_break_link, "not a directory"), (_break_file, "not a directory"),
    (_break_no_repository, "files but no repository"), (_break_gitfile, "can't read the commit"),
    (_break_unborn, "its HEAD names no commit")])
def test_a_submodule_whose_commit_cant_be_read_fails_the_commit(world, tmp_path, breaks, message):
    dest, _ = with_submodule(world)
    remote = world[2]
    (dest / "README").write_text("changed\n")
    breaks(dest / "sub", tmp_path)
    with pytest.raises(forge.ForgeError, match=f"submodule sub: {message}"):
        forge.commit_push(dest, ["sub", "README"], "attempt", "pac/x/1", f"file://{remote}", "/dev/null", "t <t@t>")
    assert _branch_on(remote) == ""  # nothing committed, nothing pushed


def test_a_submodule_never_initialized_is_left_as_recorded(world):
    dest, first = with_submodule(world)
    remote = world[2]
    shutil.rmtree(dest / "sub")
    (dest / "sub").mkdir()  # as checking out the superproject leaves it
    (dest / "README").write_text("changed\n")
    sha = forge.commit_push(dest, ["sub", "README"], "attempt", "pac/x/1", f"file://{remote}", "/dev/null", "t <t@t>")
    assert git("--git-dir", str(remote), "ls-tree", sha, "sub").split()[2] == first
    assert git("--git-dir", str(remote), "show", "--name-only", "--format=", sha).split() == ["README"]


# ---- a submodule another user made: what an agent or a check leaves ------------------------------
def _rootless_podman() -> bool:
    if not shutil.which("podman"):
        return False
    info = subprocess.run(["podman", "info", "--format", "{{.Host.Security.Rootless}}"], capture_output=True,
                          text=True, check=False)
    return info.returncode == 0 and info.stdout.strip() == "true"


@pytest.fixture
def other_owner():
    """chown to another user without root: rootless Podman's user namespace maps uid 4321 to
    one of this user's subordinate uids, a different owner on the host. Undone afterwards."""
    if not _rootless_podman():
        pytest.skip("needs rootless podman (podman unshare) to give files another owner")
    owned = []

    def give(path: Path, mode: str | None = None):
        subprocess.run(["podman", "unshare", "chown", "-R", "4321:4321", str(path)], check=True)
        if mode:
            subprocess.run(["podman", "unshare", "chmod", mode, str(path)], check=True)
        owned.append(path)
        assert path.stat().st_uid != os.getuid()

    yield give
    for path in owned:
        subprocess.run(["podman", "unshare", "rm", "-rf", str(path)], check=False)


def test_a_submodule_update_by_another_user_is_published(world, tmp_path, other_owner):
    dest, first = with_submodule(world)
    remote = world[2]
    sub = dest / "sub"
    (sub / "NEW").write_text("from the agent\n")
    git("add", "NEW", cwd=sub)
    git("commit", "-qm", "the agent's update", cwd=sub)
    moved = git("rev-parse", "HEAD", cwd=sub)
    program, marker = planted(tmp_path, "owner")
    plant_filter(sub, program)
    other_owner(sub)
    # This user's own git refuses the repository: it is someone else's.
    refused = subprocess.run(["git", "-C", str(sub), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    assert "dubious ownership" in refused.stderr

    assert forge.changed_paths(dest) == ["sub"]
    sha = forge.commit_push(dest, ["sub"], "attempt", "pac/x/1", f"file://{remote}", "/dev/null", "t <t@t>")
    assert git("--git-dir", str(remote), "ls-tree", sha, "sub").split()[2] == moved != first
    assert _branch_on(remote) == sha
    assert not marker.exists()


def test_a_submodule_another_user_made_unreadable_fails_the_commit(world, tmp_path, other_owner):
    dest, _ = with_submodule(world)
    remote = world[2]
    sub = dest / "sub"
    (sub / "NEW").write_text("from the agent\n")
    git("add", "NEW", cwd=sub)
    git("commit", "-qm", "the agent's update", cwd=sub)
    other_owner(sub)
    other_owner(sub / ".git", mode="0700")  # its repository closed to everyone else
    with pytest.raises(forge.ForgeError, match="submodule sub: can't read the commit"):
        forge.commit_push(dest, ["sub"], "attempt", "pac/x/1", f"file://{remote}", "/dev/null", "t <t@t>")
    assert _branch_on(remote) == ""


def test_a_checkout_from_before_whose_git_someone_else_owns_is_refused(world, other_owner):
    """PAC checks ownership before invoking Git, including on retry."""
    dest = legacy_clone(world)
    activities.secure_run_dir(dest.parent)
    other_owner(dest / ".git")
    for _ in range(2):
        with pytest.raises(forge.ForgeError, match="owned by this worker"):
            forge.changed_paths(dest)
        assert not forge.git_dir(dest).exists()
        assert not (dest.parent / "git.adopting").exists()


# ---- runs from before the sandbox: their checks are never run, wherever they are ----------------
def test_a_run_from_before_the_sandbox_fails_verify_without_running_its_checks(world, tmp_path, monkeypatch):
    """A run that reached verify before the isolated-verify patch keeps calling run_verify.
    It checks the scope and reports every check as not run, so the verification fails: the
    checks never run in the control worker, whether or not the runs were drained first."""
    from types import SimpleNamespace

    runs = world[0]
    monkeypatch.setattr(activities, "CONFIG", SimpleNamespace(routes=SimpleNamespace(runs_dir=str(runs))))
    dest = clone(world)
    marker = tmp_path / "check.ran"
    (dest / "src" / "app.py").write_text("print('changed')\n")
    (dest / "outside.txt").write_text("out of scope\n")
    checks = [["sh", "-c", f"touch {marker}"], ["true"]]
    result = activities.run_verify({"workdir": str(dest), "scope": ["src/"], "checks": checks})
    assert not marker.exists()  # nothing ran
    assert not result.ok
    assert [(c.command, c.returncode) for c in result.checks] == [(checks[0], 126), (checks[1], 126)]
    assert result.changed == ["outside.txt", "src/app.py"] and result.violations == ["outside.txt"]
    summary = result.summary()
    assert "checks no longer run in the control worker" in summary and "starts the item again" in summary
    # An item without checks has nothing to refuse: the scope decides, as before.
    (dest / "outside.txt").unlink()
    clean = activities.run_verify({"workdir": str(dest), "scope": ["src/"], "checks": []})
    assert clean.ok and clean.note == "" and clean.changed == ["src/app.py"]
    assert not hasattr(activities.verify, "run_checks")  # no in-process runner left to call
