"""The slice ledger: the per-child comment recording a child issue's PR slices.

`parse()`/`render()`/`next_slice()`/`is_complete()` and friends do no I/O;
`main()` is the thin impure shell, matching schedule.py and preflight.py.

The ledger is also the drive-liveness signal. Project Status = In Progress can
no longer carry it, because a child returns to In Progress between slices — an
actively-implementing child and an idle between-slices child would look
identical. An `in_flight` row means a drive owns that slice right now.
"""
import re

LEDGER_OPEN = "<!-- epic:slices v1 -->"
LEDGER_CLOSE = "<!-- /epic:slices -->"

_MARKS = {"x": "merged", ">": "in_flight", " ": "todo"}
_ORDER = {"merged": 0, "in_flight": 1, "todo": 2}

_ROW_RE = re.compile(
    r"^- \[(?P<mark>[x> ])\] (?P<index>\d+)\. `(?P<slug>[a-z0-9][a-z0-9-]*)`"
    r" — (?P<summary>.+?)"
    r"(?: — #(?P<pr>\d+) (?P<pr_state>MERGED|OPEN))?$"
)


class LedgerError(ValueError):
    """A ledger exists but does not parse.

    Fail-closed: callers must surface this as a park. A ledger that does not
    parse is NEVER treated as complete — closing a child whose later slices
    were never written is unrecoverable.
    """


def _row(match):
    state = _MARKS[match.group("mark")]
    pr = match.group("pr")
    pr_state = match.group("pr_state")
    pr = int(pr) if pr is not None else None

    if state == "merged" and (pr is None or pr_state != "MERGED"):
        raise LedgerError(f"merged slice {match.group('index')} must name a MERGED PR")
    if state == "todo" and pr is not None:
        raise LedgerError(f"not-started slice {match.group('index')} must not name a PR")
    if state == "in_flight" and pr is not None and pr_state != "OPEN":
        raise LedgerError(f"in-flight slice {match.group('index')} must name an OPEN PR")

    return {
        "index": int(match.group("index")),
        "slug": match.group("slug"),
        "summary": match.group("summary"),
        "state": state,
        "pr": pr,
    }


def _validate(rows):
    for expected, row in enumerate(rows, start=1):
        if row["index"] != expected:
            raise LedgerError(
                f"slice indices must run 1..N contiguously; got {row['index']} "
                f"at position {expected}"
            )
    if sum(1 for r in rows if r["state"] == "in_flight") > 1:
        raise LedgerError("at most one slice may be in flight")
    ranks = [_ORDER[r["state"]] for r in rows]
    if ranks != sorted(ranks):
        raise LedgerError(
            "rows must be ordered: merged, then at most one in-flight, then not-started"
        )


def parse(comment_body):
    """Parse the ledger block out of a child-issue comment body.

    Raises LedgerError when no block is present or the block is malformed.
    """
    if not comment_body:
        raise LedgerError("no ledger block")
    start = comment_body.find(LEDGER_OPEN)
    end = comment_body.find(LEDGER_CLOSE)
    if start == -1 or end == -1 or end < start:
        raise LedgerError("no ledger block")

    block = comment_body[start + len(LEDGER_OPEN):end]
    rows = []
    for raw in block.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _ROW_RE.match(line)
        if not match:
            raise LedgerError(f"unparseable ledger row: {line!r}")
        rows.append(_row(match))

    if not rows:
        raise LedgerError("ledger block has no rows")
    _validate(rows)
    return rows
