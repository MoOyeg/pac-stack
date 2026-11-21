"""storage_guard.py: the YAML subset reader and the scheduling transform."""
import json

import pytest
import storage_guard as g

K3S_HELPER = """apiVersion: v1
kind: Pod
metadata:
  name: helper-pod
spec:
  containers:
  - name: helper-pod
    image: "rancher/mirrored-library-busybox:1.38.0"
    imagePullPolicy: IfNotPresent
    securityContext:
      seLinuxOptions:
        level: s0-s0:c0.c1023
"""


def cm(text, rv="10"):
    return {"metadata": {"resourceVersion": rv}, "data": {"helperPod.yaml": text}}


def dep(spec, rv="20"):
    return {"metadata": {"resourceVersion": rv}, "spec": {"template": {"spec": spec}}}


K3S_DEP = {"priorityClassName": "system-node-critical",
           "tolerations": [{"key": "CriticalAddonsOnly", "operator": "Exists"},
                           {"key": "node-role.kubernetes.io/control-plane", "operator": "Exists",
                            "effect": "NoSchedule"}],
           "containers": [{"name": "local-path-provisioner"}]}


def test_parses_the_k3s_helper_pod():
    pod = g.parse_yaml_subset(K3S_HELPER)
    c = pod["spec"]["containers"][0]
    assert c["image"] == "rancher/mirrored-library-busybox:1.38.0"
    assert c["securityContext"]["seLinuxOptions"]["level"] == "s0-s0:c0.c1023"


def test_parser_scalars_comments_and_nesting():
    doc = g.parse_yaml_subset("""---
a: 1   # comment
b: 'it''s'
c: "x#y"
d:
  - 2
  - k: v
    n: true
  -
    - nested
e: {}
f: ~
""")
    assert doc == {"a": 1, "b": "it's", "c": "x#y", "d": [2, {"k": "v", "n": True}, ["nested"]], "e": {}, "f": None}


@pytest.mark.parametrize("text", [
    "a: &x 1\nb: *x\n", "a: [1, 2]\n", "a: |\n  text\n", "a: yes\n", "a: 0755\n", "a: 1.5\n",
    "a: 1\n---\nb: 2\n", "a: 1\na: 2\n", "a:\n\t- x\n", "a: !!str 1\n", "a: 1\n   b: 2\n",
])
def test_parser_refuses_what_it_does_not_support(text):
    with pytest.raises(g.Refuse):
        g.parse_yaml_subset(text)


def test_json_helper_is_accepted():
    assert g.parse_yaml_subset('{"kind": "Pod", "spec": {}}') == {"kind": "Pod", "spec": {}}


def test_scheduling_adds_toleration_and_priority_only():
    spec = {"containers": [{"name": "x"}], "tolerations": [{"key": "a", "operator": "Exists"}]}
    out = g.scheduling(spec)
    assert out["priorityClassName"] == "system-node-critical"
    assert out["tolerations"] == spec["tolerations"] + [g.TOLERATION]
    assert out["containers"] == spec["containers"]
    assert g.scheduling(out) == out
    assert g.scheduling({"tolerations": [{"operator": "Exists"}]})["tolerations"] == [{"operator": "Exists"}]


def test_custom_priority_refused():
    with pytest.raises(g.Refuse):
        g.scheduling({"priorityClassName": "low"})


def test_plan_restores_k3s_defaults_preserving_other_fields():
    p = g.plan(cm(K3S_HELPER), dep(K3S_DEP))
    ops = p["configmap"]
    assert ops[0] == {"op": "test", "path": "/metadata/resourceVersion", "value": "10"}
    assert ops[1] == {"op": "test", "path": "/data/helperPod.yaml", "value": K3S_HELPER}
    new = json.loads(ops[2]["value"])
    assert new["spec"]["priorityClassName"] == "system-node-critical"
    assert new["spec"]["tolerations"] == [g.TOLERATION]
    assert new["spec"]["containers"] == g.parse_yaml_subset(K3S_HELPER)["spec"]["containers"]
    dops = p["deployment"]
    assert dops[0] == {"op": "test", "path": "/metadata/resourceVersion", "value": "20"}
    assert dops[1]["op"] == "replace" and dops[1]["path"] == "/spec/template/spec/tolerations"
    assert dops[1]["value"][-1] == g.TOLERATION and len(dops) == 2
    assert p["restart"] is False


def test_plan_is_a_no_op_once_restored():
    p = g.plan(cm(K3S_HELPER), dep(K3S_DEP))
    restored_cm = cm(p["configmap"][2]["value"])
    restored_dep = dep(g.scheduling(K3S_DEP))
    assert g.plan(restored_cm, restored_dep) == {"configmap": None, "deployment": None, "restart": False}


def test_helper_only_drift_restarts_the_provisioner():
    p = g.plan(cm(K3S_HELPER), dep(g.scheduling(K3S_DEP)))
    assert p["configmap"] and p["deployment"] is None and p["restart"] is True


def test_not_a_pod_refused():
    with pytest.raises(g.Refuse):
        g.plan(cm("kind: Service\nspec: {}\n"), dep(K3S_DEP))


class FakeKube:
    def __init__(self, objects):
        self.objects, self.calls = objects, []

    def call(self, path, method="GET", body=None, content_type="application/json"):
        self.calls.append((path, method, content_type))
        return self.objects[path] if method == "GET" else {}


def test_main_dry_run_uses_server_dry_run(capsys):
    objs = {"/api/v1/namespaces/kube-system/configmaps/local-path-config": cm(K3S_HELPER),
            "/apis/apps/v1/namespaces/kube-system/deployments/local-path-provisioner": dep(K3S_DEP)}
    kube = FakeKube(objs)
    assert g.main([], kube=kube) == 0
    patches = [c for c in kube.calls if c[1] == "PATCH"]
    assert patches and all(c[0].endswith("?dryRun=All") for c in patches)
    kube = FakeKube(objs)
    assert g.main(["--apply"], kube=kube) == 0
    assert all("dryRun" not in c[0] for c in kube.calls)


def test_main_refusal_changes_nothing():
    objs = {"/api/v1/namespaces/kube-system/configmaps/local-path-config": cm("a: [1]\n"),
            "/apis/apps/v1/namespaces/kube-system/deployments/local-path-provisioner": dep(K3S_DEP)}
    kube = FakeKube(objs)
    assert g.main(["--apply"], kube=kube) == 2
    assert all(c[1] == "GET" for c in kube.calls)
