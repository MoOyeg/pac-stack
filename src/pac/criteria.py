"""Exit criteria: from a work item's markdown list to numbered criteria and back.

A work item's exit criteria are a short markdown list in the tracker. The coordinator
numbers the bullets by position (EC-1, EC-2, ...), gives them to every task for the
item, reads a reviewer's verdict on each from a `CRITERIA:` block at the end of the
review, and renders the latest verdicts as a table for the tracker. Nothing here knows
a particular repository or tracker.
"""

import re



class Refused(ValueError):
    """Input that breaks a criteria contract (code in args[0])."""


def require(condition: bool, code: str) -> None:
    if not condition:
        raise Refused(code)

MAX_CRITERIA = 12
STATEMENT_LIMIT = 2000
EVIDENCE_LIMIT = 1000
# Item spec (subject and description) given to tasks, in UTF-8 bytes.
SPEC_LIMIT = 16 * 1024
VERDICTS = ("MET", "NOT_MET", "NOT_YET")
IDENTIFIER = re.compile(r"EC-[1-9][0-9]?")
BULLET = re.compile(r"(?:[-*+]|\d{1,2}[.)])\s+(.*)")
HEADER = re.compile(r"\W*CRITERIA:?\W*")
# After the verdict only separators are dropped, so evidence may start with a link.
VERDICT_LINE = re.compile(
    r"\W*(EC-[1-9][0-9]?)\W+(MET|NOT_MET|NOT_YET)\b[\s*_]*(?:[—–:=-]+\s*)?(.*)"
)


def parse(text):
    """Numbered criteria from markdown: one per top-level bullet.

    Indented lines continue the bullet above them (nested bullets included). Text
    before the first bullet is a preamble and is left out. Text without any bullet is
    one criterion.
    """
    items, current = [], None
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        bullet = None if line[0].isspace() else BULLET.fullmatch(line.rstrip())
        if bullet:
            current = [bullet.group(1)]
            items.append(current)
        elif current is not None:
            current.append(line.strip())
    if not items and (text or "").strip():
        items = [[text]]
    statements = [" ".join(" ".join(parts).split()) for parts in items]
    require(len(statements) <= MAX_CRITERIA, "too_many_criteria")
    require(all(0 < len(s) <= STATEMENT_LIMIT for s in statements), "criterion_too_long")
    return tuple((f"EC-{n}", s) for n, s in enumerate(statements, 1))


def validate(criteria):
    require(isinstance(criteria, tuple) and len(criteria) <= MAX_CRITERIA, "invalid_criteria")
    for number, entry in enumerate(criteria, 1):
        require(
            isinstance(entry, tuple)
            and len(entry) == 2
            and entry[0] == f"EC-{number}"
            and isinstance(entry[1], str)
            and 0 < len(entry[1]) <= STATEMENT_LIMIT
            and "\0" not in entry[1]
            and "\n" not in entry[1],
            "invalid_criteria",
        )


def clip_spec(text):
    """Item spec within SPEC_LIMIT bytes; an over-long one loses its middle, keeping
    the beginning and the end (where the condition and next step usually are)."""
    data = text.encode()
    if len(data) <= SPEC_LIMIT:
        return text
    marker = "\n\n[... middle of the spec omitted by the coordinator ...]\n\n"
    room = SPEC_LIMIT - len(marker.encode())
    head, tail = room * 3 // 8, room - room * 3 // 8
    return (
        data[:head].decode(errors="ignore")
        + marker
        + data[len(data) - tail :].decode(errors="ignore")
    )


def item_spec(subject, description):
    """The spec given to tasks: the work item's subject and description, clipped."""
    return clip_spec(f"# {subject}\n\n{description or ''}".strip())


def verdicts(report, criteria):
    """{criterion: (verdict, evidence)} from the last `CRITERIA:` block of a review.

    Lines after that header of the form `EC-1: MET — evidence` count; markdown
    emphasis around them is ignored. Criteria the block does not cover are absent.
    """
    if not report or not criteria:
        return {}
    lines = report.strip().splitlines()
    start = max((i for i, line in enumerate(lines) if HEADER.fullmatch(line.strip())), default=None)
    if start is None:
        return {}
    known = {identifier for identifier, _ in criteria}
    found = {}
    for line in lines[start + 1 :]:
        match = VERDICT_LINE.fullmatch(line.strip())
        if match and match.group(1) in known:
            found[match.group(1)] = (match.group(2), match.group(3).strip()[:EVIDENCE_LIMIT])
    return found


def problem(criteria, found, disposition, accepted):
    """Refusal code for a review's criteria block, or None.

    Every criterion needs a verdict, and an accepting disposition cannot stand next to
    a criterion the submission claims and falls short of.
    """
    if not criteria:
        return None
    if len(found) < len(criteria):
        return "criteria_incomplete"
    if disposition in accepted and any(v == "NOT_MET" for v, _ in found.values()):
        return "criteria_inconsistent"
    return None


LINK = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")
# A runner task checkout (.../<32 hex>/); meaningless once the attempt has ended.
TASK_DIR = re.compile(r"^/\S*?/[0-9a-f]{32}/")


def _plain_links(text):
    """Markdown links as plain text: a file link becomes its repository path."""

    def plain(match):
        label, target = match.groups()
        if re.match(r"^[a-z][a-z0-9+.-]*://", target):
            return f"{label} ({target})"
        return f"`{TASK_DIR.sub('', target)}`"

    return LINK.sub(plain, text)


def _cell(text, limit):
    text = " ".join(_plain_links(str(text)).split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def status_table(criteria, recorded):
    """Markdown for the tracker's Criteria status field.

    recorded: verdict rows (statement, verdict, evidence, task_id, disposition,
    recorded_at). A verdict counts for a criterion only while its statement is
    unchanged, so editing a criterion in the tracker resets it to not assessed.
    """
    latest = {}
    for row in sorted(recorded, key=lambda r: r["recorded_at"]):
        latest[row["statement"]] = row
    met = sum(1 for _, s in criteria if (latest.get(s) or {}).get("verdict") == "MET")
    lines = [
        f"**{met} of {len(criteria)} met** (latest review verdict per criterion)",
        "",
        "| # | Criterion | Verdict | Evidence | Review |",
        "|---|---|---|---|---|",
    ]
    for identifier, statement in criteria:
        row = latest.get(statement)
        if row is None:
            lines.append(f"| {identifier} | {_cell(statement, 90)} | not assessed | | |")
            continue
        review = f"`{row['task_id']}` {row['disposition']}, {str(row['recorded_at'])[:10]}"
        lines.append(
            f"| {identifier} | {_cell(statement, 90)} | {row['verdict']} "
            f"| {_cell(row['evidence'], 240)} | {_cell(review, 120)} |"
        )
    return "\n".join(lines)
