"""Tracker adapter: OpenProject (API v3, HAL+JSON).

Work items carry an item ID, Repository, Base ref, Exit criteria, Readiness, Criteria
status, Scope, Checks, "Run with agents" and "Owner decision needed" (docs/tracker.md).
Fields are found by display name, so renumbering doesn't break this. The code uses the
logical keys below; the display names, the work-package type and the status names can be
renamed in routes.yaml (tracker:) to fit an existing project.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Logical field key -> default display name (what deploy creates on a new project).
DEFAULT_FIELDS = {
    "item_id": "Item ID",
    "repository": "Repository",
    "base_ref": "Base ref",
    "exit_criteria": "Exit criteria",
    "readiness": "Readiness",
    "criteria_status": "Criteria status",
    "scope": "Scope",
    "checks": "Checks",
    "run": "Run with agents",
    "decision": "Owner decision needed",
}
# The statuses the code moves items through, by their default names.
DEFAULT_STATUSES = {s: s for s in ("New", "In progress", "In review", "Blocked", "Done")}
DEFAULT_TYPE = "Work item"
READINESS_FIELD = "readiness"
RUN_FIELD = "run"
DECISION_FIELD = "decision"
CRITERIA_FIELD = "criteria_status"
FORMATTED = ("exit_criteria", CRITERIA_FIELD)  # long-text fields: {"raw": ...}
STATUS_FOR = {  # readiness -> status, as the register model says
    "LOCAL_READY": "New",
    "RECONCILE": "New",
    "REVIEW_READY": "In review",
    "BLOCKED_OWNER": "Blocked",
    "RECOVERY_GATED": "Blocked",
}
SECTION = re.compile(r"^#{2,4}\s*(Status and evidence|Condition|Next step)\s*$", re.I | re.M)


class TrackerError(Exception):
    pass


def sections(description: str) -> dict[str, str]:
    """The three description sections by heading, text only."""
    canonical = {"status and evidence": "Status and evidence", "condition": "Condition", "next step": "Next step"}
    found = {}
    matches = list(SECTION.finditer(description or ""))
    for k, m in enumerate(matches):
        end = matches[k + 1].start() if k + 1 < len(matches) else len(description)
        found[canonical[m.group(1).lower()]] = description[m.end():end].strip()
    return found


def field_lines(text: str) -> tuple[str, ...]:
    return tuple(line.strip() for line in (text or "").splitlines() if line.strip())


def mention(user_id: int, name: str) -> str:
    """An OpenProject user mention in a markdown comment (notifies the user)."""
    safe = name.replace('"', "").replace("<", "").replace(">", "")
    return (f'<mention class="mention" data-id="{int(user_id)}" data-type="user" '
            f'data-text="@{safe}">@{safe}</mention>')


class Tracker:
    def __init__(self, url: str, api_key: str, project: str, fields: dict | None = None,
                 statuses: dict | None = None, work_type: str | None = None):
        self.url = url.rstrip("/")
        self.auth = "Basic " + base64.b64encode(f"apikey:{api_key}".encode()).decode()
        self.project = project
        unknown = set(fields or {}) - set(DEFAULT_FIELDS) | set(statuses or {}) - set(DEFAULT_STATUSES)
        if unknown:
            raise TrackerError(f"unknown tracker names in configuration: {sorted(unknown)}")
        names = {**DEFAULT_FIELDS, **(fields or {})}
        self.status_names = {**DEFAULT_STATUSES, **(statuses or {})}  # logical -> tracker
        self.status_logical = {v: k for k, v in self.status_names.items()}
        work_type = work_type or DEFAULT_TYPE
        self.project_id = self._get(f"/projects/{urllib.parse.quote(project)}")["id"]
        types = self._get(f"/projects/{self.project_id}/types")["_embedded"]["elements"]
        work = next((t for t in types if t["name"] == work_type), None)
        if work is None:
            raise TrackerError(f"tracker project has no {work_type!r} type")
        self.type_id = work["id"]
        schema = self._get(f"/work_packages/schemas/{self.project_id}-{self.type_id}")
        by_name = {v["name"]: k for k, v in schema.items()
                   if k.startswith("customField") and isinstance(v, dict) and v.get("name")}
        missing = sorted(names[key] for key in names if names[key] not in by_name)
        if missing:
            raise TrackerError(f"tracker fields missing: {missing}")
        self.fields = {key: by_name[name] for key, name in names.items()}  # logical -> customFieldN
        statuses = self._get("/statuses")["_embedded"]["elements"]
        ids = {s["name"]: s["id"] for s in statuses}
        missing = sorted(n for n in self.status_names.values() if n not in ids)
        if missing:
            raise TrackerError(f"tracker statuses missing: {missing}")
        self.statuses = {key: ids[name] for key, name in self.status_names.items()}  # logical -> id
        self.closed = {self.status_logical.get(s["name"], s["name"]) for s in statuses if s.get("isClosed")}
        self.me = self._get("/users/me")["id"]

    def _status(self, title: str) -> str:
        """A status title from the tracker, as the logical name the code uses."""
        return self.status_logical.get(title, title)

    # -- HTTP ----------------------------------------------------------------------------
    def _call(self, method, path, body=None, content_type="application/json", raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(
            self.url + "/api/v3" + path, data=data, method=method,
            headers={"Authorization": self.auth, "Content-Type": content_type, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                text = r.read()
                return json.loads(text) if text else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode(errors="replace")
            raise TrackerError(f"{method} {path}: HTTP {exc.code} {detail}") from None

    def _get(self, path, **query):
        if query:
            path += "?" + urllib.parse.urlencode(query)
        return self._call("GET", path)

    @staticmethod
    def text(value) -> str:
        if isinstance(value, dict):
            return value.get("raw") or ""
        return "" if value is None else str(value)

    # -- items ---------------------------------------------------------------------------
    def item(self, wp_id: int) -> dict:
        return self._read(self._get(f"/work_packages/{int(wp_id)}"))

    def authorized(self) -> list[dict]:
        """Open Work items with "Run with agents" ticked."""
        filters = json.dumps([
            {self.fields[RUN_FIELD]: {"operator": "=", "values": ["t"]}},
            {"type": {"operator": "=", "values": [str(self.type_id)]}},
            {"status": {"operator": "o", "values": []}},
        ])
        found, offset = [], 1
        while True:
            page = self._get(f"/projects/{self.project_id}/work_packages", filters=filters, pageSize=50, offset=offset)
            elements = page["_embedded"]["elements"]
            found.extend(elements)
            if len(found) >= page.get("total", 0) or not elements:
                break
            offset += 1
        return [self._read(p) for p in found]

    def in_status(self, status: str) -> list[dict]:
        """Open Work items in one status, by name."""
        if status not in self.statuses:
            raise TrackerError(f"unknown status {status!r}")
        filters = json.dumps([
            {"status": {"operator": "=", "values": [str(self.statuses[status])]}},
            {"type": {"operator": "=", "values": [str(self.type_id)]}},
        ])
        found, offset = [], 1
        while True:
            page = self._get(f"/projects/{self.project_id}/work_packages", filters=filters, pageSize=50, offset=offset)
            elements = page["_embedded"]["elements"]
            found.extend(elements)
            if len(found) >= page.get("total", 0) or not elements:
                break
            offset += 1
        return [self._read(p) for p in found]

    def find(self, work_item: str) -> dict | None:
        """The Work item whose Legacy ID is `work_item` (case-insensitive), or None."""
        filters = json.dumps([
            {self.fields["item_id"]: {"operator": "~", "values": [work_item]}},
            {"type": {"operator": "=", "values": [str(self.type_id)]}},
        ])
        page = self._get(f"/projects/{self.project_id}/work_packages", filters=filters, pageSize=50)
        for p in page["_embedded"]["elements"]:
            item = self._read(p)
            if item["work_item"].lower() == work_item.lower():
                return item
        return None

    def _relations(self, wp_id: int) -> list[tuple[str, int, int]]:
        """(type, from, to) for every relation of the item, with `blocks` in the canonical
        direction (OpenProject may hand back the reverse name `blocked`)."""
        out = []
        for rel in self._get(f"/work_packages/{int(wp_id)}/relations")["_embedded"]["elements"]:
            kind = rel.get("type") or ""
            ends = [int(rel["_links"][end]["href"].rstrip("/").rsplit("/", 1)[1]) for end in ("from", "to")]
            if kind == "blocked":
                kind, ends = "blocks", ends[::-1]
            out.append((kind, ends[0], ends[1]))
        return out

    def relations(self, wp_id: int) -> set[int]:
        """Items linked to this one by anything but `relates` (context only)."""
        return {other for kind, a, b in self._relations(wp_id) if kind != "relates"
                for other in (a, b) if other != int(wp_id)}

    def dependents(self, wp_id: int) -> list[int]:
        """Items this one blocks."""
        return sorted({b for kind, a, b in self._relations(wp_id) if kind == "blocks" and a == int(wp_id)})

    def blockers(self, wp_id: int) -> list[int]:
        """Items that block this one."""
        return sorted({a for kind, a, b in self._relations(wp_id) if kind == "blocks" and b == int(wp_id)})

    def is_closed(self, wp_id: int) -> bool:
        return self._status(self._get(f"/work_packages/{int(wp_id)}")["_links"]["status"]["title"]) in self.closed

    def _read(self, p: dict) -> dict:
        f = lambda name: self.text(p.get(self.fields[name]))  # noqa: E731
        description = self.text(p.get("description"))
        parts = sections(description)
        return {
            "wp_id": p["id"],
            "lock": p.get("lockVersion"),
            "work_item": f("item_id").strip(),
            "subject": p.get("subject", ""),
            "description": description,
            "next_step": parts.get("Next step", ""),
            "status": self._status(p["_links"]["status"]["title"]),
            "readiness": f(READINESS_FIELD).strip(),
            "repository": f("repository").strip(),
            "base_commit": f("base_ref").strip(),
            "exit_criteria": f("exit_criteria"),
            "scope": list(field_lines(f("scope"))),
            "checks": f("checks"),
            "run": p.get(self.fields[RUN_FIELD]) is True,
            "decision_needed": p.get(self.fields[DECISION_FIELD]) is True,
            "criteria_status": f(CRITERIA_FIELD),
        }

    def update(self, wp_id: int, values: dict | None = None, status: str | None = None, notify=True):
        """Set fields by display name and/or the status. Re-reads for the lockVersion; retries
        once on a concurrent edit (HTTP 409)."""
        for attempt in (1, 2):
            current = self._get(f"/work_packages/{int(wp_id)}")
            body: dict = {"lockVersion": current["lockVersion"]}
            for name, value in (values or {}).items():
                key = self.fields[name]
                formattable = isinstance(current.get(key), dict) or name in FORMATTED
                body[key] = {"raw": value} if formattable and isinstance(value, str) else value
            if status:
                if status not in self.statuses:
                    raise TrackerError(f"unknown status {status!r}")
                body["_links"] = {"status": {"href": f"/api/v3/statuses/{self.statuses[status]}"}}
            try:
                return self._call("PATCH", f"/work_packages/{int(wp_id)}?notify={'true' if notify else 'false'}", body)
            except TrackerError as exc:
                if "HTTP 409" in str(exc) and attempt == 1:
                    continue
                raise

    def comment(self, wp_id: int, text: str):
        return self._call("POST", f"/work_packages/{int(wp_id)}/activities", {"comment": {"raw": text}})

    def comments_since(self, wp_id: int, after_id: int, by_user: int | None = None) -> list[dict]:
        """Comments on the item newer than activity `after_id`, optionally by one user."""
        acts = self._get(f"/work_packages/{int(wp_id)}/activities")["_embedded"]["elements"]
        out = []
        for a in acts:
            if a["id"] <= after_id or not self.text(a.get("comment")).strip():
                continue
            user = a["_links"].get("user", {}).get("href", "")
            uid = int(user.rsplit("/", 1)[-1]) if user.rsplit("/", 1)[-1].isdigit() else None
            if by_user is not None and uid != by_user:
                continue
            out.append({"id": a["id"], "user": uid, "text": self.text(a.get("comment"))})
        return out

    def attach(self, wp_id: int, filename: str, data: bytes, content_type="text/plain"):
        boundary = "----pac" + uuid.uuid4().hex
        meta = json.dumps({"fileName": filename}).encode()
        safe = re.sub(r'[^A-Za-z0-9._-]', "_", filename)
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"metadata\"\r\n"
            "Content-Type: application/json\r\n\r\n".encode() + meta + b"\r\n",
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe}\"\r\n"
            f"Content-Type: {content_type}\r\n\r\n".encode() + data + b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
        return self._call("POST", f"/work_packages/{int(wp_id)}/attachments", raw=b"".join(parts),
                          content_type=f"multipart/form-data; boundary={boundary}")
