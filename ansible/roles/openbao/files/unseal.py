#!/usr/bin/python3
"""Unseal the local OpenBao with the key in /etc/pac-stack/openbao/init.json (boot unit)."""
import json
import sys
import time
import urllib.error
import urllib.request

addr = sys.argv[1].rstrip("/")


def call(method, path, body=None):
    req = urllib.request.Request(addr + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}


for _ in range(60):
    try:
        status, health = call("GET", "/v1/sys/health")
    except OSError:
        time.sleep(2)
        continue
    if status == 503:
        key = json.load(open("/etc/pac-stack/openbao/init.json"))["keys"][0]
        status, body = call("PUT", "/v1/sys/unseal", {"key": key})
        print("unsealed" if not body.get("sealed", True) else f"unseal failed ({status})")
        sys.exit(0 if not body.get("sealed", True) else 1)
    if status in (200, 429, 472, 473):
        print("already unsealed")
        sys.exit(0)
    if status == 501:
        print("not initialized; run the deployer")
        sys.exit(1)
    time.sleep(2)
sys.exit("OpenBao did not answer")
