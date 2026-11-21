"""Shared helpers for the pac-ci in-cluster scripts (standard library only).

Kubernetes is reached with the pod's service-account token; Gitea with the CI
bot's token. Settings come from the pac-ci-config ConfigMap as environment
variables (see ci/README.md).
"""
import hashlib
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

SA = "/var/run/secrets/kubernetes.io/serviceaccount"
SHA_RE = re.compile(r"[0-9a-f]{40}")
LABEL_VALUE_RE = re.compile(r"(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?")
TRIGGERS = ("poll", "rerun", "infra-retry")


def setting(name, default=""):
    value = os.environ.get(name, "").strip()
    return value or default


def required(name):
    value = setting(name)
    if not value:
        sys.exit(f"{name} is not set")
    return value


def namespace():
    path = f"{SA}/namespace"
    if os.path.exists(path):
        with open(path) as stream:
            return stream.read().strip()
    return setting("NAMESPACE", "pac-ci")


def label_key(name, prefix=None):
    """`<K8S_LABEL_PREFIX>/<name>`; the prefix defaults to pac-ci.dev."""
    prefix = (prefix if prefix is not None else setting("K8S_LABEL_PREFIX", "pac-ci.dev")).rstrip("/")
    return f"{prefix}/{name}"


def label_value(text, limit=63):
    """A valid label value: invalid characters become '-', and an over-long value is
    cut and given a short hash so distinct inputs stay distinct."""
    value = re.sub(r"[^A-Za-z0-9_.-]", "-", text)
    if len(value) > limit:
        digest = hashlib.sha1(text.encode()).hexdigest()[:8]
        value = value[:limit - 9] + "-" + digest
    value = value.strip("-_.")
    return value if LABEL_VALUE_RE.fullmatch(value) else hashlib.sha1(text.encode()).hexdigest()[:12]


def repo_label(repo):
    """owner/repo as a label value: owner--repo."""
    return label_value(repo.replace("/", "--", 1))


def name_slug(repo, limit=20):
    """The repository name, lower-case and DNS-safe, for PipelineRun names."""
    name = repo.split("/", 1)[-1].lower()
    return re.sub(r"[^a-z0-9-]", "-", name)[:limit].strip("-") or "repo"


def parse_duration(text, default_seconds=7200):
    """'2h', '90m', '1h30m', '45s' or a bare number of seconds -> seconds."""
    text = (text or "").strip().lower()
    if not text:
        return default_seconds
    if text.isdigit():
        return int(text)
    parts = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text)
    if not parts or not any(parts.groups()):
        raise ValueError(f"not a duration: {text!r}")
    h, m, s = (int(g or 0) for g in parts.groups())
    return h * 3600 + m * 60 + s


def go_duration(seconds):
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    return f"{h}h{m}m{s}s"


def request(url, method="GET", body=None, headers=None, context=None, content_type="application/json",
            timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Accept": "application/json", **({"Content-Type": content_type} if data else {}), **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def finished(run):
    """'True' or 'False' once the Succeeded condition is final, else None."""
    conds = (run.get("status") or {}).get("conditions") or []
    return next((c.get("status") for c in conds
                 if c.get("type") == "Succeeded" and c.get("status") in ("True", "False")), None)


class Kube:
    """The Kubernetes API with this pod's service account."""

    def __init__(self, ns=None):
        host = required("KUBERNETES_SERVICE_HOST")
        port = setting("KUBERNETES_SERVICE_PORT", "443")
        if ":" in host:
            host = f"[{host}]"
        self.base = f"https://{host}:{port}"
        self.context = ssl.create_default_context(cafile=f"{SA}/ca.crt")
        with open(f"{SA}/token") as stream:
            self.auth = {"Authorization": f"Bearer {stream.read().strip()}"}
        self.ns = ns or namespace()

    def call(self, path, method="GET", body=None, content_type="application/json"):
        return request(self.base + path, method, body, self.auth, self.context, content_type)

    def tekton(self, kind, name="", selector=None):
        path = f"/apis/tekton.dev/v1/namespaces/{self.ns}/{kind}"
        if name:
            path += "/" + urllib.parse.quote(name, safe="")
        if selector:
            path += "?labelSelector=" + urllib.parse.quote(selector)
        return path

    def pipelineruns(self, selector=None):
        return self.call(self.tekton("pipelineruns", selector=selector))["items"]

    def taskruns_of(self, run_name):
        return self.call(self.tekton("taskruns", selector=f"tekton.dev/pipelineRun={run_name}"))["items"]

    def create_run(self, run):
        """True when created; False when the name already exists."""
        try:
            self.call(self.tekton("pipelineruns"), "POST", run)
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                return False
            raise


class Gitea:
    """The Gitea API with the CI bot's token."""

    def __init__(self, url=None, token=None):
        self.base = (url or required("GITEA_URL")).rstrip("/") + "/api/v1"
        self.auth = {"Authorization": f"token {token or required('GITEA_TOKEN')}"}

    def get(self, path, **query):
        url = f"{self.base}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        return request(url, headers=self.auth)

    def open_pulls(self, repo):
        page, pulls = 1, []
        while True:
            batch = self.get(f"/repos/{repo}/pulls", state="open", page=page, limit=50) or []
            pulls += batch
            if len(batch) < 50:
                return pulls
            page += 1

    def status(self, repo, sha, context):
        """The latest status of `context` on the commit, or None."""
        combined = self.get(f"/repos/{repo}/commits/{sha}/status") or {}
        return next((s for s in combined.get("statuses") or [] if s.get("context") == context), None)

    def post_status(self, repo, sha, state, context, target_url, description):
        body = {"state": state, "context": context, "target_url": target_url, "description": description[:250]}
        return request(f"{self.base}/repos/{repo}/statuses/{sha}", "POST", body, self.auth)

    def remove_label(self, repo, number, label_id):
        """True when removed; False when the token may not (it needs write:issue)."""
        try:
            request(f"{self.base}/repos/{repo}/issues/{number}/labels/{label_id}", "DELETE", headers=self.auth)
            return True
        except urllib.error.HTTPError as exc:
            print(f"{repo}#{number}: could not remove the rerun label: HTTP {exc.code} "
                  "(the CI token needs write:issue)", flush=True)
            return False
