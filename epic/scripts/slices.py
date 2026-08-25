"""The slice ledger: the per-child comment recording a child issue's PR slices.

`parse()`/`render()`/`next_slice()`/`is_complete()` and friends do no I/O;
`main()` is the thin impure shell, matching schedule.py and preflight.py.

The ledger is also the drive-liveness signal. Project Status = In Progress can
no longer carry it, because a child returns to In Progress between slices — an
actively-implementing child and an idle between-slices child would look
identical. An `in_flight` row means a drive owns that slice right now.
"""
import argparse
import fnmatch
import json
import re
import sys

import gh

LEDGER_OPEN = "<!-- epic:slices v1 -->"
LEDGER_CLOSE = "<!-- /epic:slices -->"

_MARKS = {"x": "merged", ">": "in_flight", " ": "todo"}
_ORDER = {"merged": 0, "in_flight": 1, "todo": 2}

_ROW_RE = re.compile(
    r"^- \[(?P<mark>[x> ])\] (?P<index>\d+)\. `(?P<slug>[a-z0-9][a-z0-9-]*)`"
    r" — (?P<summary>.+?)"
    r"(?: — #(?P<pr>\d+) (?P<pr_state>MERGED|OPEN))?$"
)

_BAD_SUMMARY_RE = re.compile(r"\s—\s#\d+\s(?:MERGED|OPEN)$")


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
    if not rows:
        raise LedgerError("ledger must have at least one slice")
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


_UNMARKS = {"merged": "x", "in_flight": ">", "todo": " "}


def _render_rows(rows):
    """Render rows to a ledger text block without validation."""
    lines = [LEDGER_OPEN]
    for row in rows:
        stripped = row["summary"].strip()
        if (
            row["summary"] != stripped
            or "\n" in row["summary"]
            or _BAD_SUMMARY_RE.search(stripped)
        ):
            raise LedgerError(
                f"slice {row['index']} summary would not round-trip: {row['summary']!r}"
            )
        line = f"- [{_UNMARKS[row['state']]}] {row['index']}. `{row['slug']}` — {row['summary']}"
        if row["pr"] is not None:
            pr_state = "MERGED" if row["state"] == "merged" else "OPEN"
            line += f" — #{row['pr']} {pr_state}"
        lines.append(line)
    lines.append(LEDGER_CLOSE)
    return "\n".join(lines)


def render(rows):
    """Render rows to a ledger block, asserting the block reads back identically.

    The explicit guards in `_render_rows` catch the common malformed summaries
    with a precise message. This round-trip assertion is the backstop: it closes
    the whole class of inputs that would render cleanly but re-parse into
    something else — most importantly a summary containing the closing
    delimiter, which `parse()` truncates at, silently dropping later slices and
    making `is_complete()` true while work remains unwritten.
    """
    text = _render_rows(rows)
    if parse(text) != rows:
        raise LedgerError("ledger rows would not round-trip through render/parse")
    return text


def _renumber(rows):
    return [{**row, "index": i} for i, row in enumerate(rows, start=1)]


def split_in_flight(rows, slug, summary):
    """Insert `slug` as a not-started slice immediately after the in-flight one.

    This is the budget-breach operation: the in-flight slice keeps the in-scope
    part and its remainder becomes the next slice. Inserting AFTER the in-flight
    row is what keeps the well-formedness invariant intact.
    """
    for position, row in enumerate(rows):
        if row["state"] == "in_flight":
            new = {"index": 0, "slug": slug, "summary": summary,
                   "state": "todo", "pr": None}
            out = _renumber([*rows[:position + 1], new, *rows[position + 1:]])
            _validate(out)
            return out
    raise LedgerError("no in-flight slice to split")


def replace_todo_tail(rows, new_tail):
    """Replace every not-started slice with `new_tail`, renumbering.

    Merged slices are immutable history and the in-flight slice is owned by a
    drive; only the not-started tail may be re-planned.
    """
    kept = [r for r in rows if r["state"] != "todo"]
    added = [
        {"index": 0, "slug": item["slug"], "summary": item["summary"],
         "state": "todo", "pr": None}
        for item in new_tail
    ]
    out = _renumber([*kept, *added])
    _validate(out)
    return out


def next_slice(rows):
    """The first non-merged slice, or None when every slice has merged."""
    for row in rows:
        if row["state"] != "merged":
            return row
    return None


def is_complete(rows):
    """True when every slice has merged."""
    return next_slice(rows) is None


def is_dispatchable(rows):
    """True when the next non-merged slice is not-started.

    No drive owns it, so the scheduler may put the child in a wave.
    """
    nxt = next_slice(rows)
    return nxt is not None and nxt["state"] == "todo"


def holds_slot(rows):
    """True when a drive owns the next slice — open PR or mid-implementation.

    Such a child consumes a max_parallel slot and must NOT re-enter the wave.
    """
    nxt = next_slice(rows)
    return nxt is not None and nxt["state"] == "in_flight"


DEFAULT_MAX_NON_TEST_LINES = 400
DEFAULT_TEST_GLOBS = ("tests/**", "**/*_test.py", "**/test_*.py", "**/*.test.ts")
DEFAULT_EXCLUDE_GLOBS = ("*.lock", "**/__snapshots__/**", "**/generated/**")


def _matches(path, globs):
    # fnmatch's `*` crosses `/`, which is what makes `tests/**` and
    # `**/*_test.py` both behave as intended here without a pathlib version
    # dependency. Patterns are therefore deliberately loose, not strict globs.
    return any(fnmatch.fnmatch(path, pattern) for pattern in globs)


def budget(numstat_text, test_globs=None, exclude_globs=None, max_non_test_lines=None):
    """Partition `git diff --numstat` output into test / excluded / counted lines.

    Only non-test, non-generated lines are gated. Test volume is reported but
    never gated: the driver mandates outside-in TDD, so gating on it would
    penalize the discipline it enforces.
    """
    test_globs = tuple(DEFAULT_TEST_GLOBS if test_globs is None else test_globs)
    exclude_globs = tuple(DEFAULT_EXCLUDE_GLOBS if exclude_globs is None else exclude_globs)
    ceiling = DEFAULT_MAX_NON_TEST_LINES if max_non_test_lines is None else max_non_test_lines

    non_test = test = excluded = 0
    non_test_files = []
    for line in (numstat_text or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        changed = 0 if added == "-" or deleted == "-" else int(added) + int(deleted)

        if _matches(path, exclude_globs):
            excluded += changed
        elif _matches(path, test_globs):
            test += changed
        else:
            non_test += changed
            non_test_files.append(path)

    return {
        "non_test_lines": non_test,
        "test_lines": test,
        "excluded_lines": excluded,
        "max_non_test_lines": ceiling,
        "over_budget": non_test > ceiling,
        "non_test_files": sorted(non_test_files),
    }


def find_ledger_comment(comments):
    """The most recent child-issue comment containing a ledger block."""
    found = [c for c in comments if LEDGER_OPEN in (c.get("body") or "")]
    if not found:
        return None
    return max(found, key=lambda c: c.get("createdAt") or "")


def _fetch_comments(repo, child):
    data = gh.run_json(
        ["issue", "view", str(child), "--repo", repo, "--json", "comments"]
    )
    return data.get("comments") or []


def main(argv=None):
    parser = argparse.ArgumentParser(description="Report a child issue's slice ledger.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--child", type=int, required=True)
    parser.add_argument("--budget-base", help="Run the diff budget against this ref.")
    parser.add_argument("--max-non-test-lines", type=int, default=None)
    parser.add_argument("--test-glob", action="append", default=None, dest="test_globs")
    parser.add_argument("--exclude-glob", action="append", default=None, dest="exclude_globs")
    args = parser.parse_args(argv)

    try:
        comments = _fetch_comments(args.repo, args.child)
    except gh.GhError as err:
        message = err.stderr or str(err)
        print(json.dumps({"error": message}))
        sys.stderr.write(message + "\n")
        return 2

    comment = find_ledger_comment(comments)
    if comment is None:
        print(json.dumps({"ledger": "missing"}))
        return 1

    try:
        rows = parse(comment["body"])
    except LedgerError as err:
        # Fail-closed: an unparseable ledger is never "complete". Exit 2 so the
        # caller parks rather than proceeding on a guess.
        print(json.dumps({"error": str(err), "ledger": "unparseable"}))
        sys.stderr.write(str(err) + "\n")
        return 2

    nxt = next_slice(rows)

    budget_report = None
    if args.budget_base:
        try:
            numstat = gh.run_git(
                ["diff", "--numstat", "--no-renames", f"{args.budget_base}...HEAD"]
            )
        except gh.GhError as err:
            message = err.stderr or str(err)
            print(json.dumps({"error": message}))
            sys.stderr.write(message + "\n")
            return 2
        budget_report = budget(
            numstat,
            test_globs=args.test_globs,
            exclude_globs=args.exclude_globs,
            max_non_test_lines=args.max_non_test_lines,
        )

    print(json.dumps({
        "comment_id": comment.get("id"),
        "slices": rows,
        "next": None if nxt is None else {
            "index": nxt["index"], "slug": nxt["slug"],
            "state": nxt["state"], "pr": nxt["pr"],
        },
        "complete": is_complete(rows),
        "total": len(rows),
        "merged": sum(1 for r in rows if r["state"] == "merged"),
        "budget": budget_report,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
