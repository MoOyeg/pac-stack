"""Keep k3s local-path cleanup schedulable under DiskPressure.

When the node reports DiskPressure it is tainted node.kubernetes.io/disk-pressure
(NoSchedule). The local-path provisioner deletes a released volume's directory
with a short-lived helper pod; without a toleration that pod cannot be scheduled,
so deleting old CI workspace PVCs cannot free the disk that caused the pressure.

k3s's packaged manifest (local-storage.yaml) owns the kube-system ConfigMap
local-path-config and the Deployment local-path-provisioner, and re-applies them
when k3s starts, which removes such changes. This guard restores, and only
restores, scheduling fields:
  - helperPod.yaml: priorityClassName system-node-critical and a disk-pressure
    toleration; image, security context and every other field are kept;
  - the provisioner Deployment: the same toleration and priority class.
Changes are JSON patches guarded by resourceVersion (and the old helper text).
A custom priority class or helper YAML outside the supported subset stops the
guard without changes. Default is a dry run; the CronJob passes --apply.
"""
import argparse
import copy
import datetime
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pacci

NS = "kube-system"
CONFIGMAP, DEPLOYMENT, KEY = "local-path-config", "local-path-provisioner", "helperPod.yaml"
PRIORITY = "system-node-critical"
TOLERATION = {"key": "node.kubernetes.io/disk-pressure", "operator": "Exists", "effect": "NoSchedule"}


class Refuse(Exception):
    """The current state needs an operator decision; nothing is changed."""


# ---- a strict YAML subset: block mappings and sequences, plain and quoted scalars ----
AMBIGUOUS = re.compile(r"(?i)(y|n|yes|no|on|off)")
INT = re.compile(r"-?(0|[1-9][0-9]*)")


def _strip_comment(line):
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _scalar(text):
    if text in ("{}", "[]"):
        return {} if text == "{}" else []
    if text.startswith('"'):
        try:
            value = json.loads(text)
        except ValueError:
            raise Refuse(f"unsupported double-quoted scalar: {text[:60]}") from None
        if not isinstance(value, str):
            raise Refuse(f"unsupported scalar: {text[:60]}")
        return value
    if text.startswith("'"):
        if len(text) < 2 or not text.endswith("'") or "'" in text[1:-1].replace("''", ""):
            raise Refuse(f"unsupported single-quoted scalar: {text[:60]}")
        return text[1:-1].replace("''", "'")
    if INT.fullmatch(text):
        return int(text)
    if text[0] in "&*!|>{[%@`,?-" or ": " in text:
        raise Refuse(f"unsupported YAML construct: {text[:60]}")
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if text in ("null", "Null", "NULL", "~"):
        return None
    if AMBIGUOUS.fullmatch(text):
        raise Refuse(f"ambiguous YAML 1.1 boolean: {text}")
    if re.fullmatch(r"[-+]?(\.\d+|\d+(\.\d*)?)([eE][-+]?\d+)?|0[xo][0-9a-fA-F]+|[-+]?\.(inf|nan)", text, re.IGNORECASE):
        raise Refuse(f"unsupported numeric scalar: {text}")
    return text


def _split_key(content):
    """(key, rest) for a `key: value` line, or None."""
    if content[0] in "'\"":
        end = content.find(content[0], 1)
        while content[0] == "'" and end != -1 and content[end + 1:end + 2] == "'":
            end = content.find("'", end + 2)
        if end == -1 or content[end + 1:end + 2] != ":" or content[end + 2:end + 3] not in ("", " "):
            return None
        return _scalar(content[:end + 1]), content[end + 2:].strip()
    m = re.match(r"([^\s:#'\"{}\[\],&*!|>%@`][^:#]*?)\s*:(?:\s+|$)(.*)$", content)
    if not m:
        return None
    return m.group(1), m.group(2).strip()


def _is_item(content):
    return content == "-" or content.startswith("- ")


def _block(lines, i, indent):
    return (_seq if _is_item(lines[i][1]) else _map)(lines, i, indent)


def _map(lines, i, indent):
    out = {}
    while i < len(lines) and lines[i][0] == indent and not _is_item(lines[i][1]):
        split = _split_key(lines[i][1])
        if split is None:
            raise Refuse(f"unsupported line: {lines[i][1][:60]}")
        key, rest = split
        if not isinstance(key, str) or key in out:
            raise Refuse(f"unsupported or duplicate key: {key!r}")
        if rest:
            out[key], i = _scalar(rest), i + 1
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else None
        if nxt and (nxt[0] > indent or (nxt[0] == indent and _is_item(nxt[1]))):
            out[key], i = _block(lines, i + 1, nxt[0])
        else:
            out[key], i = None, i + 1
    if i < len(lines) and lines[i][0] > indent:
        raise Refuse(f"unexpected indentation: {lines[i][1][:60]}")
    return out, i


def _seq(lines, i, indent):
    out = []
    while i < len(lines) and lines[i][0] == indent and _is_item(lines[i][1]):
        content = lines[i][1]
        rest = content[1:].lstrip(" ")
        if not rest:
            if i + 1 >= len(lines) or lines[i + 1][0] <= indent:
                out.append(None)
                i += 1
                continue
            value, i = _block(lines, i + 1, lines[i + 1][0])
        elif _is_item(rest) or _split_key(rest) is not None:
            offset = indent + len(content) - len(rest)
            lines[i] = (offset, rest)
            value, i = _block(lines, i, offset)
        else:
            value, i = _scalar(rest), i + 1
        out.append(value)
    return out, i


def parse_yaml_subset(text):
    """Parse one YAML document of block mappings, block sequences and simple scalars;
    JSON is accepted as is. Anything else raises Refuse."""
    if text.lstrip().startswith("{"):
        try:
            return json.loads(text)
        except ValueError:
            raise Refuse("helperPod.yaml is neither valid JSON nor supported YAML") from None
    lines = []
    for raw in text.splitlines():
        body = _strip_comment(raw)
        if not body.strip():
            continue
        lead = body[:len(body) - len(body.lstrip())]
        if "\t" in lead:
            raise Refuse("tab indentation")
        if body.strip() in ("---", "...") and not lines:
            continue
        if body.strip() in ("---", "..."):
            raise Refuse("more than one YAML document")
        lines.append((len(lead), body.strip()))
    if not lines:
        raise Refuse("empty document")
    value, i = _block(lines, 0, lines[0][0])
    if i != len(lines):
        raise Refuse(f"unparsed content: {lines[i][1][:60]}")
    return value


# ---- the transform ----
def covers(t):
    return (t.get("operator") == "Exists" and t.get("key", "") in ("", TOLERATION["key"])
            and t.get("effect", "") in ("", "NoSchedule"))


def scheduling(spec):
    """The pod spec with the disk-pressure toleration and system-node-critical priority."""
    result = copy.deepcopy(spec or {})
    tolerations = result.get("tolerations")
    if tolerations is None:
        tolerations = result["tolerations"] = []
    if not isinstance(tolerations, list):
        raise Refuse("tolerations is not a list")
    if not any(isinstance(t, dict) and covers(t) for t in tolerations):
        tolerations.append(dict(TOLERATION))
    priority = result.get("priorityClassName")
    if priority not in (None, "", PRIORITY):
        raise Refuse(f"custom priority class {priority!r}; operator decision required")
    result["priorityClassName"] = PRIORITY
    return result


def plan(configmap, deployment):
    """The patches that restore scheduling: {'configmap': ops|None, 'deployment': ops|None, 'restart': bool}."""
    original = (configmap.get("data") or {}).get(KEY)
    if not isinstance(original, str):
        raise Refuse(f"{CONFIGMAP} has no {KEY}")
    pod = parse_yaml_subset(original)
    if not isinstance(pod, dict) or pod.get("kind") != "Pod" or not isinstance(pod.get("spec"), dict):
        raise Refuse(f"{KEY} is not a Pod")
    desired = dict(pod, spec=scheduling(pod["spec"]))
    cm_ops = None
    if desired != pod:
        version = configmap["metadata"]["resourceVersion"]
        cm_ops = [{"op": "test", "path": "/metadata/resourceVersion", "value": version},
                  {"op": "test", "path": f"/data/{KEY}", "value": original},
                  {"op": "replace", "path": f"/data/{KEY}", "value": json.dumps(desired, indent=2) + "\n"}]
    spec = deployment["spec"]["template"]["spec"]
    new_spec = scheduling(spec)
    dep_ops = None
    if new_spec != spec:
        dep_ops = [{"op": "test", "path": "/metadata/resourceVersion",
                    "value": deployment["metadata"]["resourceVersion"]}]
        for field in ("tolerations", "priorityClassName"):
            if new_spec.get(field) != spec.get(field):
                dep_ops.append({"op": "replace" if field in spec else "add",
                                "path": f"/spec/template/spec/{field}", "value": new_spec[field]})
    return {"configmap": cm_ops, "deployment": dep_ops, "restart": cm_ops is not None and dep_ops is None}


def main(argv=None, kube=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    kube = kube or pacci.Kube()
    cm_path = f"/api/v1/namespaces/{NS}/configmaps/{CONFIGMAP}"
    dep_path = f"/apis/apps/v1/namespaces/{NS}/deployments/{DEPLOYMENT}"
    try:
        patches = plan(kube.call(cm_path), kube.call(dep_path))
    except Refuse as exc:
        print(json.dumps({"mode": "refused", "reason": str(exc)}), flush=True)
        return 2
    print(json.dumps({"mode": "apply" if args.apply else "dry-run",
                      "helper_scheduling_drift": patches["configmap"] is not None,
                      "provisioner_scheduling_drift": patches["deployment"] is not None}), flush=True)
    jp = "application/json-patch+json"
    suffix = "" if args.apply else "?dryRun=All"
    if patches["configmap"]:
        kube.call(cm_path + suffix, "PATCH", patches["configmap"], jp)
    if patches["deployment"]:
        kube.call(dep_path + suffix, "PATCH", patches["deployment"], jp)
    if patches["restart"]:
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {"spec": {"template": {"metadata": {"annotations": {"pac-ci.dev/restartedAt": stamp}}}}}
        kube.call(dep_path + suffix, "PATCH", body, "application/merge-patch+json")
    if args.apply and (patches["configmap"] or patches["deployment"]):
        print("cleanup scheduling restored", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
