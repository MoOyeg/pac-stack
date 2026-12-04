"""pac.attempt.reap_abandoned with a stand-in Podman: startup cleanup removes only PAC's
abandoned attempt resources (containers, proxies, networks) and keeps a live attempt's, a
young one's, and anything PAC did not label and name as an attempt's. The real thing:
test_pac_attempt_reap_integration.py."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pac import attempt, attempt_egress, sandbox

NOW = 2_000_000_000.0
OLD, YOUNG = NOW - 600, NOW - 10
OLD_TEXT, YOUNG_TEXT = "2033-05-18T03:23:20.123456789Z", "2033-05-18T03:33:10Z"  # NOW - 600, NOW - 10


class FakePodman:
    """Containers and networks with labels; `ps` and `network ls` honour the label filters."""

    def __init__(self):
        self.containers, self.networks, self.stuck, self.calls = {}, {}, set(), []

    def container(self, name, kind, *, running=True, created=OLD, attempt_of=None, **labels):
        tags = {"pac.sandbox": "1", **({"pac.kind": kind} if kind else {}), **labels}
        if attempt_of:
            tags["pac.attempt"] = attempt_of
        self.containers[name] = {"Names": [name], "State": "running" if running else "exited",
                                 "Created": created, "Labels": tags}

    def network(self, name, *, created=OLD_TEXT, attempt_of=None, pac=True, **labels):
        tags = {"pac.sandbox": "1", "pac.kind": "attempt-net", **labels} if pac else dict(labels)
        if attempt_of:
            tags["pac.attempt"] = attempt_of
        self.networks[name] = {"name": name, "created": created, "labels": tags}

    def path(self, container, **kw):
        """An attempt's proxy and network, as pac.attempt_egress names and labels them."""
        net, _bridge, proxy = attempt_egress.names(container)
        created = kw.pop("created", OLD)
        self.container(proxy, "attempt-proxy", created=created, attempt_of=container, **kw)
        self.network(net, created=OLD_TEXT if created == OLD else YOUNG_TEXT, attempt_of=container, **kw)
        return net, proxy

    def _podman(self, *args, timeout=60):
        self.calls.append(args)

        def done(code=0, out=""):
            return subprocess.CompletedProcess(args, code, out, "busy" if code else "")

        filters = [args[i + 1].removeprefix("label=") for i, a in enumerate(args) if a == "--filter"]

        def matches(labels):
            return all(labels.get(f.split("=", 1)[0]) == f.split("=", 1)[1] for f in filters)

        if args[0] == "ps":
            return done(out=json.dumps([c for c in self.containers.values() if matches(c["Labels"])]))
        if args[:2] == ("network", "ls"):
            return done(out=json.dumps([n for n in self.networks.values() if matches(n["labels"])]))
        if args[:2] == ("network", "exists"):
            return done(0 if args[2] in self.networks else 1)
        if args[:2] == ("network", "rm"):
            if args[-1] in self.stuck:
                return done(2)
            self.networks.pop(args[-1], None)
            return done()
        raise AssertionError(args)

    def remove_for_sure(self, name):
        if name in self.stuck:
            raise sandbox.SandboxError(f"podman rm {name} failed")
        self.containers.pop(name, None)


def reap(fake, **kw):
    return attempt.reap_abandoned(fake, now=lambda: NOW, **kw)


def test_startup_keeps_live_and_young_attempts_and_removes_abandoned_ones():
    fake = FakePodman()
    # Live: running, however old, with its path.
    fake.container("pac-attempt-r1-implement", "attempt")
    live_net, live_proxy = fake.path("pac-attempt-r1-implement")
    # Abandoned: an exited attempt, old, with its path.
    fake.container("pac-attempt-r2-implement", "attempt", running=False)
    dead_net, dead_proxy = fake.path("pac-attempt-r2-implement")
    # Young: exited (or only created) a moment ago: may still be starting.
    fake.container("pac-attempt-r3-implement", "attempt", running=False, created=YOUNG)
    young_net, young_proxy = fake.path("pac-attempt-r3-implement")
    # A path being provisioned (no attempt container yet), and an old orphan path.
    prov_net, prov_proxy = fake.path("pac-attempt-r4-implement", created=YOUNG)
    orphan_net, orphan_proxy = fake.path("pac-attempt-r5-implement")
    # Made before paths were labelled with their attempt: old, so abandoned.
    fake.container("pac-attempt-r6-implement-egress", "attempt-proxy")
    fake.network("pac-att-r6-implement-00000000")

    removed = reap(fake)
    assert set(removed) == {"pac-attempt-r2-implement", dead_net, dead_proxy, orphan_net, orphan_proxy,
                            "pac-attempt-r6-implement-egress", "pac-att-r6-implement-00000000"}
    for kept in ("pac-attempt-r1-implement", live_proxy, "pac-attempt-r3-implement", young_proxy, prov_proxy):
        assert kept in fake.containers, kept
    for kept in (live_net, young_net, prov_net):
        assert kept in fake.networks, kept


def test_only_what_pac_labelled_and_named_as_an_attempts_is_touched():
    fake = FakePodman()
    fake.container("pac-sandbox-r1-implement-0", "")  # a check container: Sandbox.reap's, not this
    fake.container("someone-else", "attempt", running=False)  # labelled, but not named as an attempt
    fake.container("pac-attempt-x-egress-not", "attempt-proxy", running=False)  # not named as a proxy
    fake.containers["pac-attempt-r9-implement"] = {"Names": ["pac-attempt-r9-implement"], "State": "exited",
                                                    "Created": OLD, "Labels": {"pac.kind": "attempt"}}  # no pac.sandbox
    fake.network("pac-att-foreign-00000000", pac=False)  # named as one, not labelled
    fake.network("other-net")  # labelled, not named as one
    assert reap(fake) == []
    assert len(fake.containers) == 4 and len(fake.networks) == 2


def test_a_restarted_launcher_removes_its_previous_instances_attempts_even_running(tmp_path):
    fake = FakePodman()
    lock = attempt.LauncherLock("w1", directory=tmp_path)
    with lock.acquire():
        _, prior = lock.identity()
    with lock.acquire():
        _, current = lock.identity()
        for run, owner, instance in (("a", "w1", prior), ("b", "w1", current), ("c", "w2", "other")):
            container = f"pac-attempt-{run}-implement"
            labels = {"pac.owner": owner, "pac.instance": instance}
            fake.container(container, "attempt", created=YOUNG, **labels)
            fake.path(container, created=YOUNG, **labels)
        removed = reap(fake, ownership=lock)
    net_a, _bridge, proxy_a = attempt_egress.names("pac-attempt-a-implement")
    assert set(removed) == {"pac-attempt-a-implement", proxy_a, net_a}
    assert {"pac-attempt-b-implement", "pac-attempt-c-implement"} <= set(fake.containers)


def test_without_the_lock_an_owned_exited_attempt_is_kept_for_its_launcher(tmp_path):
    """The race: a live launcher's attempt has just exited (created long ago) and the launcher
    is still collecting its result when the sandbox worker restarts. The worker must leave it,
    its proxy and its network; only the owner's next start judges them."""
    fake = FakePodman()
    labels = {"pac.owner": "w1", "pac.instance": "current"}
    fake.container("pac-attempt-a-implement", "attempt", running=False, **labels)
    net, proxy = fake.path("pac-attempt-a-implement", **labels)
    assert reap(fake) == []
    assert {"pac-attempt-a-implement", proxy} <= set(fake.containers) and net in fake.networks

    # Another owner's launcher, holding its own lock, keeps them too: not its to judge.
    with attempt.LauncherLock("w2", directory=tmp_path).acquire() as other:
        assert reap(fake, ownership=other) == []
    # The owner's next instance removes them.
    with attempt.LauncherLock("w1", directory=tmp_path).acquire() as w1:
        assert set(reap(fake, ownership=w1)) == {"pac-attempt-a-implement", proxy, net}


def test_reaping_by_owner_requires_the_currently_held_lock(tmp_path):
    fake = FakePodman()
    lock = attempt.LauncherLock("w1", directory=tmp_path)
    launcher = attempt.AttemptLauncher(fake, "img", ownership=lock)
    with lock.acquire():
        assert launcher.reap() == []
    fake.calls.clear()
    with pytest.raises(sandbox.SandboxError, match="is not held"):
        launcher.reap()
    assert fake.calls == []


def test_without_an_owner_no_running_attempt_is_removed():
    fake = FakePodman()
    fake.container("pac-attempt-a-implement", "attempt", **{"pac.owner": "w1", "pac.instance": "old"})
    fake.path("pac-attempt-a-implement", **{"pac.owner": "w1", "pac.instance": "old"})
    assert reap(fake) == []


def test_a_resource_that_will_not_go_is_named_and_the_rest_still_go():
    fake = FakePodman()
    fake.container("pac-attempt-r2-implement", "attempt", running=False)
    net, proxy = fake.path("pac-attempt-r2-implement")
    fake.stuck = {proxy}
    with pytest.raises(sandbox.SandboxError, match=proxy):
        reap(fake)
    assert "pac-attempt-r2-implement" not in fake.containers and net not in fake.networks


def test_created_times_are_read_as_podman_writes_them():
    assert attempt_egress.created_at(OLD_TEXT) == pytest.approx(NOW - 600, abs=1)
    assert attempt_egress.created_at("2033-05-18T03:23:20+00:00") == pytest.approx(NOW - 600, abs=1)
    assert attempt_egress.created_at("yesterday") == 0.0  # unreadable counts as old


def test_the_launcher_labels_what_it_makes_with_its_owner_and_instance(tmp_path):
    sb = sandbox.Sandbox(image="i", runs_dir=str(tmp_path), runs_host_dir="/srv/runs")
    lock = attempt.LauncherLock("w1", directory=tmp_path)
    with lock.acquire():
        launcher = attempt.AttemptLauncher(sb, "img", ownership=lock)
        assert launcher.labels() == ("pac.owner=w1", f"pac.instance={lock.identity()[1]}")
    assert attempt.AttemptLauncher(sb, "img").labels() == ()
    with pytest.raises(ValueError, match="owner"):
        attempt.LauncherLock("a b", directory=tmp_path)
