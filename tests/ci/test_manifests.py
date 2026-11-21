"""The ci/ manifests: they parse, images are pinned, names line up, settings are documented."""
import re
from pathlib import Path

import yaml

CI = Path(__file__).resolve().parents[2] / "ci"
PINNED = re.compile(r"^[a-z0-9.-]+(/[a-z0-9._-]+)+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")


def docs(path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def all_docs():
    out = []
    for path in sorted((CI / "manifests").glob("*.yaml")) + sorted((CI / "tekton").glob("*.yaml")):
        out += [(path.name, d) for d in docs(path)]
    return out


def walk_images(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "image" and isinstance(v, str):
                yield v
            else:
                yield from walk_images(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk_images(v)


def test_every_yaml_parses_and_has_kind():
    found = all_docs()
    assert found
    for name, d in found:
        assert d.get("apiVersion") and d.get("kind"), name
        assert d["metadata"].get("name"), name


def test_kustomization_lists_existing_files():
    k = yaml.safe_load((CI / "kustomization.yaml").read_text())
    for res in k["resources"]:
        assert (CI / res).is_file(), res
    listed = {Path(r).name for r in k["resources"]}
    assert listed == {p.name for p in (CI / "manifests").glob("*.yaml")}
    for gen in k["configMapGenerator"]:
        for f in gen["files"]:
            assert (CI / f).is_file(), f


def test_images_pinned_by_tag_and_digest():
    for name, d in all_docs():
        for image in walk_images(d):
            assert image == "$(params.image)" or PINNED.match(image), (name, image)


def test_namespaced_objects_live_in_pac_ci_or_expected_namespaces():
    allowed = {"pac-ci", "kube-system", "tekton-pipelines"}
    for name, d in all_docs():
        ns = d["metadata"].get("namespace")
        if d["kind"] in ("Namespace", "PriorityClass"):
            assert ns is None
        else:
            assert ns in allowed, (name, d["kind"], ns)
        if ns == "kube-system":
            assert d["kind"] in ("Role", "RoleBinding")


def test_pipeline_task_names_and_task_refs():
    tasks = {d["metadata"]["name"]: d for _, d in all_docs() if d["kind"] == "Task"}
    pipeline = next(d for _, d in all_docs() if d["kind"] == "Pipeline")
    assert pipeline["metadata"]["name"] == "pac-pr"
    names = [t["name"] for t in pipeline["spec"]["tasks"]]
    assert names == ["report-start", "checkout", "config", "lint", "tests-merge", "tests-base"]
    assert [t["name"] for t in pipeline["spec"]["finally"]] == ["test-verdict"]
    for t in pipeline["spec"]["tasks"] + pipeline["spec"]["finally"]:
        task = tasks[t["taskRef"]["name"]]
        declared = {p["name"] for p in task["spec"].get("params", [])}
        given = {p["name"] for p in t.get("params", [])}
        assert given == {p for p in declared if "default" not in p}, t["name"]
    assert {r["name"] for r in tasks["pac-ci-verdict"]["spec"]["results"]} == {"summary"}
    assert {r["name"] for r in tasks["pac-ci-lint"]["spec"]["results"]} == {"summary"}
    assert {r["name"] for r in tasks["pac-ci-checkout"]["spec"]["results"]} == {"base-sha", "merge-sha"}


def test_untrusted_steps_get_no_credentials():
    tasks = {d["metadata"]["name"]: d for _, d in all_docs() if d["kind"] == "Task"}
    for name in ("pac-ci-config", "pac-ci-lint", "pac-ci-tests"):
        text = yaml.safe_dump(tasks[name])
        assert "pac-ci-gitea" not in text and "GITEA_TOKEN" not in text, name
    sa = next(d for _, d in all_docs() if d["kind"] == "ServiceAccount" and d["metadata"]["name"] == "pac-ci-runner")
    assert sa["automountServiceAccountToken"] is False


def test_configmap_keys_documented():
    readme = (CI / "README.md").read_text()
    keys = {"GITEA_URL", "GITEA_PUBLIC_URL", "DASHBOARD_URL", "STATUS_PREFIX", "LABEL_PREFIX", "K8S_LABEL_PREFIX",
            "REPOS", "POLL_SECONDS", "KEEP_COMPLETED", "PIPELINE_TIMEOUT", "MAX_ACTIVE", "BASE_BRANCHES",
            "WORKSPACE_SIZE", "STORAGE_CLASS", "SELINUX_LEVEL"}
    used = set()
    for script in (CI / "scripts").glob("*.py"):
        used |= set(re.findall(r'get\("([A-Z_]+)"', script.read_text()))
        used |= set(re.findall(r'setting\("([A-Z_]+)"', script.read_text()))
    used -= {"KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "NAMESPACE", "GITEA_TOKEN", "W", "HEAD_SHA",
             "REPO", "PR_NUMBER", "BASE_REF", "SHA", "CONTEXT", "TARGET_URL", "SUMMARY_RESULT"}
    assert used <= keys, used - keys
    for key in keys:
        assert f"`{key}`" in readme, key


def test_no_environment_specific_data():
    # Host addresses (not CIDR ranges) and LAN-only domain names belong in the inventory.
    banned = re.compile(r"\b(?:10(?:\.\d+){3}|192\.168(?:\.\d+){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d+){2})(?![\d/])"
                        r"|\.lan\b|\.local\b")
    for path in CI.rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            assert not banned.search(path.read_text()), path


def test_tekton_override_patches():
    import json
    flags = json.loads((CI / "tekton" / "feature-flags.patch.json").read_text())
    assert flags == {"data": {"coschedule": "disabled"}}
    sched = json.loads((CI / "tekton" / "scheduling.patch.json").read_text())
    spec = sched["spec"]["template"]["spec"]
    assert spec["priorityClassName"] == "pac-ci-control"
    toleration = {"key": "node.kubernetes.io/disk-pressure", "operator": "Exists", "effect": "NoSchedule"}
    assert toleration in spec["tolerations"]
    script = (CI / "tekton" / "apply-overrides.sh").read_text()
    assert "--server-side" not in script.split("set -eu", 1)[1]
