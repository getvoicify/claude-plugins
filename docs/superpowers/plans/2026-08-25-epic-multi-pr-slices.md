# Epic Multi-PR Slices Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let one epic child issue yield a sequence of small, independently-mergeable PRs ("slices") instead of a single large one.

**Architecture:** A new pure module `epic/scripts/slices.py` owns a machine-parseable "ledger" comment on each child issue. The ledger records each slice's state and doubles as the drive-liveness signal that Project Status can no longer carry. `schedule.py`, `status.py`, and `preflight.py` consume it. Slice PRs are discovered by a two-signal rule (branch name + body back-reference) because non-final slices deliberately do not close their issue.

**Tech Stack:** Python 3 stdlib only (`re`, `json`, `fnmatch`, `argparse`, `dataclasses` not used — plain dicts). Tests: pytest. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

## Global Constraints

- **Purity discipline (HARD).** `epic/scripts/gh.py` is the only module that performs I/O. Every other module's logic functions take plain data and return plain data; `main()` is the thin impure shell. `slices.py` follows this exactly.
- **Fail-closed.** A ledger that exists but does not parse is NEVER treated as complete. It raises `LedgerError`, which callers surface as a park.
- **No AI attribution** in any commit message. No `Co-Authored-By: Claude` trailer, no "Generated with Claude Code" line.
- **Outside-in TDD.** Every task writes the failing test first, watches it fail for the right reason, then writes the minimum to pass.
- **PR sequencing.** Tasks are grouped into the PRs listed below. Open a PR at each group boundary; do not batch groups.
- **Ledger format version** is `v1`, delimited by `<!-- epic:slices v1 -->` / `<!-- /epic:slices -->`.
- **Well-formedness invariant:** rows are `merged*`, then at most one `in_flight`, then `todo*`, with contiguous indices from 1.
- **Default budget:** `max_non_test_lines: 400`.
- All new tests go in `tests/test_epic_scripts.py`, following its existing style: module-level functions, `monkeypatch` for I/O, small dict fixtures.

## PR Sequence

| PR | Tasks | Deliverable | Observable behaviour change |
|---|---|---|---|
| 1 | 1–3 | `slices.py` ledger core (parse/render/query) | none — nothing imports it yet |
| 2 | 4 | `slices.py` budget computation | none |
| 3 | 5 | `slices.py` I/O shell + CLI | none — new script, no caller |
| 4 | 6–7 | Slice-PR discovery in `schedule.py` | none — discovery added, not yet consumed |
| 5 | 8–9 | Scheduler eligibility + capacity | **yes** — the behaviour switch |
| 6 | 10 | `preflight.py --slice` | yes |
| 7 | 11 | `status.py` slice reporting + drift | yes |
| 8 | 12 | `epic/skills/epic/SKILL.md` prose | yes — the driver recipe |
| 9 | 13 | `create` / `migrate` / `README` prose | yes |

PRs 1–4 are pure mechanism: they add code that reads nothing and changes nothing observable. PR 5 is the small diff that switches behaviour onto it. This is the mechanism-before-behaviour seam.

---

## PR 1 — `slices.py` ledger core

### Task 1: Ledger parsing with the well-formedness invariant

**Files:**
- Create: `epic/scripts/slices.py`
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `LEDGER_OPEN: str` = `"<!-- epic:slices v1 -->"`
  - `LEDGER_CLOSE: str` = `"<!-- /epic:slices -->"`
  - `class LedgerError(ValueError)`
  - `parse(comment_body: str | None) -> list[dict]` — each dict has keys
    `index: int`, `slug: str`, `summary: str`, `state: str` (one of
    `"merged"` / `"in_flight"` / `"todo"`), `pr: int | None`.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_epic_scripts.py`. Add `import slices` and
`from slices import LedgerError` to the imports at the top of the file.

```python
def ledger(*rows):
    return "\n".join(["<!-- epic:slices v1 -->", *rows, "<!-- /epic:slices -->"])


def test_parse_reads_all_three_row_states():
    body = ledger(
        "- [x] 1. `auth-model` — users table + migration — #211 MERGED",
        "- [>] 2. `token-refresh` — refresh endpoint + expiry — #214 OPEN",
        "- [ ] 3. `session-wiring` — middleware hookup",
    )
    assert slices.parse(body) == [
        {"index": 1, "slug": "auth-model", "summary": "users table + migration",
         "state": "merged", "pr": 211},
        {"index": 2, "slug": "token-refresh", "summary": "refresh endpoint + expiry",
         "state": "in_flight", "pr": 214},
        {"index": 3, "slug": "session-wiring", "summary": "middleware hookup",
         "state": "todo", "pr": None},
    ]


def test_parse_reads_in_flight_row_without_pr():
    body = ledger("- [>] 1. `auth-model` — users table")
    assert slices.parse(body) == [
        {"index": 1, "slug": "auth-model", "summary": "users table",
         "state": "in_flight", "pr": None},
    ]


def test_parse_ignores_prose_around_the_block():
    body = "Slice plan follows.\n\n" + ledger("- [ ] 1. `a` — first") + "\n\nsee pin."
    assert [s["slug"] for s in slices.parse(body)] == ["a"]


def test_parse_raises_when_no_ledger_block():
    with pytest.raises(LedgerError):
        slices.parse("just a normal comment")


def test_parse_raises_on_unparseable_row():
    with pytest.raises(LedgerError):
        slices.parse(ledger("- [x] 1 auth-model no delimiters"))


def test_parse_raises_on_empty_block():
    with pytest.raises(LedgerError):
        slices.parse(ledger())


def test_parse_raises_when_todo_precedes_in_flight():
    body = ledger(
        "- [ ] 1. `a` — first",
        "- [>] 2. `b` — second",
    )
    with pytest.raises(LedgerError):
        slices.parse(body)


def test_parse_raises_on_two_in_flight_rows():
    body = ledger(
        "- [>] 1. `a` — first",
        "- [>] 2. `b` — second",
    )
    with pytest.raises(LedgerError):
        slices.parse(body)


def test_parse_raises_on_non_contiguous_indices():
    body = ledger(
        "- [x] 1. `a` — first — #1 MERGED",
        "- [ ] 3. `c` — third",
    )
    with pytest.raises(LedgerError):
        slices.parse(body)


def test_parse_accepts_well_formed_merged_inflight_todo_sequence():
    body = ledger(
        "- [x] 1. `a` — first — #1 MERGED",
        "- [x] 2. `b` — second — #2 MERGED",
        "- [>] 3. `c` — third — #3 OPEN",
        "- [ ] 4. `d` — fourth",
        "- [ ] 5. `e` — fifth",
    )
    assert [s["state"] for s in slices.parse(body)] == [
        "merged", "merged", "in_flight", "todo", "todo",
    ]


def test_parse_raises_when_merged_row_has_no_pr():
    with pytest.raises(LedgerError):
        slices.parse(ledger("- [x] 1. `a` — first"))


def test_parse_raises_when_todo_row_has_a_pr():
    with pytest.raises(LedgerError):
        slices.parse(ledger("- [ ] 1. `a` — first — #7 OPEN"))
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k parse -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'slices'` at import time.

Note: this is a collection error, not a per-test failure. That is the correct
red for the first task of a new module — the module genuinely does not exist.

- [ ] **Step 3: Write the minimal implementation**

Create `epic/scripts/slices.py`:

```python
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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k parse -v`
Expected: PASS — 12 passed.

- [ ] **Step 5: Commit**

```bash
git add epic/scripts/slices.py tests/test_epic_scripts.py
git commit -m "feat(epic): parse the slice ledger with a well-formedness invariant

Rows must be merged*, then at most one in-flight, then not-started, with
contiguous indices. The ordering is load-bearing, not cosmetic: eligibility
and in_flight both key off the first non-merged row, so an unstarted row
placed ahead of the in-flight one would make a child with an open slice PR
read as idle and be double-dispatched.

A ledger that exists but does not parse raises rather than returning an empty
list — it must never be mistaken for a complete one."
```

---

### Task 2: Ledger rendering and amendment

**Files:**
- Modify: `epic/scripts/slices.py`
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: `parse`, `LedgerError` from Task 1.
- Produces:
  - `render(rows: list[dict]) -> str` — emits the full delimited block; round-trips with `parse`.
  - `split_in_flight(rows: list[dict], slug: str, summary: str) -> list[dict]` — inserts one new `todo` slice immediately after the in-flight slice and renumbers the tail. This is the budget-breach operation.
  - `replace_todo_tail(rows: list[dict], new_tail: list[dict]) -> list[dict]` — replaces every `todo` row with `new_tail` (each a dict with `slug` and `summary`), renumbering. Raises `LedgerError` if it would disturb a merged or in-flight row.

- [ ] **Step 1: Write the failing tests**

```python
def test_render_round_trips_with_parse():
    body = ledger(
        "- [x] 1. `a` — first — #1 MERGED",
        "- [>] 2. `b` — second — #2 OPEN",
        "- [ ] 3. `c` — third",
    )
    rows = slices.parse(body)
    assert slices.parse(slices.render(rows)) == rows


def test_render_emits_delimiters():
    rendered = slices.render([
        {"index": 1, "slug": "a", "summary": "first", "state": "todo", "pr": None},
    ])
    assert rendered.startswith("<!-- epic:slices v1 -->")
    assert rendered.endswith("<!-- /epic:slices -->")


def test_render_omits_pr_tail_for_in_flight_without_pr():
    rendered = slices.render([
        {"index": 1, "slug": "a", "summary": "first", "state": "in_flight", "pr": None},
    ])
    assert "- [>] 1. `a` — first" in rendered
    assert "#" not in rendered


def test_split_in_flight_inserts_remainder_after_and_renumbers():
    rows = slices.parse(ledger(
        "- [x] 1. `a` — first — #1 MERGED",
        "- [>] 2. `b` — second",
        "- [ ] 3. `c` — third",
    ))
    out = slices.split_in_flight(rows, "b-rest", "second, remainder")
    assert [(s["index"], s["slug"], s["state"]) for s in out] == [
        (1, "a", "merged"),
        (2, "b", "in_flight"),
        (3, "b-rest", "todo"),
        (4, "c", "todo"),
    ]
    slices.parse(slices.render(out))


def test_split_in_flight_raises_when_nothing_in_flight():
    rows = slices.parse(ledger("- [ ] 1. `a` — first"))
    with pytest.raises(LedgerError):
        slices.split_in_flight(rows, "a-rest", "remainder")


def test_replace_todo_tail_renumbers_and_preserves_history():
    rows = slices.parse(ledger(
        "- [x] 1. `a` — first — #1 MERGED",
        "- [>] 2. `b` — second — #2 OPEN",
        "- [ ] 3. `c` — third",
        "- [ ] 4. `d` — fourth",
    ))
    out = slices.replace_todo_tail(rows, [{"slug": "z", "summary": "rethought"}])
    assert [(s["index"], s["slug"]) for s in out] == [(1, "a"), (2, "b"), (3, "z")]


def test_replace_todo_tail_accepts_empty_tail():
    rows = slices.parse(ledger(
        "- [>] 1. `a` — first — #1 OPEN",
        "- [ ] 2. `b` — second",
    ))
    out = slices.replace_todo_tail(rows, [])
    assert [s["slug"] for s in out] == ["a"]
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k "render or split_in_flight or replace_todo_tail" -v`
Expected: FAIL — `AttributeError: module 'slices' has no attribute 'render'`.

- [ ] **Step 3: Write the minimal implementation**

Append to `epic/scripts/slices.py`:

```python
_UNMARKS = {"merged": "x", "in_flight": ">", "todo": " "}


def render(rows):
    """Render rows back to a full delimited ledger block."""
    lines = [LEDGER_OPEN]
    for row in rows:
        line = f"- [{_UNMARKS[row['state']]}] {row['index']}. `{row['slug']}` — {row['summary']}"
        if row["pr"] is not None:
            pr_state = "MERGED" if row["state"] == "merged" else "OPEN"
            line += f" — #{row['pr']} {pr_state}"
        lines.append(line)
    lines.append(LEDGER_CLOSE)
    return "\n".join(lines)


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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k "render or split_in_flight or replace_todo_tail" -v`
Expected: PASS — 7 passed.

- [ ] **Step 5: Commit**

```bash
git add epic/scripts/slices.py tests/test_epic_scripts.py
git commit -m "feat(epic): render and amend the slice ledger

split_in_flight is the budget-breach operation: the in-flight slice keeps the
in-scope part, its remainder is inserted immediately after. Inserting after
the in-flight row rather than anywhere is what preserves the ordering
invariant. replace_todo_tail re-plans only the not-started tail; merged slices
are immutable history."
```

---

### Task 3: Ledger queries the scheduler needs

**Files:**
- Modify: `epic/scripts/slices.py`
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: `parse` from Task 1.
- Produces:
  - `next_slice(rows: list[dict]) -> dict | None` — the first non-merged row, or `None` when every slice merged.
  - `is_complete(rows: list[dict]) -> bool`
  - `is_dispatchable(rows: list[dict]) -> bool` — True when the next non-merged row is `todo`, i.e. no drive owns it.
  - `holds_slot(rows: list[dict]) -> bool` — True when the next non-merged row is `in_flight`.

- [ ] **Step 1: Write the failing tests**

```python
def test_next_slice_returns_first_non_merged():
    rows = slices.parse(ledger(
        "- [x] 1. `a` — first — #1 MERGED",
        "- [ ] 2. `b` — second",
        "- [ ] 3. `c` — third",
    ))
    assert slices.next_slice(rows)["slug"] == "b"


def test_next_slice_returns_none_when_all_merged():
    rows = slices.parse(ledger("- [x] 1. `a` — first — #1 MERGED"))
    assert slices.next_slice(rows) is None


def test_is_complete_true_only_when_every_slice_merged():
    done = slices.parse(ledger("- [x] 1. `a` — first — #1 MERGED"))
    partial = slices.parse(ledger(
        "- [x] 1. `a` — first — #1 MERGED",
        "- [ ] 2. `b` — second",
    ))
    assert slices.is_complete(done) is True
    assert slices.is_complete(partial) is False


def test_is_dispatchable_true_when_next_row_is_todo():
    rows = slices.parse(ledger(
        "- [x] 1. `a` — first — #1 MERGED",
        "- [ ] 2. `b` — second",
    ))
    assert slices.is_dispatchable(rows) is True
    assert slices.holds_slot(rows) is False


def test_holds_slot_true_when_next_row_is_in_flight_with_pr():
    rows = slices.parse(ledger("- [>] 1. `a` — first — #7 OPEN"))
    assert slices.holds_slot(rows) is True
    assert slices.is_dispatchable(rows) is False


def test_holds_slot_true_when_next_row_is_in_flight_without_pr():
    """A drive mid-implementation owns the slice just as much as an open PR
    does. This is the double-dispatch guard."""
    rows = slices.parse(ledger("- [>] 1. `a` — first"))
    assert slices.holds_slot(rows) is True
    assert slices.is_dispatchable(rows) is False


def test_complete_ledger_is_neither_dispatchable_nor_holding():
    rows = slices.parse(ledger("- [x] 1. `a` — first — #1 MERGED"))
    assert slices.is_dispatchable(rows) is False
    assert slices.holds_slot(rows) is False


def test_single_slice_ledger_is_valid_and_completes():
    rows = slices.parse(ledger("- [ ] 1. `only` — the whole child"))
    assert slices.is_complete(rows) is False
    assert slices.is_dispatchable(rows) is True
    merged = slices.parse(ledger("- [x] 1. `only` — the whole child — #9 MERGED"))
    assert slices.is_complete(merged) is True
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k "next_slice or is_complete or dispatchable or holds_slot or single_slice" -v`
Expected: FAIL — `AttributeError: module 'slices' has no attribute 'next_slice'`.

- [ ] **Step 3: Write the minimal implementation**

Append to `epic/scripts/slices.py`:

```python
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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k "next_slice or is_complete or dispatchable or holds_slot or single_slice" -v`
Expected: PASS — 8 passed.

- [ ] **Step 5: Run the whole suite and commit**

Run: `python -m pytest tests/ -q`
Expected: PASS — no regressions.

```bash
git add epic/scripts/slices.py tests/test_epic_scripts.py
git commit -m "feat(epic): ledger queries for scheduler eligibility

is_dispatchable and holds_slot are the two the scheduler needs, and they are
deliberately not complements: a complete ledger is neither. They key off the
first non-merged row, which the ordering invariant guarantees is the only row
that can be in flight."
```

- [ ] **Step 6: Open PR 1**

```bash
git push -u origin HEAD
gh pr create --base main \
  --title "feat(epic): slice ledger core" \
  --body "$(cat <<'BODY'
Part of the multi-PR-per-child work. Pure mechanism — nothing imports
`slices.py` yet, so this changes no observable behaviour.

Adds `epic/scripts/slices.py`: parse, render, amend, and query the per-child
slice ledger comment, with a fail-closed well-formedness invariant.

Spec: `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

## Test plan
- `python -m pytest tests/test_epic_scripts.py -q` — 27 new tests covering
  all three row states, the ordering invariant, round-tripping, both
  amendment operations, and the four query functions.
BODY
)"
```

---

## PR 2 — budget computation

### Task 4: Non-test diff budget

**Files:**
- Modify: `epic/scripts/slices.py`
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces:
  - `DEFAULT_MAX_NON_TEST_LINES: int` = `400`
  - `DEFAULT_TEST_GLOBS: tuple[str, ...]`
  - `DEFAULT_EXCLUDE_GLOBS: tuple[str, ...]`
  - `budget(numstat_text: str, test_globs=None, exclude_globs=None, max_non_test_lines=None) -> dict` with keys `non_test_lines`, `test_lines`, `excluded_lines`, `max_non_test_lines`, `over_budget`, `non_test_files`.

`numstat_text` is the raw stdout of `git diff --numstat <base>...HEAD`. Keeping
the parse pure mirrors `preflight._parse_worktree_list`.

- [ ] **Step 1: Write the failing tests**

```python
NUMSTAT = "\n".join([
    "10\t2\tsrc/auth/model.py",
    "40\t0\ttests/test_auth.py",
    "3\t1\tsrc/auth/routes.py",
    "900\t900\tpoetry.lock",
])


def test_budget_counts_only_non_test_non_excluded_lines():
    out = slices.budget(NUMSTAT)
    assert out["non_test_lines"] == 16
    assert out["test_lines"] == 40
    assert out["excluded_lines"] == 1800


def test_budget_reports_non_test_files_sorted():
    out = slices.budget(NUMSTAT)
    assert out["non_test_files"] == ["src/auth/model.py", "src/auth/routes.py"]


def test_budget_flags_over_budget_against_the_ceiling():
    assert slices.budget(NUMSTAT, max_non_test_lines=15)["over_budget"] is True
    assert slices.budget(NUMSTAT, max_non_test_lines=16)["over_budget"] is False


def test_budget_default_ceiling_is_four_hundred():
    assert slices.budget("")["max_non_test_lines"] == 400


def test_budget_honours_custom_test_globs():
    text = "50\t0\tsrc/thing.spec.ts\n5\t0\tsrc/thing.ts"
    out = slices.budget(text, test_globs=["**/*.spec.ts"])
    assert out["test_lines"] == 50
    assert out["non_test_lines"] == 5


def test_budget_honours_custom_exclude_globs():
    text = "70\t0\tsrc/api/generated.ts\n5\t0\tsrc/api/client.ts"
    out = slices.budget(text, exclude_globs=["**/generated.ts"])
    assert out["excluded_lines"] == 70
    assert out["non_test_lines"] == 5


def test_budget_exclude_wins_over_test_glob():
    text = "9\t0\ttests/__snapshots__/big.snap"
    out = slices.budget(text)
    assert out["excluded_lines"] == 9
    assert out["test_lines"] == 0


def test_budget_treats_binary_files_as_zero_lines():
    out = slices.budget("-\t-\tassets/logo.png")
    assert out["non_test_lines"] == 0
    assert out["non_test_files"] == ["assets/logo.png"]


def test_budget_ignores_blank_and_malformed_lines():
    out = slices.budget("\n5\t0\tsrc/a.py\ngarbage\n")
    assert out["non_test_lines"] == 5
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k budget -v`
Expected: FAIL — `AttributeError: module 'slices' has no attribute 'budget'`.

- [ ] **Step 3: Write the minimal implementation**

Add `import fnmatch` to the imports at the top of `epic/scripts/slices.py`,
then append:

```python
DEFAULT_MAX_NON_TEST_LINES = 400
DEFAULT_TEST_GLOBS = ("tests/**", "**/*_test.py", "**/test_*.py", "**/*.test.ts")
DEFAULT_EXCLUDE_GLOBS = ("**/*.lock", "**/__snapshots__/**", "**/generated/**")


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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k budget -v`
Expected: PASS — 9 passed.

- [ ] **Step 5: Commit and open PR 2**

```bash
git add epic/scripts/slices.py tests/test_epic_scripts.py
git commit -m "feat(epic): non-test diff budget for slice sizing

Counts changed lines in production files only. Test volume is reported but
never gated: the driver mandates outside-in TDD, so a slice that is 150
production lines and 400 test lines is genuinely reviewable and must not
trigger a re-slice. Exclude globs win over test globs so a snapshot under
tests/ is excluded rather than counted as test volume."
git push
gh pr create --base main \
  --title "feat(epic): non-test diff budget" \
  --body "$(cat <<'BODY'
Part of the multi-PR-per-child work. Still pure mechanism — no caller yet.

Adds `slices.budget()`, which partitions `git diff --numstat` output by
configurable test and exclude globs and flags a breach of the non-test line
ceiling (default 400).

Spec: `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

## Test plan
- `python -m pytest tests/test_epic_scripts.py -k budget -q` — 9 tests
  covering the default and custom globs, exclude-beats-test precedence,
  binary files, and malformed numstat lines.
BODY
)"
```

---

## PR 3 — `slices.py` I/O shell and CLI

### Task 5: Fetch the ledger comment and emit JSON

**Files:**
- Modify: `epic/scripts/slices.py`
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: `parse`, `next_slice`, `is_complete`, `LedgerError`; `gh.run_json`.
- Produces:
  - `find_ledger_comment(comments: list[dict]) -> dict | None` — the most recent comment whose body contains `LEDGER_OPEN`. Each comment dict has `id`, `body`, and `createdAt`.
  - `main(argv=None) -> int` — exit 0 with the JSON payload, 1 when the ledger is missing, 2 on `gh.GhError` or `LedgerError`.

Exit codes follow the repo's convention: `preflight.main` returns 1 for a
"expected negative answer" and 2 for an I/O failure. Here 1 means "no ledger
yet" (the caller synthesizes one) and 2 means "unusable" (the caller parks).

- [ ] **Step 1: Write the failing tests**

```python
def test_find_ledger_comment_picks_the_most_recent_block():
    comments = [
        {"id": "c1", "body": ledger("- [ ] 1. `a` — first"), "createdAt": "2026-01-01T00:00:00Z"},
        {"id": "c2", "body": "the pin", "createdAt": "2026-01-02T00:00:00Z"},
        {"id": "c3", "body": ledger("- [x] 1. `a` — first — #1 MERGED"),
         "createdAt": "2026-01-03T00:00:00Z"},
    ]
    assert slices.find_ledger_comment(comments)["id"] == "c3"


def test_find_ledger_comment_returns_none_when_absent():
    assert slices.find_ledger_comment([{"id": "c1", "body": "pin", "createdAt": "x"}]) is None


def test_slices_main_prints_payload_and_exits_zero(monkeypatch, capsys):
    body = ledger(
        "- [x] 1. `a` — first — #1 MERGED",
        "- [ ] 2. `b` — second",
    )
    monkeypatch.setattr(
        slices.gh, "run_json",
        lambda args, cwd=None: {"comments": [
            {"id": "c1", "body": body, "createdAt": "2026-01-01T00:00:00Z"},
        ]},
    )
    assert slices.main(["--repo", "o/n", "--child", "12"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["complete"] is False
    assert out["total"] == 2
    assert out["merged"] == 1
    assert out["next"] == {"index": 2, "slug": "b", "state": "todo", "pr": None}


def test_slices_main_exits_one_when_no_ledger(monkeypatch, capsys):
    monkeypatch.setattr(
        slices.gh, "run_json",
        lambda args, cwd=None: {"comments": [{"id": "c1", "body": "pin", "createdAt": "x"}]},
    )
    assert slices.main(["--repo", "o/n", "--child", "12"]) == 1
    assert json.loads(capsys.readouterr().out)["ledger"] == "missing"


def test_slices_main_exits_two_on_unparseable_ledger(monkeypatch, capsys):
    monkeypatch.setattr(
        slices.gh, "run_json",
        lambda args, cwd=None: {"comments": [
            {"id": "c1", "body": ledger("- [ ] 1. `a` — first", "- [>] 2. `b` — second"),
             "createdAt": "x"},
        ]},
    )
    assert slices.main(["--repo", "o/n", "--child", "12"]) == 2
    assert "error" in json.loads(capsys.readouterr().out)


def test_slices_main_exits_two_on_gherror(monkeypatch, capsys):
    def boom(args, cwd=None):
        raise gh.GhError(1, "gh exploded")

    monkeypatch.setattr(slices.gh, "run_json", boom)
    assert slices.main(["--repo", "o/n", "--child", "12"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "gh exploded"


def test_slices_main_reports_complete_ledger(monkeypatch, capsys):
    monkeypatch.setattr(
        slices.gh, "run_json",
        lambda args, cwd=None: {"comments": [
            {"id": "c1", "body": ledger("- [x] 1. `a` — first — #1 MERGED"), "createdAt": "x"},
        ]},
    )
    assert slices.main(["--repo", "o/n", "--child", "12"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["complete"] is True
    assert out["next"] is None
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k "find_ledger or slices_main" -v`
Expected: FAIL — `AttributeError: module 'slices' has no attribute 'find_ledger_comment'`.

- [ ] **Step 3: Write the minimal implementation**

Add `import argparse`, `import json`, `import sys`, and `import gh` to the
imports at the top of `epic/scripts/slices.py`, then append:

```python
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
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k "find_ledger or slices_main" -v`
Expected: PASS — 7 passed.

- [ ] **Step 5: Add the budget CLI mode**

`budget()` from Task 4 has no invocation route yet — the driver needs one. Add
these arguments to `main()`'s parser:

```python
    parser.add_argument("--budget-base", help="Run the diff budget against this ref.")
    parser.add_argument("--max-non-test-lines", type=int, default=None)
    parser.add_argument("--test-glob", action="append", default=None, dest="test_globs")
    parser.add_argument("--exclude-glob", action="append", default=None, dest="exclude_globs")
```

and, just before the final `print(json.dumps({...}))`, build the optional key:

```python
    budget_report = None
    if args.budget_base:
        try:
            numstat = gh.run_git(["diff", "--numstat", f"{args.budget_base}...HEAD"])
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
```

Add `"budget": budget_report,` to the printed payload.

Test it:

```python
def test_slices_main_reports_budget_when_base_given(monkeypatch, capsys):
    monkeypatch.setattr(
        slices.gh, "run_json",
        lambda args, cwd=None: {"comments": [
            {"id": "c1", "body": ledger("- [>] 1. `a` — first"), "createdAt": "x"},
        ]},
    )
    monkeypatch.setattr(
        slices.gh, "run_git",
        lambda args, cwd=None: "500\t0\tsrc/big.py",
    )
    assert slices.main(["--repo", "o/n", "--child", "12",
                        "--budget-base", "origin/main"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["budget"]["over_budget"] is True
    assert out["budget"]["non_test_lines"] == 500


def test_slices_main_omits_budget_without_a_base(monkeypatch, capsys):
    monkeypatch.setattr(
        slices.gh, "run_json",
        lambda args, cwd=None: {"comments": [
            {"id": "c1", "body": ledger("- [>] 1. `a` — first"), "createdAt": "x"},
        ]},
    )
    assert slices.main(["--repo", "o/n", "--child", "12"]) == 0
    assert json.loads(capsys.readouterr().out)["budget"] is None
```

Run: `python -m pytest tests/test_epic_scripts.py -k slices_main -v`
Expected: PASS — 9 passed.

- [ ] **Step 6: Run the whole suite, commit, and open PR 3**

Run: `python -m pytest tests/ -q`
Expected: PASS.

```bash
git add epic/scripts/slices.py tests/test_epic_scripts.py
git commit -m "feat(epic): slices.py CLI reporting a child's ledger

Exit codes follow the repo convention: 0 with the payload, 1 for a missing
ledger (the caller synthesizes one), 2 for an unparseable ledger or a gh
failure (the caller parks). Separating 1 from 2 is what lets migration
backfill a ledger-less child without also swallowing a corrupt one."
git push
gh pr create --base main \
  --title "feat(epic): slices.py CLI" \
  --body "$(cat <<'BODY'
Part of the multi-PR-per-child work. Last of the pure-mechanism PRs — the
script exists and is tested, but nothing calls it yet.

Spec: `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

## Test plan
- `python -m pytest tests/test_epic_scripts.py -k "find_ledger or slices_main" -q`
  — 7 tests covering comment selection, the three exit codes, and the payload
  shape.
- `python -m pytest tests/ -q` — full suite green.
BODY
)"
```

---

## PR 4 — slice-PR discovery

### Task 6: The two-signal recognition rule

**Files:**
- Modify: `epic/scripts/schedule.py`
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces, in `schedule.py`:
  - `discover_slice_prs(prs: list[dict], prefix: str, child: int) -> list[tuple[int, dict]]` — `(slice_number, pr)` pairs, input order preserved.
  - `select_child_pr(slice_prs: list[tuple[int, dict]]) -> dict | None`

Each `pr` dict carries at least `number`, `state`, `headRefName`, `body`.

- [ ] **Step 1: Write the failing tests**

Add `from schedule import discover_slice_prs, select_child_pr` to the existing
`from schedule import ...` line.

```python
def slice_pr(number, state, branch, body):
    return {"number": number, "state": state, "headRefName": branch, "body": body}


def test_discover_requires_both_branch_and_body_signals():
    prs = [
        slice_pr(1, "OPEN", "dark-mode-12-s1-model", "Part of #12"),
        slice_pr(2, "OPEN", "dark-mode-12-s2-routes", "no back-reference here"),
        slice_pr(3, "OPEN", "some-other-branch", "Part of #12"),
    ]
    assert [n for n, _ in discover_slice_prs(prs, "dark-mode", 12)] == [1]


def test_discover_accepts_closes_as_the_back_reference():
    prs = [slice_pr(9, "OPEN", "dark-mode-12-s3-final", "Closes #12")]
    assert [n for n, _ in discover_slice_prs(prs, "dark-mode", 12)] == [3]


def test_discover_ignores_another_childs_slices():
    prs = [slice_pr(1, "OPEN", "dark-mode-13-s1-model", "Part of #13")]
    assert discover_slice_prs(prs, "dark-mode", 12) == []


def test_discover_does_not_confuse_child_12_with_child_120():
    prs = [slice_pr(1, "OPEN", "dark-mode-120-s1-model", "Part of #120")]
    assert discover_slice_prs(prs, "dark-mode", 12) == []


def test_discover_returns_slice_number_from_the_branch():
    prs = [slice_pr(7, "MERGED", "dark-mode-12-s4-wiring", "Part of #12")]
    assert discover_slice_prs(prs, "dark-mode", 12)[0][0] == 4


def test_select_child_pr_prefers_an_open_slice_pr_over_a_newer_merged_one():
    """The existing map is built with setdefault over UPDATED_AT DESC, so a
    merged s1 commented on after the open s2 would otherwise win the slot and
    the child would read as between-slices and be double-dispatched."""
    found = [
        (1, slice_pr(101, "MERGED", "dark-mode-12-s1-model", "Part of #12")),
        (2, slice_pr(102, "OPEN", "dark-mode-12-s2-routes", "Part of #12")),
    ]
    assert select_child_pr(found)["number"] == 102


def test_select_child_pr_falls_back_to_highest_slice_number():
    found = [
        (1, slice_pr(101, "MERGED", "dark-mode-12-s1-model", "Part of #12")),
        (2, slice_pr(102, "MERGED", "dark-mode-12-s2-routes", "Part of #12")),
    ]
    assert select_child_pr(found)["number"] == 102


def test_select_child_pr_returns_none_when_nothing_discovered():
    assert select_child_pr([]) is None
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k "discover or select_child_pr" -v`
Expected: FAIL — `ImportError: cannot import name 'discover_slice_prs' from 'schedule'`.

- [ ] **Step 3: Write the minimal implementation**

Add to `epic/scripts/schedule.py`, just above `_fetch_pr_map`:

```python
def discover_slice_prs(prs, prefix, child):
    """`(slice_number, pr)` for every PR recognized as a slice of `child`.

    Recognition requires BOTH signals: the branch encodes the child and slice
    number, AND the body back-references the child issue. Non-final slices say
    `Part of #<n>` precisely so they do NOT close the issue, which means
    `closingIssuesReferences` cannot find them — this is its replacement, and
    two signals keep it fail-closed. A stray branch that merely looks like a
    slice is not adopted, and a slice PR whose body was mangled is not dropped
    into the wrong child.
    """
    branch_re = re.compile(
        rf"^{re.escape(prefix)}-{child}-s(?P<k>\d+)-"
    )
    body_re = re.compile(rf"\b(?:Part of|Closes)\s+#{child}\b", re.IGNORECASE)

    found = []
    for pr in prs:
        match = branch_re.match(pr.get("headRefName") or "")
        if not match:
            continue
        if not body_re.search(pr.get("body") or ""):
            continue
        found.append((int(match.group("k")), pr))
    return found


def select_child_pr(slice_prs):
    """Which discovered slice PR fills the child's single `pr` slot.

    An OPEN slice PR always wins; otherwise the highest slice number. Everything
    downstream — `became_ready_at`, `merge_queue`, `halt_reason`, `in_flight` —
    reads that one slot, so getting this precedence wrong double-dispatches a
    child that is actually mid-review.
    """
    if not slice_prs:
        return None
    open_prs = [(k, pr) for k, pr in slice_prs if pr.get("state") == "OPEN"]
    return max(open_prs or slice_prs, key=lambda pair: pair[0])[1]
```

Note on the branch regex: the trailing `-s(?P<k>\d+)-` after the child number
is what stops child `12` from matching branch `dark-mode-120-s1-model` — `120`
cannot be followed by `-s`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k "discover or select_child_pr" -v`
Expected: PASS — 8 passed.

- [ ] **Step 5: Commit**

```bash
git add epic/scripts/schedule.py tests/test_epic_scripts.py
git commit -m "feat(epic): discover slice PRs by branch and body back-reference

Non-final slice PRs say 'Part of #n' so they do not close the child issue,
which puts them outside closingIssuesReferences — the map every deterministic
component uses to resolve child to PR. This is the replacement. Both signals
are required so discovery stays fail-closed in either direction."
```

---

### Task 7: Wire discovery into the PR map

**Files:**
- Modify: `epic/scripts/schedule.py:138-146` (`_PR_MAP_QUERY`), `epic/scripts/schedule.py:191-199` (`_fetch_pr_map`), `epic/scripts/schedule.py:203-208` (`_fetch_pr_maps`), `epic/scripts/schedule.py` `main()`
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: `discover_slice_prs`, `select_child_pr` from Task 6.
- Produces: `_fetch_pr_map(repo, prefix, children)` — now takes the worktree prefix and the child numbers so it can run discovery. `_fetch_pr_maps(repos, prefix, children)` likewise. `schedule.main` gains a required `--worktree-prefix` argument.

`worktree_prefix` is a Layer-1 `epic-config` key (`SKILL.md:70`,
`create/SKILL.md:113`) — there is no per-repo variant — so one value per
invocation is correct even for a cross-repo epic. `_fetch_pr_maps` already
scopes per child repo.

- [ ] **Step 1: Write the failing tests**

```python
def test_pr_map_prefers_a_discovered_open_slice_pr_over_the_closing_pr(monkeypatch):
    nodes = [
        {"number": 90, "state": "MERGED", "headRefName": "dark-mode-12-s1-model",
         "body": "Part of #12", "closingIssuesReferences": {"nodes": []}},
        {"number": 91, "state": "OPEN", "headRefName": "dark-mode-12-s2-routes",
         "body": "Part of #12", "closingIssuesReferences": {"nodes": []}},
    ]
    monkeypatch.setattr(
        schedule.gh, "graphql",
        lambda q, **kw: {"repository": {"pullRequests": {"nodes": nodes}}},
    )
    mapping = schedule._fetch_pr_map("o/n", "dark-mode", [12])
    assert mapping[12]["number"] == 91


def test_pr_map_still_uses_closing_references_for_a_non_slice_pr(monkeypatch):
    nodes = [
        {"number": 55, "state": "OPEN", "headRefName": "legacy-branch", "body": "Closes #12",
         "closingIssuesReferences": {"nodes": [{"number": 12}]}},
    ]
    monkeypatch.setattr(
        schedule.gh, "graphql",
        lambda q, **kw: {"repository": {"pullRequests": {"nodes": nodes}}},
    )
    assert schedule._fetch_pr_map("o/n", "dark-mode", [12])[12]["number"] == 55


def test_pr_map_query_selects_body():
    assert "body" in schedule._PR_MAP_QUERY
    assert "headRefName" in schedule._PR_MAP_QUERY


def test_schedule_main_requires_worktree_prefix():
    with pytest.raises(SystemExit):
        schedule.main(["--epic", "1", "--repo", "o/n"])
```

Add `import schedule` to the test file's imports if it is not already there
(the file currently imports names from `schedule`, not the module).

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k "pr_map or worktree_prefix" -v`
Expected: FAIL — `TypeError: _fetch_pr_map() takes 1 positional argument but 3 were given`.

- [ ] **Step 3: Write the minimal implementation**

In `epic/scripts/schedule.py`, add `body` to the query node selection:

```python
_PR_MAP_QUERY = """
query($owner:String!,$name:String!){
  repository(owner:$owner,name:$name){
    pullRequests(first:100, orderBy:{field:UPDATED_AT, direction:DESC}){
      nodes{ number state headRefName body closingIssuesReferences(first:100){nodes{number}} }
    }
  }
}
"""
```

Replace `_fetch_pr_map` and `_fetch_pr_maps`:

```python
def _fetch_pr_map(repo, prefix, children):
    """The PR that represents each child: its open slice PR if it has one,
    otherwise its highest slice PR, otherwise the most-recently-updated PR
    that closes it.

    Slice PRs are checked FIRST because a non-final slice deliberately does not
    close its issue, so the closing map cannot see it at all.
    """
    owner, name = repo.split("/")
    data = gh.graphql(_PR_MAP_QUERY, owner=owner, name=name)
    prs = data["repository"]["pullRequests"]["nodes"]

    mapping = {}
    for child in children:
        chosen = select_child_pr(discover_slice_prs(prs, prefix, child))
        if chosen is not None:
            mapping[child] = chosen

    for pr in prs:
        for closes in (pr.get("closingIssuesReferences") or {}).get("nodes") or []:
            mapping.setdefault(closes["number"], pr)
    return mapping


def _fetch_pr_maps(repos_and_children, prefix):
    """PR maps keyed by repo — one `_fetch_pr_map` call per DISTINCT child
    repo, so a cross-repo epic's children each see PRs opened in their own
    repo instead of only the epic's home repo (a child homed elsewhere would
    otherwise never show a PR and re-enter the wave forever)."""
    return {
        repo: _fetch_pr_map(repo, prefix, sorted(children))
        for repo, children in sorted(repos_and_children.items())
    }
```

In `main()`, add the argument and build the repo→children mapping:

```python
    parser.add_argument("--worktree-prefix", required=True)
```

and replace the `_fetch_pr_maps` call:

```python
        children = _fetch_children(args.repo, args.epic)
        by_repo = {}
        for c in children:
            by_repo.setdefault(c["repo"], set()).add(c["number"])
        pr_maps = _fetch_pr_maps(by_repo, args.worktree_prefix)
        _populate_prs(children, pr_maps)
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k "pr_map or worktree_prefix" -v`
Expected: PASS — 4 passed.

- [ ] **Step 5: Run the whole suite, commit, and open PR 4**

Run: `python -m pytest tests/ -q`
Expected: PASS. If existing `_fetch_pr_maps` tests fail on the changed
signature, update them to the new call shape — do not change the behaviour
they assert.

```bash
git add epic/scripts/schedule.py tests/test_epic_scripts.py
git commit -m "feat(epic): resolve a child's PR through slice discovery first

Slice PRs are checked before the closing map because a non-final slice
deliberately does not close its issue. Adds --worktree-prefix, which is a
Layer-1 epic-config key with no per-repo variant, so one value per invocation
is correct even for a cross-repo epic."
git push
gh pr create --base main \
  --title "feat(epic): slice-PR discovery in the scheduler" \
  --body "$(cat <<'BODY'
Part of the multi-PR-per-child work. Mechanism, not behaviour: discovery is
wired into the PR map, but nothing yet produces slice-shaped branches, so on
today's repos this resolves exactly as before.

Spec: `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

## Test plan
- `python -m pytest tests/test_epic_scripts.py -k "discover or select_child_pr or pr_map" -q`
- `python -m pytest tests/ -q` — full suite green, including the existing
  cross-repo PR-map tests updated to the new signature.
BODY
)"
```

---

## PR 5 — scheduler eligibility and capacity

### Task 8: Ledger-aware eligibility

**Files:**
- Modify: `epic/scripts/schedule.py:20-42` (`runnable`)
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: `slices.is_complete`, `slices.is_dispatchable`, `slices.holds_slot`.
- Produces: `runnable(children, max_parallel, in_flight)` — unchanged signature. Children may now carry an optional `slices` key (a parsed ledger, or `None`).

- [ ] **Step 1: Write the failing tests**

```python
def test_runnable_includes_child_between_slices_ahead_of_todo_children():
    """A child whose next non-merged row is `[ ]` is idle and dispatchable, and
    must be picked before untouched work so no child is left half-landed."""
    between = child(9, 5, status="In Progress", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "merged", "pr": 1},
        {"index": 2, "slug": "b", "summary": "second", "state": "todo", "pr": None},
    ])
    fresh = child(3, 0)
    assert runnable([fresh, between], 3, 0) == [9, 3]


def test_runnable_excludes_child_whose_next_slice_is_in_flight_with_pr():
    busy = child(9, 0, status="In Review", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "in_flight", "pr": 77},
    ])
    assert runnable([busy], 3, 0) == []


def test_runnable_excludes_child_whose_next_slice_is_in_flight_without_pr():
    """Mid-implementation is exactly the double-dispatch case: no PR exists yet,
    so nothing else marks the child as being driven."""
    busy = child(9, 0, status="In Progress", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "in_flight", "pr": None},
    ])
    assert runnable([busy], 3, 0) == []


def test_runnable_excludes_child_with_a_complete_ledger():
    done = child(9, 0, status="In Review", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "merged", "pr": 1},
    ])
    assert runnable([done], 3, 0) == []


def test_runnable_keeps_legacy_rule_for_children_without_a_ledger():
    kids = [child(3, 0), child(4, 1, status="In Progress")]
    assert runnable(kids, 3, 0) == [3]


def test_runnable_between_slices_child_still_respects_capacity():
    between = child(9, 5, status="In Progress", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "merged", "pr": 1},
        {"index": 2, "slug": "b", "summary": "second", "state": "todo", "pr": None},
    ])
    assert runnable([between, child(3, 0)], 3, 3) == []
```

Extend the `child()` fixture at `tests/test_epic_scripts.py:159` to default
`"slices": None`:

```python
def child(number, position, **kw):
    base = {
        "number": number,
        "state": "OPEN",
        "position": position,
        "priority": None,
        "blocked_by": [],
        "parked": False,
        "pr": None,
        "slices": None,
    }
    base.update(kw)
    return base
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k "runnable" -v`
Expected: FAIL — `test_runnable_includes_child_between_slices_ahead_of_todo_children`
returns `[3]` (the between-slices child is filtered out by the
`status != "In Progress"` clause), and the in-flight exclusions pass
vacuously for the wrong reason.

- [ ] **Step 3: Write the minimal implementation**

Add `import slices as slices_mod` to `epic/scripts/schedule.py`'s imports, then
replace `runnable`:

```python
def _ledger(child):
    """The child's parsed ledger, or None when it has none."""
    return child.get("slices")


def child_dispatchable(child):
    """May the scheduler put this child in a wave?

    Named apart from `slices.is_dispatchable`, which takes ledger rows: this
    one takes a child and also covers the no-ledger path.

    Without a ledger this is the original rule. With one, the ledger decides:
    Project Status can no longer carry drive liveness, because a child returns
    to In Progress between slices.
    """
    rows = _ledger(child)
    if rows is None:
        return child.get("pr") is None and child.get("status") != "In Progress"
    if slices_mod.is_complete(rows):
        return False
    return slices_mod.is_dispatchable(rows)


def child_holds_slot(child):
    """Does this child occupy a max_parallel slot without being dispatchable?

    Named apart from `slices.holds_slot`, which takes ledger rows."""
    rows = _ledger(child)
    if rows is None:
        return child.get("pr") is None and child.get("status") == "In Progress"
    return slices_mod.holds_slot(rows)


def _incomplete_ledger(child):
    rows = _ledger(child)
    return rows is not None and not slices_mod.is_complete(rows)


def runnable(children, max_parallel, in_flight):
    """Children eligible to START driving now, in drive order.

    Excludes a child a drive already owns — no ledger: Status "In Progress"
    with no PR; with a ledger: its next non-merged row is in flight. The caller
    counts exactly that set as `in_flight`. Keeping the two sets disjoint is
    what stops an owned child from both consuming a capacity slot AND
    re-appearing in the wave, which would starve an eligible sibling despite
    free capacity.

    A child between slices sorts FIRST, ahead of untouched work, so no child is
    left half-landed on main.
    """
    closed = {c["number"] for c in children if c["state"] == "CLOSED"}
    eligible = [
        c
        for c in children
        if c["state"] == "OPEN"
        and not c["parked"]
        and all(b in closed for b in c["blocked_by"])
        and child_dispatchable(c)
    ]
    eligible.sort(
        key=lambda c: (
            0 if _incomplete_ledger(c) else 1,
            c["position"],
            _priority_rank(c),
            c["number"],
        )
    )
    capacity = max(0, max_parallel - in_flight)
    return [c["number"] for c in eligible[:capacity]]
```

Note the removed `c.get("pr") is None` clause: it now lives inside
`dispatchable()` for the no-ledger path only. A ledgered child's PR state is
not consulted, because the ledger is the authority.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k runnable -v`
Expected: PASS — all `runnable` tests, old and new.

- [ ] **Step 5: Commit**

```bash
git add epic/scripts/schedule.py tests/test_epic_scripts.py
git commit -m "feat(epic): ledger-aware wave eligibility

Eligibility is a filter that runs before the sort, so admitting a
mid-sequence child required changing the predicate, not the sort key. A
ledgered child's dispatchability comes from its next non-merged row, because
Project Status no longer distinguishes 'being driven' from 'idle between
slices' — a child returns to In Progress after every merge."
```

---

### Task 9: Capacity accounting and the halt escape

**Files:**
- Modify: `epic/scripts/schedule.py:96-107` (`halt_reason`), `epic/scripts/schedule.py:365-369` (`main`'s `in_flight`)
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: `child_holds_slot`, `_incomplete_ledger` from Task 8.
- Produces: no new names. `main()`'s `in_flight` sum and `halt_reason`'s live-work escape both consult the ledger.

- [ ] **Step 1: Write the failing tests**

```python
def test_halt_escape_covers_a_child_between_slices():
    """Between slices the child has no open PR and Status may read In Progress
    only transiently; the ledger is what proves the epic still has live work."""
    between = child(9, 0, status="Todo", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "merged", "pr": 1},
        {"index": 2, "slug": "b", "summary": "second", "state": "todo", "pr": None},
    ])
    blocked = child(10, 1, blocked_by=[99])
    assert halt_reason([between, blocked], []) is None


def test_halt_escape_covers_a_child_mid_implementation():
    busy = child(9, 0, status="Todo", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "in_flight", "pr": None},
    ])
    assert halt_reason([busy], []) is None


def test_halt_still_fires_when_every_ledger_is_complete():
    done = child(9, 0, state="CLOSED", status="Done", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "merged", "pr": 1},
    ])
    blocked = child(10, 1, blocked_by=[99])
    assert halt_reason([done, blocked], []) == "transitive-block"


def test_main_counts_a_child_with_an_in_flight_slice_as_in_flight(monkeypatch, capsys):
    kids = [
        child(9, 0, status="In Review", slices=[
            {"index": 1, "slug": "a", "summary": "first", "state": "in_flight", "pr": 77},
        ]),
        child(3, 1),
        child(4, 2),
    ]
    monkeypatch.setattr(schedule, "_fetch_children", lambda repo, epic: kids)
    monkeypatch.setattr(schedule, "_fetch_pr_maps", lambda by_repo, prefix: {})
    monkeypatch.setattr(schedule, "_populate_prs", lambda children, maps: None)
    monkeypatch.setattr(schedule, "_fetch_parks", lambda children: [])

    schedule.main(["--epic", "1", "--repo", "o/n", "--worktree-prefix", "dark-mode",
                   "--max-parallel", "2"])
    out = json.loads(capsys.readouterr().out)
    assert out["wave"] == [3]
```

The `child()` fixture needs a `repo` key for `main()`'s repo grouping; add
`"repo": "o/n"` to its defaults alongside `"slices": None`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k "halt_escape or main_counts" -v`
Expected: FAIL — `test_halt_escape_covers_a_child_between_slices` returns
`"transitive-block"`, and `test_main_counts_a_child_with_an_in_flight_slice_as_in_flight`
returns `wave == [3, 4]` because the busy child consumed no slot.

- [ ] **Step 3: Write the minimal implementation**

In `halt_reason`, extend the live-work escape:

```python
    if any(
        c["state"] == "OPEN"
        and (
            (c.get("pr") or {}).get("state") == "OPEN"
            or c.get("status") == "In Progress"
            or _incomplete_ledger(c)
        )
        for c in children
    ):
        return None
```

In `main()`, replace the `in_flight` sum:

```python
    in_flight = sum(
        1 for c in children
        if c["state"] == "OPEN" and not c["parked"] and child_holds_slot(c)
    )
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k "halt_escape or main_counts" -v`
Expected: PASS — 4 passed.

- [ ] **Step 5: Populate `child["slices"]` — without this the whole PR is a no-op**

Tasks 8 and 9 read `child.get("slices")`, but nothing fetches it. `_populate_prs`
has no ledger counterpart. Add one to `epic/scripts/schedule.py`:

```python
def _populate_slices(children):
    """Attach each child's parsed ledger as `child["slices"]`.

    None means the child has no ledger (pre-upgrade, or not yet posted) and the
    legacy rules apply. An unparseable ledger is NOT None — it sets
    `ledger_error` so the caller can park rather than silently fall back to the
    legacy path, which would treat a corrupt ledger as no ledger at all.
    """
    for child in children:
        child["slices"] = None
        child["ledger_error"] = None
        try:
            data = gh.run_json(
                ["issue", "view", str(child["number"]), "--repo", child["repo"],
                 "--json", "comments"]
            )
        except gh.GhError as err:
            child["ledger_error"] = err.stderr or str(err)
            continue

        comment = slices_mod.find_ledger_comment(data.get("comments") or [])
        if comment is None:
            continue
        try:
            child["slices"] = slices_mod.parse(comment["body"])
        except slices_mod.LedgerError as err:
            child["ledger_error"] = str(err)
```

Call it in `main()` immediately after `_populate_prs`:

```python
        _populate_prs(children, pr_maps)
        _populate_slices(children)
```

and surface unparseable ledgers in the payload so the driver parks instead of
guessing:

```python
    ledger_errors = [
        {"child": c["number"], "error": c["ledger_error"]}
        for c in children if c.get("ledger_error")
    ]
```

Add `"ledger_errors": ledger_errors,` to the printed payload.

Tests:

```python
def test_populate_slices_attaches_a_parsed_ledger(monkeypatch):
    body = ledger("- [x] 1. `a` — first — #1 MERGED", "- [ ] 2. `b` — second")
    monkeypatch.setattr(
        schedule.gh, "run_json",
        lambda args, cwd=None: {"comments": [{"id": "c1", "body": body, "createdAt": "x"}]},
    )
    kids = [child(12, 0)]
    schedule._populate_slices(kids)
    assert [r["slug"] for r in kids[0]["slices"]] == ["a", "b"]
    assert kids[0]["ledger_error"] is None


def test_populate_slices_leaves_none_when_no_ledger(monkeypatch):
    monkeypatch.setattr(
        schedule.gh, "run_json",
        lambda args, cwd=None: {"comments": [{"id": "c1", "body": "pin", "createdAt": "x"}]},
    )
    kids = [child(12, 0)]
    schedule._populate_slices(kids)
    assert kids[0]["slices"] is None
    assert kids[0]["ledger_error"] is None


def test_populate_slices_records_an_unparseable_ledger_without_falling_back(monkeypatch):
    """A corrupt ledger must not read as 'no ledger' — that would silently
    return the child to the legacy single-PR rules."""
    body = ledger("- [ ] 1. `a` — first", "- [>] 2. `b` — second")
    monkeypatch.setattr(
        schedule.gh, "run_json",
        lambda args, cwd=None: {"comments": [{"id": "c1", "body": body, "createdAt": "x"}]},
    )
    kids = [child(12, 0)]
    schedule._populate_slices(kids)
    assert kids[0]["slices"] is None
    assert kids[0]["ledger_error"] is not None
```

Run: `python -m pytest tests/test_epic_scripts.py -k populate_slices -v`
Expected: FAIL first (`AttributeError: module 'schedule' has no attribute
'_populate_slices'`), then PASS after the implementation — 3 passed.

- [ ] **Step 6: Run the whole suite, commit, and open PR 5**

Run: `python -m pytest tests/ -q`
Expected: PASS.

```bash
git add epic/scripts/schedule.py tests/test_epic_scripts.py
git commit -m "feat(epic): count a slice-owning child against max_parallel

in_flight and runnable stay disjoint by splitting on dispatchability rather
than on PR state: a child whose next row is in flight holds a slot and is not
waved; a child whose next row is not-started is waved and consumes capacity
when picked. halt_reason's live-work escape reads the ledger too, so an epic
mid-sequence never false-halts."
git push
gh pr create --base main \
  --title "feat(epic): scheduler honours the slice ledger" \
  --body "$(cat <<'BODY'
Part of the multi-PR-per-child work. **This is the behaviour switch** — the
small diff that turns on the mechanism landed in PRs 1-4.

A child carrying a ledger is now scheduled from it: dispatchable when its next
non-merged row is not-started, holding a slot when a drive owns that row.
Children with no ledger are unaffected.

Spec: `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

## Test plan
- `python -m pytest tests/test_epic_scripts.py -k "runnable or halt" -q`
- `python -m pytest tests/ -q` — full suite green.
BODY
)"
```

---

## PR 6 — preflight `--slice`

### Task 10: Narrow the `worktree-exists` suppression

**Files:**
- Modify: `epic/scripts/preflight.py:13-31` (`check`), `epic/scripts/preflight.py:55-93` (`_fetch`), `epic/scripts/preflight.py:96-113` (`main`)
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: `check(prefix, child, worktrees, max_concurrent, inside_worktree, invalid_start=False, slice_number=1, current_branch=None)`. `main()` gains `--slice` (int, default 1).

`worktrees` stays a list of basenames. `current_branch` is the branch checked
out in the child's own worktree, or `None`.

- [ ] **Step 1: Write the failing tests**

```python
def test_preflight_still_flags_worktree_exists_on_slice_one():
    trees = ["dark-mode-12"]
    assert "worktree-exists" in check("dark-mode", 12, trees, 3, False, slice_number=1)


def test_preflight_allows_reuse_on_slice_two_when_on_the_previous_slice_branch():
    trees = ["dark-mode-12"]
    violations = check("dark-mode", 12, trees, 3, False,
                       slice_number=2, current_branch="dark-mode-12-s1-model")
    assert violations == []


def test_preflight_allows_reuse_on_slice_two_when_already_on_its_own_branch():
    trees = ["dark-mode-12"]
    violations = check("dark-mode", 12, trees, 3, False,
                       slice_number=2, current_branch="dark-mode-12-s2-routes")
    assert violations == []


def test_preflight_still_flags_double_drive_on_an_unrelated_branch():
    """The suppression must not blind the only mechanical tripwire for a
    genuine concurrent double-drive."""
    trees = ["dark-mode-12"]
    violations = check("dark-mode", 12, trees, 3, False,
                       slice_number=2, current_branch="dark-mode-12-s5-other")
    assert "worktree-exists" in violations


def test_preflight_flags_double_drive_when_branch_is_unknown():
    trees = ["dark-mode-12"]
    violations = check("dark-mode", 12, trees, 3, False,
                       slice_number=2, current_branch=None)
    assert "worktree-exists" in violations


def test_preflight_concurrency_cap_still_fires_on_a_later_slice():
    trees = ["dark-mode-12", "dark-mode-13", "dark-mode-14"]
    violations = check("dark-mode", 12, trees, 3, False,
                       slice_number=3, current_branch="dark-mode-12-s2-routes")
    assert "concurrency-cap" in violations
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k preflight -v`
Expected: FAIL — `TypeError: check() got an unexpected keyword argument 'slice_number'`.

- [ ] **Step 3: Write the minimal implementation**

Replace `check` in `epic/scripts/preflight.py`:

```python
def check(prefix, child, worktrees, max_concurrent, inside_worktree,
          invalid_start=False, slice_number=1, current_branch=None):
    """Return sorted violation codes; empty means preflight passes."""
    violations = []
    try:
        validate_prefix(prefix)
    except ConfigError:
        return ["prefix-invalid"]

    owned = [w for w in worktrees if re.fullmatch(re.escape(prefix) + r"-\d+", w)]
    if f"{prefix}-{child}" in owned and not _expected_slice_reuse(
        prefix, child, slice_number, current_branch
    ):
        violations.append("worktree-exists")
    if len(owned) >= max_concurrent:
        violations.append("concurrency-cap")
    if inside_worktree:
        violations.append("nested-worktree")
    if invalid_start:
        violations.append("invalid-start")
    return sorted(violations)


def _expected_slice_reuse(prefix, child, slice_number, current_branch):
    """Is an existing worktree for this child the legitimate slice-reuse path?

    Only for slice 2 onward, and only when the worktree sits on this child's
    own slice k-1 or slice k branch — the two states the drive loop can
    legitimately leave behind. `worktree-exists` is the only mechanical
    tripwire for a genuine concurrent double-drive, which SKILL.md declares
    HARD, so the suppression stays as narrow as the reuse it enables. An
    unknown branch is never assumed safe.
    """
    if slice_number < 2 or not current_branch:
        return False
    return current_branch in {
        f"{prefix}-{child}-s{slice_number - 1}-",
        f"{prefix}-{child}-s{slice_number}-",
    } or any(
        current_branch.startswith(f"{prefix}-{child}-s{k}-")
        for k in (slice_number - 1, slice_number)
    )
```

In `_fetch`, also return the child's own worktree branch. Change the return
line and add the lookup just above it:

```python
    child_branch = None
    for e in entries:
        if os.path.basename(e["path"].rstrip("/")) == f"{prefix}-{child}":
            child_branch = e.get("branch")
            break

    return names, inside_worktree, invalid_start, child_branch
```

`_fetch` now needs the child number, so change its signature to
`def _fetch(prefix, child):`.

In `main()`:

```python
    parser.add_argument("--slice", type=int, default=1, dest="slice_number")
```

and:

```python
    try:
        names, inside_worktree, invalid_start, child_branch = _fetch(args.prefix, args.child)
    except gh.GhError as err:
        ...

    violations = check(
        args.prefix, args.child, names, args.max_concurrent, inside_worktree,
        invalid_start, args.slice_number, child_branch,
    )
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k preflight -v`
Expected: PASS — the six new tests plus the existing preflight tests. Existing
`_fetch` tests will need their unpacking updated to four values; update them
without changing what they assert.

- [ ] **Step 5: Run the whole suite, commit, and open PR 6**

Run: `python -m pytest tests/ -q`

```bash
git add epic/scripts/preflight.py tests/test_epic_scripts.py
git commit -m "feat(epic): allow worktree reuse across slices, narrowly

preflight runs before every drive, so a retained worktree would trip
worktree-exists on every slice after the first. The suppression is limited to
slice 2 onward with the worktree on this child's own slice k-1 or k branch:
any other branch, or an unknown one, still violates, because this is the only
mechanical tripwire for a concurrent double-drive."
git push
gh pr create --base main \
  --title "feat(epic): preflight --slice" \
  --body "$(cat <<'BODY'
Part of the multi-PR-per-child work.

Spec: `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

## Test plan
- `python -m pytest tests/test_epic_scripts.py -k preflight -q` — includes the
  negative cases proving the double-drive tripwire survives.
- `python -m pytest tests/ -q` — full suite green.
BODY
)"
```

---

## PR 7 — `status.py` slice reporting and drift

### Task 11: Report slice progress and detect ledger drift

**Files:**
- Modify: `epic/scripts/status.py`
- Test: `tests/test_epic_scripts.py`

**Interfaces:**
- Consumes: `slices.parse`, `slices.is_complete`, `slices.LedgerError`; `schedule.discover_slice_prs`, `schedule.select_child_pr`.
- Produces: `slice_drift(children) -> list[dict]` — each `{"child": int, "kind": str}` with `kind` in `{"done-with-incomplete-ledger", "title-ledger-mismatch", "unparseable-ledger"}`. `status.main` gains `--worktree-prefix` and reports `slices` per child.

- [ ] **Step 1: Write the failing tests**

```python
def test_slice_drift_flags_a_done_child_with_an_incomplete_ledger():
    kids = [child(9, 0, state="CLOSED", status="Done", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "merged", "pr": 1},
        {"index": 2, "slug": "b", "summary": "second", "state": "todo", "pr": None},
    ])]
    assert status.slice_drift(kids) == [
        {"child": 9, "kind": "done-with-incomplete-ledger"},
    ]


def test_slice_drift_accepts_a_done_child_with_a_complete_ledger():
    kids = [child(9, 0, state="CLOSED", status="Done", slices=[
        {"index": 1, "slug": "a", "summary": "first", "state": "merged", "pr": 1},
    ])]
    assert status.slice_drift(kids) == []


def test_slice_drift_flags_a_pr_title_that_disagrees_with_the_ledger():
    kids = [child(9, 0, status="In Review",
                  pr={"number": 77, "state": "OPEN", "title": "[1/3] auth model"},
                  slices=[
                      {"index": 1, "slug": "a", "summary": "first", "state": "merged", "pr": 1},
                      {"index": 2, "slug": "b", "summary": "second",
                       "state": "in_flight", "pr": 77},
                  ])]
    assert status.slice_drift(kids) == [
        {"child": 9, "kind": "title-ledger-mismatch"},
    ]


def test_slice_drift_accepts_a_matching_pr_title():
    kids = [child(9, 0, status="In Review",
                  pr={"number": 77, "state": "OPEN", "title": "[2/2] token refresh"},
                  slices=[
                      {"index": 1, "slug": "a", "summary": "first", "state": "merged", "pr": 1},
                      {"index": 2, "slug": "b", "summary": "second",
                       "state": "in_flight", "pr": 77},
                  ])]
    assert status.slice_drift(kids) == []


def test_slice_drift_ignores_children_without_a_ledger():
    assert status.slice_drift([child(9, 0, status="Done", state="CLOSED")]) == []
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_epic_scripts.py -k slice_drift -v`
Expected: FAIL — `AttributeError: module 'status' has no attribute 'slice_drift'`.

- [ ] **Step 3: Write the minimal implementation**

Add to `epic/scripts/status.py`:

```python
import re

import slices as slices_mod

_TITLE_SLICE_RE = re.compile(r"^\[(?P<k>\d+)/(?P<n>\d+)\]")


def slice_drift(children):
    """Ledger states that contradict reality, as drift records.

    A closed or Done child with slices outstanding is the unrecoverable case
    the fail-closed rule exists to prevent, so it is reported loudly rather
    than inferred away.
    """
    drift = []
    for child in children:
        rows = child.get("slices")
        if rows is None:
            continue

        complete = slices_mod.is_complete(rows)
        if not complete and (child.get("state") == "CLOSED" or child.get("status") == "Done"):
            drift.append({"child": child["number"], "kind": "done-with-incomplete-ledger"})
            continue

        pr = child.get("pr") or {}
        match = _TITLE_SLICE_RE.match(pr.get("title") or "")
        if match:
            nxt = slices_mod.next_slice(rows)
            expected = (nxt["index"] if nxt else len(rows), len(rows))
            if (int(match.group("k")), int(match.group("n"))) != expected:
                drift.append({"child": child["number"], "kind": "title-ledger-mismatch"})
    return drift
```

`status.py` must also populate `child["slices"]` before it can report on them.
Reuse the same shape as `schedule._populate_slices` (Task 9, step 5) — import it
rather than duplicating it:

```python
from schedule import _populate_slices
```

and call it alongside the existing PR population in `status.main`.

Add `--worktree-prefix` to `status.main`'s parser and include a per-child
`slices` field in its report:

```python
    parser.add_argument("--worktree-prefix", required=True)
```

For each child in the report payload, add:

```python
        "slices": None if rows is None else {
            "merged": sum(1 for r in rows if r["state"] == "merged"),
            "total": len(rows),
            "complete": slices_mod.is_complete(rows),
        },
```

and add `"slice_drift": slice_drift(children)` to the top-level payload.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_epic_scripts.py -k slice_drift -v`
Expected: PASS — 5 passed.

- [ ] **Step 5: Run the whole suite, commit, and open PR 7**

Run: `python -m pytest tests/ -q`

```bash
git add epic/scripts/status.py tests/test_epic_scripts.py
git commit -m "feat(epic): report slice progress and ledger drift

A closed or Done child with slices outstanding is reported as drift rather
than inferred away — it is the unrecoverable case the fail-closed rule exists
to prevent, and a human needs to see it."
git push
gh pr create --base main \
  --title "feat(epic): slice reporting and drift in status.py" \
  --body "$(cat <<'BODY'
Part of the multi-PR-per-child work.

Spec: `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

## Test plan
- `python -m pytest tests/test_epic_scripts.py -k slice_drift -q`
- `python -m pytest tests/ -q` — full suite green.
BODY
)"
```

---

## PR 8 — driver prose

### Task 12: Rewrite the drive loop in `epic/skills/epic/SKILL.md`

**Files:**
- Modify: `epic/skills/epic/SKILL.md`
- Test: `tests/test_skills_lint.py` (existing lint must stay green)

**Interfaces:**
- Consumes: every script behaviour from Tasks 1–11.
- Produces: no code. This is the recipe the driver follows.

This task is prose, so it has no red/green cycle of its own. Its gate is the
skills lint plus a careful read against the spec. Make each edit, then run the
lint.

- [ ] **Step 1: Amend the worktree HARD constraint (`SKILL.md:130-131`)**

Change *"on branch `${worktree_prefix}-<n>`"* to name the slice-branch scheme:
the worktree is created on `${worktree_prefix}-<n>-s1-<slug>` and swaps to each
subsequent slice branch as slices land. Every other clause — deterministic
path, never reused for a different issue, never nested, per-issue uniqueness,
concurrency cap, auto-clean on merge only — is unchanged.

- [ ] **Step 2: Add `## PR slices` to the step-3 pin**

In the step-3 pin description, add the mandatory `## PR slices` section: an
ordered list of named slices, each with a one-line scope and acceptance
criteria. Record the two blocking findings — a slice that is not independently
mergeable, and two slices that are the same change — and the planning
heuristics in spec order (mechanism before behaviour; per layer; per call site;
per independent bug; pure-helper extraction). State that `N == 1` is legal.

- [ ] **Step 3: Restructure step 2 into once-per-child setup plus the per-slice loop**

Copy the drive loop from the spec's "The drive loop" section verbatim in
substance: setup (worktree, context, pin, ledger comment), then steps 1–7 per
slice, including the dispatcher-sets-the-mark rule, the budget check at first
green, and the 7a–7e ordering with its mode split.

- [ ] **Step 3b: Write the budget-breach procedure**

Copy the spec's "Budget breach" section: park the oversized diff at
`refs/epic/<n>/scratch-s<k>`, hard-reset the slice branch to `origin/main`,
split the in-flight slice in the ledger, re-dispatch slice `k` with the scratch
ref handed to the implementer to cherry-pick from, and delete the scratch ref
when slice `k` merges. Include the note that no force-push is ever implied,
because the budget check fires before the PR opens.

- [ ] **Step 3c: Write the migration rules**

Copy the spec's "Migration" section: a missing ledger falls back to the
Status-changed-age clock rather than the ledger-mutation clock; a ledger-less
In-Progress child with a confirmed-idle worktree is a resume candidate and the
resume synthesizes the ledger as its first act; a pin already carrying a
`## PR slices` section rebuilds the ledger from that section rather than
synthesizing a single slice; merge-phase step 4 treats a no-ledger child as a
final slice. State that an unparseable ledger is never synthesized over — it
parks.

- [ ] **Step 4: Amend merge-phase step 4**

Split it: non-final slice MERGED goes to drive-loop step 7 (ledger rewrite,
branch swap, Status back to In Progress, never close the child); final slice
MERGED keeps today's close / Done / sweep path.

- [ ] **Step 5: Replace the recovery rules with the ledger-driven table**

Copy the spec's recovery table, including the note that it is evaluated every
cycle for every incomplete-ledger child, and the MERGED-is-routine rationale.

- [ ] **Step 6: Update the counters and the tunables list**

`CHILD_DRIVE_CEILING_S`, `REPIN_ATTEMPTS`, and the convergence history become
per slice; `CONFLICT_ATTEMPTS` is per slice PR; add `RESLICE_ATTEMPTS=1` to the
`Tunables (do not exceed)` list; re-key the abandoned-child heuristic to the
ledger's last mutation, with the Status-age fallback for a child that has no
ledger.

- [ ] **Step 7: Update the `run` mode dispatch rule**

The dispatcher sets the `[>]` mark immediately before starting each drive
subagent, alongside the existing HARD Status = In Progress rule. Add
`--worktree-prefix` to the documented `schedule.py` and `status.py`
invocations.

- [ ] **Step 8: Update `--stop-at-pr` reporting**

Add the `slice k/N` field and the ledger state to the report contract.

- [ ] **Step 9: Run the lint and the suite**

Run: `python -m pytest tests/test_skills_lint.py -v`
Expected: PASS.

Run: `python -m pytest tests/ -q`
Expected: PASS.

- [ ] **Step 10: Commit and open PR 8**

```bash
git add epic/skills/epic/SKILL.md
git commit -m "feat(epic)!: drive each child as a sequence of small PRs

The drive step becomes once-per-child setup plus a per-slice loop. Each slice
is cut from origin/main after the previous merges, opens its own small PR, and
goes through the existing width-1 merge queue unchanged.

The drive subagent owns steps 1-5 and the run loop owns 6-7: letting the
merge-phase executor loop back into implementation would put the next slice's
whole drive inside merge-queue marshalling, inverting the serialization the
width-1 queue exists to provide.

BREAKING CHANGE: interactive next drives one slice and stops, not one child.
Driving a multi-PR child to completion is run's job."
git push
gh pr create --base main \
  --title "feat(epic)!: drive children as slice sequences" \
  --body "$(cat <<'BODY'
Part of the multi-PR-per-child work. This is the driver recipe; the scripts it
calls landed in PRs 1-7.

Spec: `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

**Breaking:** interactive `next` now drives one slice and stops.

## Test plan
- `python -m pytest tests/test_skills_lint.py -q`
- `python -m pytest tests/ -q` — full suite green.
- Read against the spec's drive-loop, recovery, and counters sections.
BODY
)"
```

---

## PR 9 — supporting prose

### Task 13: `create`, `migrate`, and `README`

**Files:**
- Modify: `epic/skills/create/SKILL.md:42,74`, `epic/skills/migrate/SKILL.md:38,76`, `epic/README.md`
- Test: `tests/test_skills_lint.py`

- [ ] **Step 1: Re-scope children in `create/SKILL.md`**

Line 42: change "single PR, TDD-able, sized ≤ ~1 day of driving" to "one
coherent deliverable, TDD-able, sized ≤ ~1 day of driving, with at least one
plausible slice seam". Line 74: change the decomposition criterion from
"crisply sized (≤ ~1 day, one repo, one PR)" to "crisply sized (≤ ~1 day, one
repo), each cuttable at a mechanism/behaviour seam".

Children do **not** get smaller. State that explicitly, so a future reader does
not re-derive the rejected option.

- [ ] **Step 2: Document `pr_budget` in `create/SKILL.md`**

Add the `pr_budget` block to the epic.yaml documentation with its three keys
and their defaults, noting that an absent block means built-in defaults and
that the fallback is named in the report.

- [ ] **Step 3: Carry `pr_budget` forward in `migrate/SKILL.md`**

Add `pr_budget` to the "Carry forward" list at line 38 and the config-key list
at line 76.

- [ ] **Step 4: Document the slice model in `epic/README.md`**

Add a short section: what a slice is, the ledger comment, the branch naming
convention, `pr_budget`, and the new `--worktree-prefix` flag on `schedule.py`
and `status.py`. Note that interactive `next` drives one slice.

- [ ] **Step 5: Run the lint and the suite**

Run: `python -m pytest tests/ -q`
Expected: PASS.

- [ ] **Step 6: Commit and open PR 9**

```bash
git add epic/skills/create/SKILL.md epic/skills/migrate/SKILL.md epic/README.md
git commit -m "docs(epic): re-scope children around slice seams

Children are not smaller under the slice model — one child now yields several
PRs. The create-time criterion changes from 'does this fit in one PR?' to 'can
this be cut at a mechanism/behaviour seam?'."
git push
gh pr create --base main \
  --title "docs(epic): slice model in create, migrate, and README" \
  --body "$(cat <<'BODY'
Final PR of the multi-PR-per-child work.

Spec: `docs/superpowers/specs/2026-08-25-epic-multi-pr-slices-design.md`

## Test plan
- `python -m pytest tests/ -q` — full suite green.
BODY
)"
```

---

## Verification

After PR 9 merges, confirm end to end:

- [ ] `python -m pytest tests/ -q` — full suite green on `main`.
- [ ] `python epic/scripts/slices.py --repo <owner/name> --child <n>` against a
  real child with a hand-written ledger comment returns the expected payload
  and exit code.
- [ ] `python epic/scripts/schedule.py --epic <n> --repo <owner/name>
  --worktree-prefix <prefix> --max-parallel 3` on a live epic with no ledgers
  anywhere produces the same wave and queue as before the change. This is the
  regression that matters most: existing epics must be untouched.
- [ ] `python epic/scripts/preflight.py --prefix <p> --child <n>
  --max-concurrent 3 --slice 1` still reports `worktree-exists` for an existing
  worktree.
