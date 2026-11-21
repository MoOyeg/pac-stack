#!/usr/bin/python3
"""pac-stack secret store: keep each secret once, hand it to containers as a Podman secret.

  secret ensure NAME [--bytes N] [--password]
                                     generate NAME if it isn't stored yet (--password: also
                                     upper, lower, digit and symbol, for password policies)
  secret put NAME                    store the value read from stdin (replaces)
  secret get NAME                    print the stored value
  secret has NAME                    exit 0 if stored, 1 if not
  secret compose NAME TEMPLATE       a Podman secret made from stored ones: {other_name}
  secret sync NAME                   (re)create the Podman secret from the stored value
  secret renew                       renew the OpenBao deployer token (periodic token)

The store is OpenBao (kv v2 at pac-stack/<NAME>, with the deployer token in
/etc/pac-stack/openbao/deployer-token) when /etc/pac-stack/secrets.conf says
backend=openbao, else /etc/pac-stack/secrets/<NAME> (root, 0600). Containers never read
the store: every change is copied into Podman's secret store as pac-<NAME>. Values are
never printed except by `get`.
"""

import json
import os
import secrets
import string
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ETC = Path("/etc/pac-stack")
NAME_OK = set(string.ascii_lowercase + string.digits + "_")


def conf() -> dict:
    out = {"backend": "file", "addr": "http://127.0.0.1:8200", "mount": "pac-stack"}
    path = ETC / "secrets.conf"
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                out[key.strip()] = value.strip()
    return out


class FileStore:
    def __init__(self):
        self.dir = ETC / "secrets"
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def get(self, name):
        path = self.dir / name
        return path.read_text() if path.exists() else None

    def put(self, name, value):
        tmp = self.dir / f".{name}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(value)
        tmp.replace(self.dir / name)


class BaoStore:
    def __init__(self, c):
        self.addr, self.mount = c["addr"].rstrip("/"), c["mount"]
        self.token = (ETC / "openbao" / "deployer-token").read_text().strip()

    def _call(self, method, path, body=None):
        req = urllib.request.Request(f"{self.addr}/v1/{self.mount}/data/{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"X-Vault-Token": self.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")

    def get(self, name):
        try:
            return self._call("GET", name)["data"]["data"]["value"]
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise SystemExit(f"openbao: reading {name}: HTTP {exc.code}") from None

    def renew(self):
        req = urllib.request.Request(f"{self.addr}/v1/auth/token/renew-self", method="POST", data=b"{}",
                                     headers={"X-Vault-Token": self.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())["auth"]["lease_duration"]

    def put(self, name, value):
        try:
            self._call("POST", name, {"data": {"value": value}})
        except urllib.error.HTTPError as exc:
            raise SystemExit(f"openbao: writing {name}: HTTP {exc.code}") from None


def store():
    c = conf()
    return BaoStore(c) if c["backend"] == "openbao" else FileStore()


def podman_value(name):
    r = subprocess.run(["podman", "secret", "inspect", "--showsecret", "--format", "{{.SecretData}}", f"pac-{name}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return r.stdout[:-1] if r.stdout.endswith("\n") else r.stdout  # --format adds a newline


def podman_set(name, value) -> bool:
    if podman_value(name) == value:
        return False
    subprocess.run(["podman", "secret", "create", "--replace", f"pac-{name}", "-"], input=value, text=True,
                   check=True, capture_output=True)
    return True


def check(name):
    if not name or set(name) - NAME_OK:
        raise SystemExit(f"bad secret name {name!r} (lowercase letters, digits, _)")


def main(argv):
    if argv[:1] == ["renew"]:
        s = store()
        if isinstance(s, BaoStore):
            print(f"renewed for {s.renew()} s")
        return
    if len(argv) < 2:
        raise SystemExit(__doc__)
    cmd, name = argv[0], argv[1]
    check(name)
    s = store()
    if cmd == "ensure":
        opts = argv[2:]
        nbytes = int(opts[opts.index("--bytes") + 1]) if "--bytes" in opts else 32
        value = s.get(name)
        changed = value is None
        if changed:
            value = secrets.token_urlsafe(nbytes)
            if "--password" in opts:
                value += "-Aa1"
            s.put(name, value)
        changed = podman_set(name, value) or changed
        print("changed" if changed else "ok")
    elif cmd == "put":
        value = sys.stdin.read().rstrip("\n")
        changed = s.get(name) != value
        if changed:
            s.put(name, value)
        changed = podman_set(name, value) or changed
        print("changed" if changed else "ok")
    elif cmd == "get":
        value = s.get(name)
        if value is None:
            raise SystemExit(f"{name}: not stored")
        sys.stdout.write(value)
    elif cmd == "has":
        sys.exit(0 if s.get(name) is not None else 1)
    elif cmd == "compose":
        template = argv[2]
        values = {}
        for part in string.Formatter().parse(template):
            if part[1]:
                check(part[1])
                v = s.get(part[1])
                if v is None:
                    raise SystemExit(f"{name}: {part[1]} is not stored")
                values[part[1]] = v
        print("changed" if podman_set(name, template.format(**values)) else "ok")
    elif cmd == "sync":
        value = s.get(name)
        if value is None:
            raise SystemExit(f"{name}: not stored")
        print("changed" if podman_set(name, value) else "ok")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
