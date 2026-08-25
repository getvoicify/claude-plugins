# Epic plugin: many small PRs per child issue

**Date:** 2026-08-25
**Status:** Approved design (rev 4, post three adversarial review rounds), pending implementation plan

## Problem

The `epic` plugin drives each child issue to exactly one pull request. That
invariant is load-bearing in five places:

- `epic/scripts/schedule.py:35` — `runnable()` excludes any child with a PR.
- `epic/scripts/schedule.py:191` — `_fetch_pr_map()` maps one PR per child via
  `closingIssuesReferences`.
- `epic/skills/epic/SKILL.md` step 7 — `gh pr create` with body `Closes #<n>`.
- `epic/skills/epic/SKILL.md` merge phase step 4 — MERGED implies the child
  issue closes, Status becomes Done, and the worktree is swept.
- `epic/skills/create/SKILL.md:42,74` — children are sized "one repo, one PR".

The consequence is that a child sized at roughly one day of driving produces a
single large diff. Large diffs make review difficult and error-prone, and
defects get through.

## Goal

A child issue yields as many pull requests as its requirements need. Each PR is
the barest reviewable unit that leaves the tree correct, green, and deployable
on its own.

Children do not get smaller. The change is that one child now produces a
sequence of small PRs instead of one large one.

## Decisions

| Question | Decision |
|---|---|
| How are cuts decided? | A planned slice list in the pin, with a diff-size budget as a backstop. |
| How do slice PRs relate on git? | Sequential onto `main`: slice `k+1` is cut from `origin/main` only after slice `k` merges. |
| Where does slice state live? | A single machine-parseable ledger comment on the child issue. |
| How are slice PRs discovered? | Branch-name convention plus a body back-reference — see "Slice-PR discovery". |
| Concurrency | A child with an incomplete ledger holds a `max_parallel` slot while a slice PR is open, and is dispatched ahead of untouched Todo children when it is between slices. |
| Budget metric | Changed lines in non-test, non-generated files. Default ceiling 400. |
| Implementation shape | A new deterministic module, `epic/scripts/slices.py`, consumed by `schedule.py`, `status.py`, `preflight.py`, and the skill prose. |

Stacked branches were rejected: base retargeting on every merge, required
checks running against a non-`main` base, and conflict cascades are substantial
new machinery in `mergeability.py` and `schedule.py`, and the width-1 FIFO merge
queue already gives sequential-onto-main exactly what it needs.

Slices as GitHub sub-issues were rejected: it multiplies issue count and
collapses back into "make children smaller", which is not the requested shape.

## The slice contract

A slice is independently mergeable. After it lands, `main` is green and
coherent. No slice may leave half-wired code that only makes sense after a later
slice; if a behaviour cannot ship alone, it ships behind a flag, or the seam is
in the wrong place.

Each slice carries its own acceptance criteria and its own failing-test-first
cycle. Tests ship inside the slice they cover, never as a slice of their own.

A one-slice plan is legal and is exactly today's behaviour. `N == 1` is never
by itself a planning defect.

### Slice-planning heuristics

Ordered; first applicable seam wins.

1. **Mechanism before behaviour.** Land the plumbing, data, or instrumentation
   in a PR that changes nothing observable, then land the small PR that switches
   behaviour onto it. The risky diff ends up tiny.
2. **Per layer** — schema, then repository, then service, then route.
3. **Per call site.**
4. **Per independent bug.**
5. **Pure-helper extraction separate from its use.**

Docs and config changes are separated from code changes.

"These belong together" is a blocking review finding unless the pin states in
one sentence why no seam exists.

## The pin gains a slice plan

The step-3 adversarial pin gains a mandatory `## PR slices` section: an ordered
list of named slices, each with a one-line scope and its acceptance criteria.

It is attacked by the same adversarial reviewer rounds and scored by the same
`converge.py` verdicts as the rest of the pin. Two findings are blocking:

- a slice that is not independently mergeable;
- two slices that are the same change.

The pin is posted as a child-issue comment before any code, unchanged from
today.

## The ledger

Immediately after the pin, the driver posts a **second, separate** child-issue
comment — the ledger — delimited so `slices.py` can locate and rewrite it:

```
<!-- epic:slices v1 -->
- [x] 1. `auth-model` — users table + migration — #211 MERGED
- [>] 2. `token-refresh` — refresh endpoint + expiry — #214 OPEN
- [ ] 3. `session-wiring` — middleware hookup
<!-- /epic:slices -->
```

Three row states, and they are exhaustive:

| Row | Meaning | Scheduler reads it as |
|---|---|---|
| `[x] k. … — #<pr> MERGED` | slice merged | history |
| `[>] k. … — #<pr> OPEN` | slice PR is open | **in flight** — holds a slot |
| `[>] k. … ` (no PR number) | a drive is implementing it, or crashed mid-implementation | **in flight** — holds a slot |
| `[ ] k. …` | not started | idle |

**The ledger is the drive-liveness signal.** This matters more than it looks.
Today, Project Status = In Progress is the only `gh`-observable marker meaning
"a drive is currently working this child", and `SKILL.md:459-464` calls setting
it before dispatch HARD precisely because without it "a dispatched-but-not-yet-
PR-opened child looks identical to an untouched Todo child … so it gets
dispatched a SECOND time". The per-slice loop returns Status to In Progress
between slices (drive-loop step 7d), which would destroy that signal — an
actively-implementing child and an idle between-slices child would look
identical.

So the `[>]`-without-PR row carries it instead: it means *a drive owns this
slice right now*. A child whose next non-merged row is `[ ]` is idle and
dispatchable; a child whose next non-merged row is `[>]` is not.

**The DISPATCHER sets the mark, not the drive (HARD).** The run loop — or the
interactive driver — writes the `[>]` row immediately before starting the drive
subagent, mirroring `SKILL.md:457-459`, which sets Status = In Progress
*"Before each child's drive subagent starts"* and calls it HARD for exactly this
reason. Setting it inside the drive instead would open a window — a `git fetch`
wide — in which a dispatched child's next row still reads `[ ]` and a concurrent
scheduler cycle re-dispatches it. That window is zero today; it must stay zero.
Drive-loop step 2 therefore *verifies* the mark and sets it only if absent,
which covers interactive resumes.

### Well-formedness (HARD, enforced by `parse()`)

Rows must appear in the order `[x]*` then **at most one** `[>]` then `[ ]*`.
Anything else — a `[ ]` ahead of the `[>]`, two `[>]` rows — is unparseable and
parks.

This is not tidiness. Eligibility and `in_flight` both key off *the first
non-merged row*; if an amendment could insert an unstarted row ahead of the
in-flight one, a child with an open slice PR would read as idle, release its
slot, and be double-dispatched. The amendment rules below carry the
corresponding constraint: new slices may only be inserted **after** the
in-flight slice.

`schedule.py`'s pure functions do no I/O (`schedule.py:1-2`), so every signal
they consume must be derivable from what `main()` fetched. The ledger is.

One comment, edited in place as slices land. It is the child's slice state;
nothing else records it.

### Amendment rules

- **Merged slices are immutable history.** Never rewritten, never removed.
- **The in-flight slice may be split** — this is what a budget breach does. Its
  remainder becomes a new slice inserted after it.
- **Unstarted slices may be freely re-planned** — but only ever inserted,
  reordered, or removed **after** the in-flight slice, per the well-formedness
  invariant above.

Every amendment posts as a child comment naming what changed and why, in the
same shape as a pin amendment.

### PR body semantics

- Non-final slices: `Part of #<n>` — deliberately non-closing, so
  `closingIssuesReferences` continues to map exactly one PR to the child issue.
- Final slice: `Closes #<n>`.
- Every slice PR title is prefixed `[k/N]`.
- Every slice PR body links the ledger comment and lists already-merged slices.

## Slice-PR discovery

This section exists because the original design deliberately emptied
`closingIssuesReferences` for non-final slices without providing a replacement.
Every deterministic component resolves child→PR through that map — `merge_queue`
(`schedule.py:59-67` via `became_ready_at`, `schedule.py:49-51`), `in_flight`
(`schedule.py:365-369`), `watch_report` (`status.py:59`), and every recovery
rule in `SKILL.md`. Without a replacement, slice PRs 1..N-1 are invisible to the
whole machine and can never merge in `run` mode.

**Branch convention.** Slice `k` of child `<n>` is branch
`${worktree_prefix}-<n>-s<k>-<slug>`. This keeps the existing prefix convention,
so `preflight.py`'s worktree-basename regex
(`re.fullmatch(re.escape(prefix) + r"-\d+", w)`, `preflight.py:22`) is untouched.

**Recognition requires two independent signals**, both of which must hold:

1. `headRefName` matches `^{worktree_prefix}-{child}-s(\d+)-`;
2. the PR body contains `Part of #<child>` or `Closes #<child>`.

Two signals keep discovery fail-closed: a stray branch that merely looks like a
slice is not adopted, and a slice PR whose body was mangled is not silently
dropped into the wrong child.

**Implementation.** The GraphQL PR query in both `schedule.py` and `status.py`
gains `headRefName` and `body`. `_fetch_pr_map` maps a child to its slice PRs in
addition to its closing PR.

`schedule.py` and `status.py` gain a `--worktree-prefix` flag. **One value per
invocation**: `worktree_prefix` is a Layer-1 `epic-config` key (`SKILL.md:70`,
`create/SKILL.md:113`), not per-repo — Layer-2 `epic.yaml` has no prefix key at
all. It is therefore identical for every child of the epic regardless of which
repo the child lives in, and cross-repo epics are safe because `_fetch_pr_maps`
(`schedule.py:203-208`) already scopes discovery per child repo.

**Which PR populates `child["pr"]` (HARD).** `_populate_prs` (`schedule.py:298`)
attaches exactly one PR per child, and `became_ready_at`, `merge_queue`,
`halt_reason`, and the new `in_flight` rule all read it. The existing map is
built with `setdefault` over an `UPDATED_AT DESC` ordering (`schedule.py:141`,
`199`), so without an explicit rule a merged slice PR that was commented on
after the open one would win the slot — and a child mid-review would read as
between-slices, become eligible, and be double-dispatched. Precedence:

1. an **OPEN** discovered slice PR wins;
2. otherwise the discovered slice PR with the highest `k`;
3. the closing PR (`Closes #<n>`) is kept in a separate field for final-slice
   and sweep logic — it never competes for the slot.

## `epic/scripts/slices.py`

New deterministic module. Prose calls it; it is the authority on slice state.

API:

- `parse(comment_body) -> list[Slice]` — raises on a malformed ledger.
- `render(slices) -> str` — round-trips with `parse`.
- `next_slice(slices) -> Slice | None` — the first non-merged slice.
- `is_complete(slices) -> bool`
- `budget(repo_path, base, config) -> dict` — changed lines against `base`
  (default `origin/main`), partitioned by the configured test and exclude globs.

CLI, matching the JSON shape of the plugin's other scripts:

```
python epic/scripts/slices.py --repo <owner/name> --child <n>
{"slices": [...], "next": {"index": 2, "slug": "token-refresh", "state": "open",
 "pr": 214}, "complete": false, "total": 3, "merged": 1}
```

### Fail-closed rule (HARD)

An unparseable ledger on a child NEVER reads as complete. It parks with a
diagnostic naming the child, the same way `epic_complete([])` is treated as a
recovery failure rather than as success. Closing a child whose slices 3 through
5 were never written is unrecoverable.

A **missing** ledger is different from an unparseable one — see "Migration".

## Migration

A child that was already mid-drive when this ships has no ledger.

**The resume path performs the synthesis** — and a missing ledger must not
deadlock before it gets there. A ledger-less In-Progress child is counted in
`in_flight` by the legacy rule and excluded from `eligible` by the no-ledger
rule, so nothing would ever touch it; and the abandoned-child heuristic cannot
rescue it either, because that clock is re-keyed to the ledger's last mutation,
which for this child does not exist. Three rules close it:

- A **missing** ledger falls back to the existing Status-changed-age clock
  (`SKILL.md:554-556`), not the ledger-mutation clock.
- A ledger-less In-Progress child with a confirmed-idle worktree is a **resume
  candidate**, exactly as `SKILL.md:548-556` already describes; the resume
  synthesizes the ledger as its first act.
- Merge-phase step 4 treats a no-ledger child as a **final slice** — today's
  close / Done / sweep path.

Synthesis rule: if the child's pin already contains a `## PR slices` section,
rebuild the ledger from that section. Otherwise synthesize a single-slice ledger
(`[>] 1.` naming the existing branch, and its PR if one is open). That child then
continues exactly as today.

The fail-closed rule still applies to ledgers that exist but do not parse: those
park, they are never synthesized over.

## The drive loop

`Mode: next | <child#>` step 2 restructures into once-per-child setup followed by
a per-slice loop.

**Once per child:** worktree, context, pin (now including `## PR slices`),
ledger comment.

**Per slice, until `slices.py` reports `complete`:**

1. Cut `${worktree_prefix}-<n>-s<k>-<slug>` from freshly-fetched `origin/main`
   and check it out **in the child's existing worktree** — cut-if-absent, else
   just check out. No ledger mark here.
2. Verify the `[>]` mark the dispatcher set; set it if absent (interactive
   resume). Then the implementer subagent: TDD to the slice's acceptance criteria, full suite
   green. It is handed the budget up front and instructed to stop and report
   rather than exceed it.
3. **Budget check**, at first green, before the adversarial reviews — so a diff
   about to be split never burns two review rounds. On breach, see "Budget
   breach" below. Bounded by `RESLICE_ATTEMPTS` (1). A second breach on the same
   slice means the seam is wrong rather than the size: interactive ASKs, `run`
   parks.
4. `pre-review` gates, then the pre-PR adversarial reviews and `converge.py` —
   all unchanged, now scoped to the slice diff.
5. PR opened per the body semantics above. Project Status = **In Review**.
   Record the PR number in the ledger row.
6. Merge phase through the same width-1 FIFO merge queue, with the step-4
   amendment below.
7. On MERGED, in this order:
   a. rewrite the ledger row to `[x] … #<pr> MERGED`;
   b. if slices remain, cut and check out slice `k+1`'s branch from freshly
      fetched `origin/main` **in the same worktree** — still `[ ]` in the ledger,
      because the mark belongs to the dispatcher;
   c. only then delete slice `k`'s branch — git refuses to delete a branch that
      is checked out in a worktree, so (b) must precede (c);
   d. set Project Status back to **In Progress**;
   e. **hand off — and the handoff differs by mode** (see below).

   The ledger rewrite is (a), first, deliberately: a crash anywhere after it
   leaves a recoverable state, because the merge is already recorded.

### Who owns which step (HARD)

The per-slice loop must not be read as one actor looping. `SKILL.md:494-500`
establishes that merging is the one serialized step and everything upstream runs
across the wave concurrently; `SKILL.md:502-510` forbids a drive subagent from
rebasing for merge, arming `--auto`, or merging. A literal "loop to step 2" would
put slice `k+1`'s whole implementation — implementer subagent, budget check,
review rounds, PR-open — inside the width-1 merge-queue executor. That is the
serialization architecture inverted.

**In `run`:** the drive subagent owns steps 1–5 and returns. The run loop owns
steps 6–7. At 7e the merge-phase executor **returns**; the child's next row is
now `[ ]`, so it re-enters the wave on the next cycle and a *fresh* drive
subagent picks it up at step 1. Merge-queue marshalling never implements
anything.

**In interactive `next` / `<child#>`:** after 7d, **STOP** and report `slice
k/N` plus the ledger. Steps 7b and 7c still run, so the branch teardown is legal
and the worktree is left on slice `k+1`'s branch ready for the next invocation.

Only when the ledger is complete does the child issue close (the final slice's
`Closes #<n>` does it), Project Status become **Done**, and the worktree get
swept.

### Budget breach

The slice branch already holds red-green commits for scope that is about to be
deferred. That work is preserved, not discarded:

1. Park the oversized diff at `refs/epic/<n>/scratch-s<k>`.
2. Hard-reset the slice branch to `origin/main`.
3. Split the in-flight slice in the ledger: slice `k` keeps the in-scope part,
   its remainder is inserted as a new slice `k+1`, later slices renumber.
4. Re-dispatch slice `k`, handing the implementer the scratch ref to cherry-pick
   the in-scope part from.

The scratch ref is deleted when slice `k` merges.

**No force-push is ever implied.** The budget check fires at step 3 (first
green); the first push happens at step 5 (`gh pr create`, `SKILL.md:287`).
Nothing pushes before PR creation, and the budget is never re-checked after the
PR opens — so the hard-reset only ever rewrites unpushed local history, and the
scratch ref is local.

### Merge phase, step 4 amendment

`SKILL.md:421-423` currently reads, on MERGED: *"confirm the child issue
auto-closed (close it if not), Status = Done, sweep the worktree"*. Applied to a
non-final slice this force-closes a child with slices outstanding — precisely
the unrecoverable outcome the fail-closed rule exists to prevent.

Step 4 splits:

- **Non-final slice MERGED** → drive-loop step 7 above. Never close the child,
  never sweep the worktree, Status returns to In Progress.
- **Final slice MERGED** → the existing close / Done / sweep path, unchanged.

### Recovery

The interrupted-drive, closed-unmerged, and stateless-recovery rules in
`SKILL.md` currently determine "PR open vs no PR" from the closing-refs map, so
a mid-slice child reads as "no PR yet" and would be re-implemented on a branch
that already has an open PR. All three route through the ledger plus slice-PR
discovery instead:

| Ledger state | Slice PR state | Resume at |
|---|---|---|
| `next_slice(k)` | slice-`k` PR **MERGED** | drive-loop step 7 — record it, advance |
| `next_slice(k)` | slice-`k` PR OPEN | prose-gate resolution / merge for slice `k` |
| `next_slice(k)` | PR closed unmerged, branch survives | reuse the surviving slice branch; do not cut fresh |
| `next_slice(k)` | PR closed unmerged, branch gone | re-cut slice `k` fresh from `origin/main` |
| `next_slice(k)` | **no** slice-`k` PR in ANY state | drive-loop step 1 (cut-if-absent, else checkout), then step 2 |
| complete | — | close-out path, executed by the `run` loop's step-1 recovery |
| missing | — | synthesize per "Migration" |
| unparseable | — | park (fail-closed) |

**The table is evaluated every cycle, for every incomplete-ledger child.**
`run`'s step-1 recovery does this — it is not a crash-only path. Because
`in_flight` is now derived from ledger rows rather than PR state, a `[>]` row
whose PR reality contradicts it would otherwise hold a `max_parallel` slot
forever: a human closing a slice PR unmerged leaves `[>] k … OPEN` standing, the
watch's `pr-closed` event only stops watching (`SKILL.md:473-474`), and the
abandoned-child heuristic never matches (it keys on Status In Progress with no
PR; this child is In Review with a dead PR). So a `[>]` row contradicted by
discovered PR state is acted on **that same cycle** — MERGED goes to step 7,
CLOSED-unmerged goes to the resume-or-park rows below under the existing
ambiguity rule (`SKILL.md:194`) — never left waiting on a clock.

**The MERGED row is routine, not exotic.** The merge phase arms
`gh pr merge <pr> --auto` (`SKILL.md:411`), so a slice merges asynchronously —
while the session is dead, or simply between two wakes. The ledger then still
reads `[>] k … OPEN` even though the slice is on `origin/main`. Treating that as
"no PR" would re-implement a slice that already landed. Hence the "no PR" row is
defined as *no discovered slice-`k` PR in any state*, and MERGED gets its own
row.

The `next_slice(k)` + no-PR row resumes at **step 1**, not step 2, because the
slice branch may or may not have been cut yet — a crash between drive-loop 7a
and 7b leaves the ledger advanced with no branch for `k+1`, and resuming at
step 2 would TDD on top of the merged slice-`k` branch.

Interactive `next` selection ("no open PR") uses the same discovery, so it never
selects a child with an open slice PR.

### Knock-on changes to counters

Every per-child budget in `SKILL.md` was written for a single PR. Each is
restated:

- `CHILD_DRIVE_CEILING_S` (7200) — **per slice**.
- `REPIN_ATTEMPTS` (1) — **per slice**. Otherwise a five-slice child gets one
  re-pin across all five review loops and a stall in slice 4 goes straight to
  terminal park.
- Convergence history — **reset per slice**.
- `CONFLICT_ATTEMPTS` — **per slice PR** (already its natural scope; stated so
  it is not read as per-child).
- `STALL_ROUNDS` (2) — unchanged, per convergence loop.
- `RESLICE_ATTEMPTS` (1) — **new**, added to the `Tunables (do not exceed)` list
  in `SKILL.md`. A counter absent from that list is invisible to the driver.
- The abandoned-child heuristic keys off the **ledger's last mutation**, not
  "since Status last changed" — Status now oscillates every slice.

### Other knock-on changes

- Interactive `next` drives **one slice** and stops, reporting `slice k/N` and
  the ledger. Driving a whole multi-PR child unattended is what `run` is for.
- `--stop-at-pr` reporting gains a `slice k/N` field and the ledger state.
- The worktree HARD constraint (`SKILL.md:130-131`, "on branch
  `${worktree_prefix}-<n>`") is amended to name the slice-branch scheme.
- `--serial` is unaffected: it already drives wave members sequentially, and a
  child's slices were always sequential.

## Scheduler

### Eligibility is a filter, not a sort key

`runnable()` (`schedule.py:30-38`) filters on
`c.get("pr") is None and c.get("status") != "In Progress"` **before** sorting at
line 39. A sort-key change alone can never re-admit a mid-sequence child. The
predicate itself changes:

A child is eligible when it is OPEN, unparked, all blockers closed, and:

- **no ledger** → today's rule: no PR and Status is not In Progress. (Plus the
  resume-candidate carve-out in "Migration", which is what synthesizes one.)
- **incomplete ledger** → its next non-merged row is `[ ]`. A `[>]` row means a
  drive owns the slice — whether it holds an open PR or is mid-implementation —
  and the child is not dispatchable.
- **complete ledger** → never eligible; it is closing out.

Note what this replaces: "no drive active this cycle" is not something
`schedule.py` can compute, since its pure functions do no I/O. The `[>]` mark is
fetched state, so the predicate is decidable.

Sort key becomes `(0 if ledger_incomplete else 1, position, priority_rank,
number)`, so a child between slices is dispatched ahead of untouched Todo
children.

### Capacity accounting

`schedule.py:23-27` documents the invariant that `runnable()` and `in_flight`
must be **disjoint**, or a child both consumes a slot and re-appears in the
wave. The revised rule preserves it by splitting on dispatchability:

- `in_flight` — a child that holds a slot but is **not** dispatchable this
  cycle: an incomplete ledger whose next non-merged row is `[>]` (open slice PR
  or mid-implementation). Plus the legacy case (Status In Progress, no PR, no
  ledger), which the Migration carve-out drains.
- `eligible` — a child that is dispatchable, including an incomplete-ledger
  child between slices. Consumes capacity only when the wave picks it.

`capacity = max(0, max_parallel - in_flight)` is unchanged.

`halt_reason()`'s live-work escape counts an incomplete ledger as live work, so
the epic never false-halts mid-sequence.

## Status and drift

`status.py` gains `--worktree-prefix` and the same slice-PR discovery, so
`watch_report()` (`status.py:59`, which skips any PR not `OPEN` in the closing
map) can see slice PRs at all.

It reports `slices: k/N` per child and gains two drift checks:

- a child closed, or at Status Done, with an incomplete ledger;
- an open slice PR whose `[k/N]` title prefix disagrees with the ledger.

## Configuration

New `epic.yaml` block, overridable per-epic in `epic-config`:

```yaml
pr_budget:
  max_non_test_lines: 400
  test_globs:    ["tests/**", "**/*_test.py", "**/*.test.ts"]
  exclude_globs: ["**/*.lock", "**/__snapshots__/**", "**/generated/**"]
```

When absent, built-in defaults apply and the fallback is named in the report, in
the same shape as the existing missing-config path.

`migrate/SKILL.md` carries `pr_budget` forward.

## `preflight.py`

Gains `--slice k`. For `k >= 2`, an existing worktree for this child is the
**expected reuse path**, not a `worktree-exists` violation. Without this,
`preflight.py:23-24` fires on every slice after the first (preflight runs before
every drive, `SKILL.md:124`), and the loop would survive only by leaning on
crash-recovery prose written for crashes.

**The suppression is narrow, not blanket.** `worktree-exists` is the only
mechanical tripwire for the genuine concurrent double-drive case that
`SKILL.md:197-203` declares HARD. Suppress it only when the worktree's
checked-out branch is the child's own slice `k-1` or slice `k` branch — the two
legitimate reuse states — which `preflight.py` can already see from the porcelain
output it parses at `preflight.py:34-51`. Any other checked-out branch still
violates.

The `concurrency-cap` and `nested-worktree` checks still run on every slice.

## `create/SKILL.md`

Lines 42 and 74 change from "one PR" to "one coherent deliverable, no more than
about one day of driving, one repo, with at least one plausible slice seam".

The decomposition review criterion changes from "does this fit in one PR?" to
"can this child be cut at a mechanism/behaviour seam?".

## Testing

`tests/test_epic_scripts.py` gains:

**`slices.py`**

- ledger parse and render round-trip across all three row states;
- a malformed ledger raises rather than returning an empty list;
- **well-formedness**: `[ ]` before `[>]` raises; two `[>]` rows raise;
  `[x] [x] [>] [ ] [ ]` parses;
- an amendment inserting a slice before the in-flight slice is rejected;
- `next_slice` and `is_complete` across empty, partial, and complete ledgers;
- `budget` honours `test_globs` and `exclude_globs`;
- a one-slice ledger is valid and completes normally.

**Discovery**

- a PR matching the branch regex but missing the body back-reference is NOT
  adopted;
- a PR with the back-reference but a non-matching branch is NOT adopted;
- a matching slice PR appears in `merge_queue` and `watch_report`;
- **precedence**: a merged `s1` PR updated more recently than an open `s2` PR
  still yields the OPEN one as `child["pr"]`;
- with no open slice PR, the highest-`k` slice PR wins the slot.

**Scheduler**

- a child whose next non-merged row is `[ ]` is in the wave, ordered ahead of a
  Todo child;
- a child whose next non-merged row is `[>]` **with** an open PR counts toward
  `in_flight` and is NOT in the wave (disjointness);
- a child whose next non-merged row is `[>]` with **no** PR (mid-implementation)
  also counts toward `in_flight` and is NOT in the wave — this is the
  double-dispatch guard;
- `halt_reason()` does not halt on an incomplete ledger;
- drift detection for a Done child with an incomplete ledger.

**Recovery**

- a `[>] k … OPEN` row whose PR is actually MERGED resumes at step 7, not at
  implementation;
- a `next_slice(k)` with no slice-`k` PR in any state and no branch cuts fresh;
- a ledger-less In-Progress child is a resume candidate, not a permanent
  `in_flight` occupant;
- a ledger-less child whose pin has a `## PR slices` section rebuilds the ledger
  from the pin rather than synthesizing one slice;
- a `[>] k … OPEN` row whose PR was closed unmerged does not hold a slot
  indefinitely — it is resumed or parked on the next cycle;
- **mode split**: in `run`, a non-final MERGED returns from the merge executor
  and the child re-enters the wave with `[ ]` as its next row; interactive
  `next` stops after 7d with the worktree on slice `k+1`'s branch.

**`preflight.py`**

- `--slice 1` with an existing worktree still reports `worktree-exists`;
- `--slice 2` with an existing worktree on the child's own slice-1 or slice-2
  branch does not;
- `--slice 2` with an existing worktree on any OTHER branch still reports
  `worktree-exists` (the double-drive tripwire survives);
- `concurrency-cap` still fires at `--slice 3`.

## Files touched

New:

- `epic/scripts/slices.py`

Edited:

- `epic/scripts/schedule.py` — eligibility predicate, capacity accounting,
  discovery, `--worktree-prefix`
- `epic/scripts/status.py` — discovery, slice reporting, drift
- `epic/scripts/preflight.py` — `--slice`
- `epic/skills/epic/SKILL.md` — drive loop, merge step 4, recovery table,
  counters, worktree constraint, tunables
- `epic/skills/create/SKILL.md`
- `epic/skills/migrate/SKILL.md`
- `epic/README.md`
- `tests/test_epic_scripts.py`

## Out of scope

- Stacked / dependent PR branches.
- Parallel implementation of a child's slices.
- Automatic splitting of an already-written large diff into commits.
