"""Delete branches of a Gitea repository whose content is already in the default branch.

    python -m pac_tools.branch_cleanup --url URL --repo OWNER/REPO [--repo ...] [--apply] [--min-age-days N]

A branch goes only when all of these hold:
  - it is not protected and not the default branch, its name has a slash (prefixed work
    branches; plain names such as `prod` are markers and stay unless --include-plain), and no
    open pull request has it as head;
  - either a pull request from it was merged at exactly the branch's head (deleted at once),
    or its last commit is older than --min-age-days (default 3) and the compare endpoint
    reports no commits ahead of the default branch.
Everything else stays: a branch ahead of the default branch with no merged pull request may
be someone's work or hold commits a register item cites as its Base ref. Without --apply
nothing is deleted; the output is the plan.

Credentials: GITEA_TOKEN, or GITEA_BASIC=user:password, or GITEA_CREDENTIALS naming a
git-credentials file (https://user:token@host). The account needs write access to the repo.
Gitea keeps a deleted branch restorable for a while (Branches -> Deleted branches).
"""
import argparse
import base64
import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request



def auth_header():
    if os.environ.get("GITEA_TOKEN"):
        return "token " + os.environ["GITEA_TOKEN"].strip()
    if os.environ.get("GITEA_BASIC"):
        return "Basic " + base64.b64encode(os.environ["GITEA_BASIC"].encode()).decode()
    path = os.environ.get("GITEA_CREDENTIALS")
    if not path:
        raise SystemExit("set GITEA_TOKEN, GITEA_BASIC or GITEA_CREDENTIALS")
    url = open(path).read().split()[0]
    return "token " + urllib.parse.unquote(urllib.parse.urlsplit(url).password)


class Gitea:
    def __init__(self, url, auth):
        self.api = url.rstrip("/") + "/api/v1"
        self.auth = auth

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.api + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": self.auth, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            text = r.read()
            return json.loads(text) if text else None

    def pages(self, path):
        out, page = [], 1
        while True:
            items = self.call("GET", f"{path}{'&' if '?' in path else '?'}limit=50&page={page}")
            if not items:
                return out
            out += items
            page += 1


def plan(gitea, repo, min_age_days, include_plain=False):
    info = gitea.call("GET", f"/repos/{repo}")
    default = info["default_branch"]
    branches = gitea.pages(f"/repos/{repo}/branches")
    pulls = gitea.pages(f"/repos/{repo}/pulls?state=all")
    by_head = {}
    for pr in pulls:
        by_head.setdefault(pr["head"]["ref"], []).append(pr)
    now = datetime.datetime.now(datetime.timezone.utc)
    rows = []
    for b in branches:
        name, sha = b["name"], b["commit"]["id"]
        when = datetime.datetime.fromisoformat(b["commit"]["timestamp"].replace("Z", "+00:00"))
        age = (now - when).days
        prs = by_head.get(name, [])
        if name == default or b.get("protected"):
            rows.append((name, "keep", "default or protected")); continue
        if "/" not in name and not include_plain:
            rows.append((name, "keep", "plain name (a marker, not a work branch; --include-plain)")); continue
        if any(pr["state"] == "open" for pr in prs):
            rows.append((name, "keep", "open pull request")); continue
        # A branch whose pull request was merged at exactly this head is done: no age wait.
        merged_here = [pr for pr in prs if pr.get("merged") and pr["head"]["sha"] == sha]
        if merged_here:
            rows.append((name, "delete", f"pull request #{merged_here[0]['number']} merged at this head")); continue
        if age < min_age_days:
            rows.append((name, "keep", f"last commit {age} day(s) old, under {min_age_days}")); continue
        try:
            cmp = gitea.call("GET", f"/repos/{repo}/compare/{urllib.parse.quote(default, safe='')}...{urllib.parse.quote(name, safe='')}")
            ahead = cmp.get("total_commits")
        except urllib.error.HTTPError as exc:
            rows.append((name, "keep", f"compare failed: HTTP {exc.code}")); continue
        if ahead == 0:
            rows.append((name, "delete", f"contained in {default}, {age} day(s) old")); continue
        rows.append((name, "keep", f"{ahead} commit(s) ahead of {default}, no merged pull request"))
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="delete; without it, print the plan")
    ap.add_argument("--min-age-days", type=int, default=3)
    ap.add_argument("--include-plain", action="store_true",
                    help="also consider branches without a slash in the name (prod, main-like markers)")
    ap.add_argument("--repo", action="append", required=True, help="OWNER/REPO; repeat for several")
    ap.add_argument("--url", default=os.environ.get("GITEA_URL"), required=not os.environ.get("GITEA_URL"))
    args = ap.parse_args(argv)
    gitea = Gitea(args.url, auth_header())
    failed = 0
    for repo in args.repo:
        failed += clean(gitea, repo, args)
    return 1 if failed else 0


def clean(gitea, repo, args):
    rows = plan(gitea, repo, args.min_age_days, args.include_plain)
    deletes = [r for r in rows if r[1] == "delete"]
    keeps = [r for r in rows if r[1] == "keep"]
    reasons = {}
    for _, _, why in keeps:
        key = why.split(",")[0].split(" at ")[0]
        reasons[key] = reasons.get(key, 0) + 1
    print(f"{repo}: {len(rows)} branches, {len(deletes)} to delete, {len(keeps)} kept "
          + "(" + "; ".join(f"{v} {k}" for k, v in sorted(reasons.items())) + ")")
    failed = 0
    for name, _, why in deletes:
        if args.apply:
            try:
                gitea.call("DELETE", f"/repos/{repo}/branches/{urllib.parse.quote(name, safe='')}")
                print(f"  deleted {name}: {why}")
            except urllib.error.HTTPError as exc:
                failed += 1
                print(f"  FAILED  {name}: HTTP {exc.code}")
        else:
            print(f"  would delete {name}: {why}")
    if not args.apply and deletes:
        print("dry run: nothing deleted; add --apply")
    return failed


if __name__ == "__main__":
    sys.exit(main())
