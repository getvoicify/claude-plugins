---
name: epic
description: Drive a GitHub epic (sub-issues + a project board) — one PR slice per interactive invocation, N children in parallel under `run`
---

The text after the skill name is the epic/child reference.

You are driving a GitHub epic. Epics are issues with **native sub-issues** as children
and **native blocked-by relations** as the dependency graph; live state is tracked in
**the configured project board** (resolve its number `epic-config.project` → Layer-2
`planning.project` → STOP; there is no hardcoded default). New epics are homed in the
planning repo (`planning.repo` from the checkout's epic.yaml); children live in the
working repos. Legacy epics may be homed elsewhere — the `repo` field of the
epic-config decides.

Read `references/github-graphql.md` NOW — every GraphQL
incantation, project/field ID, lifecycle table, and the PR-mapping rule live there.

A child is driven as an ordered sequence of small PRs — its **slices** — recorded in a
ledger comment on the child issue. Each slice is cut from `origin/main` only after the
previous one merges, so slices never stack.

A `status` invocation only reports. A `next` / `<child#>` invocation drives at most ONE
SLICE **through merge**, then STOPs, reporting `slice k/N` and the ledger; only the
FINAL slice's merge closes the child, sets Status=Done and sweeps the worktree.
`--stop-at-pr` opts out of the merge phase (stop at PR-open, Status=In Review) —
forbidden on `run`. A `run` invocation loops the same per-slice mechanics autonomously
until the epic is done; driving a whole multi-PR child unattended is what `run` is for.

## Arguments

```
/epic <epic#> [status | next | run | <child#>] [--stop-at-pr] [--sweep] [--serial]
```

- `<epic#>` required. With no argument: list open epics and STOP — scope `--owner` to
  the cwd origin's owner (owner half of `git remote get-url origin`):
  `gh search issues --owner <owner> --state open "type:Epic" --json number,title,repository`
  falling back to label `tracking-epic` if issue types are not in use. If
  `git remote get-url origin` yields no owner (no `origin` remote, or the cwd is not a
  git repo), the no-arg listing itself asks the operator for an owner when a human is
  driving — never emit `gh search issues` with an unresolved `<owner>`; in
  `run`/non-interactive contexts it STOPs: "can't infer owner — pass an epic number or
  run from a repo checkout."
- Mode defaults to `status`.
- `--stop-at-pr`: valid on `next`/`<child#>` only. On `run` → STOP: "`--stop-at-pr` is
  not compatible with `run`; drop the flag or use `next`."
- `--sweep`: valid on `status` only. Opts into the destructive reconcile (worktree
  removal, branch deletion, Project-field mutation). Without it `status` is pure
  read-only and only REPORTS the drift + what `--sweep` would change.
- `--serial`: valid on `run` only. Drives one child at a time, as the pre-parallel
  driver did. On `status`/`next`/`<child#>` → STOP: "`--serial` applies to `run`
  only." If your harness supports subagents, `run` dispatches children in parallel
  by default; otherwise it drives serially automatically, making `--serial` a
  no-op there.

## Two-layer config — load fresh EVERY invocation (stateless recovery)

### Layer 1: per-epic `epic-config` (epic issue body)

1. Locate the epic issue — cwd repo FIRST:
   `gh issue view <epic#> --repo <cwd owner/name> --json body,state,title,number`. If
   not found there, fall back to `planning.repo` from the CWD CHECKOUT's epic.yaml — at
   Layer-1 load time no child has been selected yet, so the cwd checkout is the only
   Layer-2 source: check `.agents/epic.yaml` first, then `.claude/epic.yaml`, and read
   `planning.repo`. Neither the cwd repo nor a resolvable `planning.repo` locates the
   epic (or the cwd checkout has no epic.yaml) → interactive modes
   (`status`/`next`/`<child#>`) ASK the operator which repo homes it; `run` STOPs:
   "`run` aborted: cannot locate epic #<n> — no cwd match and no `planning.repo` in the
   cwd checkout's epic.yaml." Legacy epics homed in working repos are covered by the
   cwd-first order.
2. Parse and resolve BOTH layers with `python epic/scripts/config.py --epic <epic#>
   --repo <owner/name>`. It emits one resolved-config JSON object and is the only
   supported parser — never regex-extract the block by hand. It enforces the
   `epic` / `<epic#>` match, the kebab-case `worktree_prefix`, the D4 project
   order (`epic-config.project` → `planning.project` → STOP), and per-child-repo
   gate resolution. A `ConfigError` on stdout is a STOP in every mode.
   `epic-config` also accepts optional `max_parallel` (int, default 3) — the
   global cap on children in flight across all involved repos.
3. NO `children_source` key and NO `## Dependency model` section are expected:
   children come from the sub-issue API; blockers from native `blockedBy` relations.
   If the body still has a task-list (`- [ ] #NNN`) → STOP: "legacy epic — run
   `/epic:migrate <epic#>` first."

### Layer 2: per-repo epic.yaml

Carries what varies per repo: `toolchain` (commands + prefix + notes), `merge`
(method, `required_checks`, approvals, `require_last_push_approval`,
`required_review_thread_resolution`, `copilot_review` (bool — when true the driver
requests a Copilot review at PR creation and gates merge on its threads), strictness),
`docs` dirs, `worktrees`
(root, `max_concurrent`), `pr_budget` (`max_non_test_lines` — default 400 —
`test_globs`, `exclude_globs`: the slice diff-size backstop, overridable per-epic in
`epic-config`; `config.py` merges the two layers over the built-in defaults PER KEY
and always emits a full block, so an epic overriding one key never discards a
repo's others; where a value fell through to a default, NAME the fallback in the
report, the same shape as the existing missing-config path), and the `gates` catalog
(each: `hook` = `pre-review` |
`pr-test-plan`, `required_when`, `procedure`). Load it from the checkout of whichever
repo the CURRENT child lives in: check `.agents/epic.yaml` first, then
`.claude/epic.yaml`. Neither `.agents/epic.yaml` nor `.claude/epic.yaml` exists →
STOP: "repo <owner/name> has no epic.yaml — author `.agents/epic.yaml` before
driving children there."

Honor the target repo's `CLAUDE.md` and global CLAUDE.md throughout every drive (TDD,
context-mode routing, the Claude Review action gate, GitHub Copilot review, etc. —
`toolchain.notes` summarizes per-repo specifics but does not replace them).

### Checkout resolution (cross-repo children)

Children may live in a different repo than the cwd. Resolve the local checkout: scan
the cwd's parent directory for sibling checkouts whose `origin` matches the child's
`owner/name` (`git -C <dir> remote get-url origin`). No local checkout → STOP and ask
the operator to clone it; never drive via API-only edits.

### Missing or malformed config

- **Interactive modes** (`status`/`next`/`<child#>`): repair interactively — identify
  the precise gap; ask per missing field (via `AskUserQuestion` if your harness
  supports structured questions; otherwise as numbered plain-text questions, waiting
  for the reply) with defaults
  (`worktree_prefix` → kebab-slug of the epic title; `spec`/`runbook` → glob
  `<docs.spec_dir|runbook_dir>/*<slug>*.md` in `docs_repo`; a gate name unknown in EVERY
  involved repo's catalog → offer the catalog as multi-select + "drop it"; a truly novel
  gate is NOT inventable — STOP: "add gate `<name>` to `<repo>/.agents/epic.yaml` first"
  (a name valid in another involved repo's catalog is SKIPPED for the current child,
  never an error)). Offer to persist the
  repaired block via `gh issue edit --body-file`; declined → use for this invocation
  only.
- **`run` mode**: no interactive questions of any kind. Hard-stop: "`run` aborted: epic #<n>
  config missing/incomplete (`<field>`). Run `/epic <n> status` once interactively,
  then re-invoke."

## Worktree constraints (HARD — every drive, enforced in the child's repo checkout)

Run `python epic/scripts/preflight.py --prefix <worktree_prefix> --child <n>
--max-concurrent <worktrees.max_concurrent> --slice <k>` before any drive — `<k>`
is the slice about to be driven (default 1). An empty violation
list is the only pass. Any of `prefix-invalid`, `worktree-exists`,
`concurrency-cap`, `nested-worktree` → STOP, naming the code.

The constraints it enforces: one deterministic worktree per child at
`<worktrees.root>/${worktree_prefix}-<n>`, created on branch
`${worktree_prefix}-<n>-s1-<slug>` from latest `origin/main` and swapped to each
subsequent slice branch `${worktree_prefix}-<n>-s<k>-<slug>` as slices land — one
worktree per child throughout, never one per slice; never reused for a different
issue and never elsewhere;
never nested inside another worktree or started from `main`/detached HEAD;
per-issue uniqueness; and the per-repo concurrency cap. Auto-clean on merge ONLY,
and only on the FINAL slice's merge — never remove mid-flight, never between
slices, never on failure or at STOP.

At `--slice <k>` with `k >= 2` an existing worktree for this child is the EXPECTED
reuse path, so `worktree-exists` is suppressed — but narrowly: only when the
worktree sits on this child's own slice `k-1` or slice `k` branch, the two states
the per-slice loop can legitimately leave behind. Any OTHER checked-out branch
still violates, because `worktree-exists` is the only mechanical tripwire for the
genuine concurrent double-drive case. `concurrency-cap` and `nested-worktree` run
on every slice, unchanged.

## The slice ledger (the child's slice state — nothing else records it)

A child issue yields as many PRs as its requirements need. A **slice** is the
barest reviewable unit that leaves the tree correct, green and deployable on its
own: after it lands, `main` is green and coherent. No slice may leave half-wired
code that only makes sense after a later slice — if a behaviour cannot ship alone
it ships behind a flag, or the seam is in the wrong place. Each slice carries its
own acceptance criteria and its own failing-test-first cycle; tests ship INSIDE the
slice they cover, never as a slice of their own. `N == 1` is legal and is exactly
the pre-slice behaviour — it is never by itself a planning defect.

Immediately after the pin (setup step 3), the driver posts a **second, separate**
child-issue comment — the ledger — delimited so `slices.py` can find and rewrite
it in place. One comment, edited as slices land:

```
<!-- epic:slices v1 -->
- [x] 1. `auth-model` — users table + migration — #211 MERGED
- [>] 2. `token-refresh` — refresh endpoint + expiry — #214 OPEN
- [ ] 3. `session-wiring` — middleware hookup
<!-- /epic:slices -->
```

Three row states, and they are exhaustive: `[x] k. … — #<pr> MERGED` is history;
`[>] k. … — #<pr> OPEN` is an open slice PR; `[>] k. …` with NO PR number means a
drive owns that slice right now (it is implementing, or it crashed
mid-implementation); `[ ] k. …` is not started. Both `[>]` forms hold a
`max_parallel` slot.

**The ledger is the drive-liveness signal.** Project Status = In Progress can no
longer carry it, because the per-slice loop returns a child to In Progress between
slices — an actively-implementing child and an idle between-slices child would
look identical. The `[>]`-without-PR row carries it instead: a child whose next
non-merged row is `[ ]` is idle and belongs in the wave; a child whose next
non-merged row is `[>]` does not.

**The caller sets the `[>]` mark, not the drive (HARD).** Whoever starts a drive
writes the in-flight row immediately BEFORE starting it — the run loop before it
starts that child's drive subagent if your harness supports subagents, otherwise
before it drives that child inline; the interactive driver before it enters the
drive step. This mirrors the HARD Status = In Progress rule in `run`'s step 3, for
exactly the same reason: setting the mark INSIDE the drive would open a window — a
`git fetch` wide — in which a just-started child's next row still reads `[ ]` and a
concurrent scheduler cycle starts it a SECOND time. That window is zero today and
must stay zero. Drive-loop step 2 therefore only VERIFIES the mark and sets it if
absent, which covers interactive resumes.

**Before the ledger exists, Status carries liveness.** A fresh child has no row to
mark — slice 1's row does not exist until setup posts the ledger — so for a child
with NO ledger, Project Status = In Progress is the drive-liveness signal, exactly
as it is today, and `schedule.py` keeps excluding an In-Progress child from the
wave on that basis alone. The ledger takes over the instant setup posts it, born
with slice 1 already marked (setup step 4), so the handover leaves no gap in which
the child reads as idle.

**Well-formedness (HARD).** Rows must read `[x]*`, then AT MOST ONE `[>]`, then
`[ ]*`. Anything else — a `[ ]` ahead of the `[>]`, two `[>]` rows — is unparseable
and parks. This is not tidiness: eligibility and slot-holding both key off the
FIRST non-merged row, so a `[ ]` inserted ahead of the in-flight row would make a
child with an open slice PR read as idle, release its slot, and be driven twice.

**Amendment rules.** Merged slices are immutable history — never rewritten, never
removed. The in-flight slice may be SPLIT (that is what a budget breach does): its
remainder becomes a new slice inserted immediately after it. Unstarted slices may
be freely re-planned, but only ever inserted, reordered or removed AFTER the
in-flight slice, per the well-formedness invariant above. Every amendment posts as
a child comment naming what changed and why, in the same shape as a pin amendment.

**Branch convention, PR titles and PR bodies.** Slice `k` of child `<n>` lives on
branch `${worktree_prefix}-<n>-s<k>-<slug>`; its PR title is prefixed `[k/N]`; its
body links the ledger comment and lists the already-merged slices. Non-final slices
say `Part of #<n>` — deliberately non-closing, so `closingIssuesReferences` keeps
mapping exactly ONE PR to the child issue. The final slice says `Closes #<n>`.
Recognizing a PR as a slice PR requires BOTH signals — the branch name AND the body
back-reference — which keeps discovery fail-closed: a stray branch that merely
looks like a slice is not adopted, and a slice PR whose body was mangled is not
silently filed under the wrong child. Of a child's discovered slice PRs, an OPEN
one always wins the child's PR slot; otherwise the highest `k` wins; the closing PR
never competes for that slot.

**`slices.py` is the authority on slice state.** `python epic/scripts/slices.py
--repo <owner/name> --child <n>` prints `{"comment_id", "slices", "next",
"complete", "total", "merged", "budget"}`. Exit **0** = that payload; exit **1** =
`{"ledger": "missing"}`, so the caller synthesizes one per Migration below; exit
**2** = `{"ledger": "unparseable"}` or a `gh` failure, so the caller PARKS. Adding
`--budget-base <ref>` — plus `--max-non-test-lines`, `--test-glob` and
`--exclude-glob` from the repo's `pr_budget` — fills the `budget` key.

**Fail-closed (HARD).** An unparseable ledger NEVER reads as complete. It parks
with a diagnostic naming the child, the same way an EMPTY children fetch is treated
as a recovery failure rather than as success: closing a child whose slices 3
through 5 were never written is unrecoverable. A MISSING ledger is a different
thing from an unparseable one — see Migration.

**Verify after every edit (HARD).** Every ledger edit described in this document —
the initial post, the caller's `[>]` mark, the MERGED rewrite at merge-phase step
7a, a budget-breach split, an amendment — is a free-hand comment edit, not a CLI
write mode, so the edit itself is exactly what can produce the unparseable ledger
the rule above fails closed on. After ANY ledger edit, re-run `python
epic/scripts/slices.py --repo <owner/name> --child <n>`; exit **2** means the edit
produced an unparseable ledger — revert it and redo it, never leave it posted.

### Migration — children that predate the ledger

A child already mid-drive when slices shipped has no ledger, and a missing ledger
must not deadlock before the resume that synthesizes it. Three rules close it:

- A **missing** ledger falls back to the existing Status-changed-age clock, NOT the
  ledger-mutation clock the abandoned-child heuristic otherwise uses.
- A ledger-less child at Status = In Progress with a confirmed-idle worktree is a
  **resume candidate**, exactly as the stateless-recovery rule in `run` already
  describes; the resume SYNTHESIZES the ledger as its first act.
- Merge-phase step 4 treats a no-ledger child as a **final slice** — the existing
  close / Status = Done / sweep path.

Synthesis rule: if the child's pin already carries a `## PR slices` section, rebuild
the ledger from THAT section — posted with the resumed slice's row already `[>]`,
never all-`[ ]`, for the same reason the ledger above is born with slice 1 marked:
an all-`[ ]` ledger reads idle the instant it posts, and `schedule.py` stops
consulting Status once a ledger exists, so the resuming drive that already owns
this child would see it re-enter the very next wave. Otherwise synthesize a
one-slice ledger — `[>] 1.` naming the existing branch, and its PR if one is open.
That child then continues exactly as before. A ledger that EXISTS but does not
parse is never synthesized over: it parks.

## Epic-completion lifecycle (all modes)

The epic issue has its OWN item on the configured project board (the `project` resolved via the D4 order `epic-config.project` → `planning.project` → STOP) — the driver owns its Status just
like the children's. Every invocation MUST observe it: fetch the epic node's
`projectItems` + Status alongside the sub-issues (the discovery query in the reference
includes it); epic not on the configured project → `addProjectV2ItemById` (idempotent) before any
Status write. Definitions used by every rule below: a child is **parked-open** when its
issue is OPEN with Project Status = Parked; the epic is **complete** when EVERY
sub-issue's `state == CLOSED` (iterate `subIssues.nodes[].state` — do NOT use
`subIssuesSummary.completed`, which can undercount closed-as-not-planned children).

1. **Drift self-heal**: epic issue CLOSED **and** complete, but its Project Status ≠
   Done → set it to Done immediately — in every mode EXCEPT plain `status` without
   `--sweep`, which only REPORTS the drift (read-only contract). Per the lifecycle
   table, `status --sweep` repairs the epic's own item ONLY in this CLOSED+complete
   drift case; an OPEN epic's own Status is driver-owned and NOT a sweep target.
   Epic CLOSED while any
   child is still OPEN → anomaly (likely human-closed early): REPORT it, never stamp
   Done, never auto-reopen.
2. **Completion**: in `next` / `<child#>` / `run`, when the epic is observed complete (typically because the
   last child's merge + sweep closed it, and no child is parked-open), finish the epic: close the
   epic issue IF still open
   (`gh issue close <epic#> --repo <repo> --comment "All children closed — epic complete."`)
   and set the epic's own Project Status = **Done**. `status --sweep` may repair the
   epic item's Status but NEVER closes the epic issue — closing is a drive-mode action.

## Mode: `status`

Report only — no driving, and **read-only by default** (mutates NOTHING unless
`--sweep` is passed):

1. Fetch epic + sub-issues (+ `blockedBy`, `projectItems`) per the reference. Build
   the child→PR map per the PR-mapping rule, per child repo — including each
   child's discovered slice PRs, which is what `python epic/scripts/status.py
   --epic <n> --repo <owner/name> --worktree-prefix <worktree_prefix>` needs the
   prefix for. `--worktree-prefix` is REQUIRED; one value per invocation, and it is
   a Layer-1 `epic-config` key, so it is identical for every child of the epic
   regardless of which repo that child lives in.
2. `git worktree list` in each involved checkout — list `${worktree_prefix}-*`.
3. Print per child: state (todo / in-progress / PR-open / **merged** /
   closed-unmerged / parked), Project Status (flag drift between reality and the
   Project field — REPORT the drift, reality wins; only repair the field under
   `--sweep`), blockers and whether each is satisfied; then WIP count vs cap, and the
   **next-eligible child** (lowest sub-issue position whose blockers are all satisfied,
   skipping parked; a child between slices sorts AHEAD of untouched Todo children). Also report the EPIC's own Project Status: epic CLOSED+complete with Status ≠ Done (drift; sweep-fixable), epic OPEN but complete (finish via a drive mode), and epic CLOSED with open children (anomaly; report only — never sweep-fixable).
   Per child, also print `slices: <merged>/<total>` from `status.py`'s per-child
   `slices` (a child with no ledger prints `—`), plus everything in its top-level
   `slice_drift`: `unparseable-ledger` (fail-closed — never read as complete),
   `done-with-incomplete-ledger` (a child closed or at Status Done with slices
   outstanding — the unrecoverable case the fail-closed rule exists to prevent), and
   `title-ledger-mismatch` (an open slice PR whose `[k/N]` title prefix disagrees
   with the ledger).
4. **Reconcile + sweep** — gated behind `--sweep` (HARD: nothing here runs without it):
   fix stale Project Status values (children AND the epic's own item — an epic that is CLOSED and complete gets Status=Done; `--sweep` never closes the epic issue); remove a worktree ONLY if a PR whose
   `closingIssuesReferences` includes that child is MERGED (then prune + delete the
   local branch). A child whose ledger is INCOMPLETE is never a sweep target — its
   worktree carries the remaining slices; report the drift instead. Without
   `--sweep`, do NONE of this — instead list exactly what
   `--sweep` WOULD remove/fix (drifted fields, mergeable-worktree removals). Then STOP.

## Mode: `next` or `<child#>`

### 1. Select & guard

- `next`: highest-priority eligible child = first by sub-issue order (respect
  `reprioritizeSubIssue` ordering; Project Priority field P0>P1>P2 breaks ties) with
  all blockers satisfied, not parked, not closed, and IDLE on its ledger — no open
  slice PR (the same two-signal discovery, so a child mid-slice is never selected)
  and, when it has a ledger, its next non-merged row is `[ ]`. A child between
  slices sorts AHEAD of untouched Todo children. `<child#>`: verify the
  same eligibility; if blocked, name the blocker(s) and STOP.
- Run `python epic/scripts/slices.py --repo <owner/name> --child <n>` on the
  selected child BEFORE touching anything: exit 2 parks (interactive: STOP) with the
  fail-closed diagnostic; exit 1 means no ledger yet, handled by the once-per-child
  setup or by the Migration synthesis rule; exit 0 names the slice `k` about to be
  driven and the total `N`.
- Run ALL worktree HARD checks in the child's repo checkout, passing `--slice <k>`
  for that slice.
- **Recovery is ledger-driven.** A slice PR closed UNMERGED by a human (issue still
  open) with its worktree/branch still present, and a drive that crashed before
  opening a PR at all, are BOTH resumed rather than re-driven from scratch — the
  recovery table below decides where, from the ledger plus the discovered slice-PR
  state, never from the closing-refs map alone. `preflight.py` reports
  `worktree-exists` whenever a worktree
  for this child is already present — that is correct and HARD when a SECOND drive
  is about to start on a child ALREADY being driven THIS invocation/wave (the
  genuine double-drive case: two concurrent drivers — dispatched as parallel
  subagents if your harness supports them, otherwise two overlapping inline
  invocations — on the same worktree/branch corrupt each other's work, so that STOP
  must stay), and it is relaxed ONLY by the narrow slice-reuse carve-out in the
  worktree section. But a worktree left over from a crashed or killed drive step is
  not that case — nothing is currently touching it. Distinguish the two by whether
  this selection is what is CURRENTLY starting the child: if this invocation is the
  one about to drive it (a human explicitly naming it via `<child#>`, or `run`'s own
  per-wave decision to resume it — see the `run` mode's stateless-recovery note
  below for how such a child is re-surfaced), reuse the existing worktree and resume
  at the step the recovery table names instead of hard-STOPping. If instead another
  drive for this exact child is concurrently active in this same session, the HARD
  STOP applies unchanged. Never guess — when it is genuinely unclear whether another
  agent is mid-drive, `run` parks with a diagnostic naming the ambiguity;
  interactive modes STOP and ask.
- **Done → In Progress | Parked (reverse)**: a child re-opened after Status=Done (or
  whose merged PR was reverted) is re-eligible; on selection reset its Project Status off
  Done (→ In Progress, or Parked if it then parks).
- Announce the chosen child + one-line reason. Set Project Status = **In Progress**,
  and write the `[>]` mark on slice `k`'s ledger row now, per the caller-sets-the-
  mark rule — before the drive step, not inside it. A child with no ledger YET has
  no row to mark; Status carries liveness until setup posts the ledger born marked.

### Recovery — the ledger decides where to resume

The interrupted-drive, closed-unmerged and stateless-recovery paths all route
through the ledger plus slice-PR discovery. For the child's next non-merged row
`k`:

| Ledger state | Slice PR state | Resume at |
|---|---|---|
| `next_slice(k)` | slice-`k` PR **MERGED** | drive-loop step 7 — record it, advance |
| `next_slice(k)` | slice-`k` PR OPEN | prose-gate resolution / merge for slice `k` |
| `next_slice(k)` | closed unmerged, branch survives | reuse the surviving slice branch; do NOT cut fresh |
| `next_slice(k)` | closed unmerged, branch gone | re-cut slice `k` fresh from `origin/main` |
| `next_slice(k)` | **no** slice-`k` PR in ANY state | drive-loop step 1 (cut-if-absent, else check out), then step 2 |
| complete | — | close-out path (`run`: step-1 recovery; interactive: execute it on selection) |
| missing | — | synthesize per Migration |
| unparseable | — | park (fail-closed) |

**The table is evaluated EVERY cycle, for every incomplete-ledger child** — `run`'s
step-1 recovery does this; it is not a crash-only path. Because slot-holding is now
derived from ledger rows rather than from PR state, a `[>]` row that PR reality
contradicts would otherwise hold a `max_parallel` slot forever: a human closing a
slice PR unmerged leaves `[>] k … OPEN` standing, the watch's `pr-closed` event only
stops watching, and the abandoned-child heuristic never matches (it keys on Status
In Progress with no PR; this child is In Review with a dead PR). So a `[>]` row
contradicted by discovered PR state is acted on THAT SAME CYCLE — MERGED goes to
drive-loop step 7, closed-unmerged goes to the reuse/re-cut rows above under the
existing ambiguity rule — never left waiting on a clock.

**The MERGED row is routine, not exotic.** The merge phase arms `gh pr merge <pr>
--auto`, so a slice merges asynchronously — while the session is dead, or simply
between two wakes — leaving the ledger reading `[>] k … OPEN` while the slice is
already on `origin/main`. Reading that as "no PR" would re-implement a slice that
already landed. Hence "no PR" means *no discovered slice-`k` PR in ANY state*, and
MERGED gets its own row.

The no-PR row resumes at drive-loop **step 1**, not step 2, because the slice
branch may or may not have been cut yet: a crash between drive-loop 7a and 7b
leaves the ledger advanced with no branch for `k+1`, and resuming at step 2 would
TDD on top of the merged slice-`k` branch.

### 2. Drive — once-per-child setup, then one PR slice at a time

Apply the child repo's `toolchain.prefix` to every build/test command. STOP if a
required prefix resolves empty (e.g. a repo whose toolchain needs an env prefix but the
config leaves it blank).

**Once per child** — skipped on a resume where they already exist:

1. **Worktree** per HARD constraints, created on slice 1's branch.
2. **Context**: `gh issue view` the child; read `spec` + `runbook` from the
   `docs_repo` checkout. Do NOT skim sibling children.
3. **Pin (adversarial, iterative)**: dispatch a read-only adversarial
   reviewer subagent if your harness supports subagents (otherwise perform the
   review yourself inline, as a separate sequential pass) to attack the child's
   spec/runbook slice against current reality — verify every load-bearing claim
   against the relevant sources (other repos' code for API contracts, `origin/main`
   for drift since the docs merged; never curl — use the sandbox runner or `gh`).

   Every load-bearing claim in the pin MUST carry a provenance tag:
   `- verified: <path>@<ref>#<symbol> — <claim>` or `- assumption: <claim>`.
   Run `python epic/scripts/verify_pin.py --pin <file>` to classify each one as
   `verified`, `stale`, `unverifiable` or `assumption`. A `stale` claim is a
   defect: amend the plan via the pin (merged docs are never edited) and re-run.
   An `unverifiable` load-bearing claim is never silently built upon —
   interactive: ASK; `run`: record it explicitly as an assumption in the pin
   comment AND the PR body. On a contract/API-defining or P0 child, an
   unverifiable load-bearing claim parks for human input instead.

   The pin carries a MANDATORY `## PR slices` section: an ordered list of named
   slices, each with a one-line scope and its acceptance criteria. It is attacked
   by the same reviewer rounds and scored by the same `converge.py` verdicts as the
   rest of the pin, and two findings are BLOCKING — a slice that is not
   independently mergeable, and two slices that are the same change. Cut at the
   first applicable seam, in this order: **mechanism before behaviour** (land the
   plumbing, data or instrumentation in a PR that changes nothing observable, then
   land the small PR that switches behaviour onto it — the risky diff ends up
   tiny); **per layer** (schema, then repository, then service, then route); **per
   call site**; **per independent bug**; **pure-helper extraction separate from its
   use**. Docs and config changes are separated from code changes. "These belong
   together" is a blocking finding unless the pin states in ONE sentence why no
   seam exists. `N == 1` is legal and is never by itself a planning defect.

   Reviewers return findings as JSON: `[{"file", "anchor", "category", "claim",
   "blocking"}]`. `blocking: true` means the finding would cause the drive to
   build the wrong thing or fail verification; everything else is a residual,
   recorded in the PR body rather than looped on — `converge.py` computes every
   verdict solely from findings flagged `blocking: true`, so label consistently
   (this definition governs the per-slice pre-PR reviews at drive-loop step 4
   too). Feed consecutive rounds to
   `python epic/scripts/converge.py`, which returns `converged`, `progress` or
   `no_progress`. On `converged`, stop. On `progress`, run another round. On
   `no_progress`, do NOT stop yet — run one more round to confirm: a single
   `no_progress` is not a stall, only two consecutive ones are. There is NO
   round budget. Two consecutive `no_progress` verdicts are a STALL — see the
   convergence contract below. Post the final pin — verified claims, every
   amendment, every assumption, AND any residual findings — as a child-issue
   comment before any code.
4. **Ledger**: post the `## PR slices` list as the ledger comment — a SECOND,
   separate child-issue comment in the delimited format above. It is **born with
   slice 1 marked `[>]`** and every later row `[ ]`, never all-`[ ]`: `[>]` means
   "a drive owns this slice right now", and at the moment setup posts the ledger
   one does. An all-`[ ]` ledger would be idle-by-definition from the instant it
   appears — and eligibility stops consulting Status the moment a ledger exists —
   so the child would be waved a second time in the gap before drive-loop step 2
   marks it. This happens once, before any code, and is the child's slice state
   from then on.

**Then, per slice `k`, until `slices.py` reports `complete`:**

1. **Cut slice `k`'s branch.** `git fetch origin`, then cut
   `${worktree_prefix}-<n>-s<k>-<slug>` from freshly-fetched `origin/main` and check
   it out **in the child's EXISTING worktree** — cut-if-absent, else just check out.
   No ledger mark here.
2. **Implement.** First VERIFY the `[>]` mark on slice `k`'s row and set it only if
   absent (the caller normally set it already; this covers an interactive resume).
   Then the implementer subagent if your harness supports subagents — otherwise
   implement inline yourself, sequentially: TDD per runbook to THIS SLICE's
   acceptance criteria — failing tests first, implement, full suite green (toolchain
   commands from epic.yaml), commit. It is handed the budget up front and instructed
   to STOP and report rather than exceed it.
3. **Budget check** — at first green, BEFORE the adversarial reviews, so a diff
   about to be split never burns two review rounds. Run `python
   epic/scripts/slices.py --repo <owner/name> --child <n> --budget-base origin/main`
   **from INSIDE the child's worktree, with slice `k`'s branch checked out** —
   HARD. `HEAD` is the right-hand side of the budget diff and `slices.py` diffs
   whatever directory invoked it, so run from the plain repo checkout it compares
   `origin/main` against a `HEAD` that IS roughly `origin/main`, reports a
   near-empty diff, and passes the budget silently — the backstop never fires and
   nothing errors to tell you. Pass `config.py`'s resolved `pr_budget` values as
   `--max-non-test-lines` / `--test-glob` /
   `--exclude-glob`; that block is always fully populated (epic-config override
   over repo `epic.yaml` over built-in defaults, merged per key), and where a value
   fell through to a default, NAME the fallback in the report. The metric is changed lines in non-test,
   non-generated files — test volume is reported but never gated, since gating it
   would penalize the TDD this driver mandates. `budget.over_budget` true → the
   budget-breach procedure below, bounded by `RESLICE_ATTEMPTS` (1). A SECOND breach
   on the same slice means the SEAM is wrong rather than the size: interactive ASKs
   the operator, `run` parks.
4. **`pre-review` gates, then the pre-PR adversarial reviews** — unchanged, now
   scoped to the SLICE diff. Run each `custom_gates` entry whose hook is
   `pre-review` and whose `required_when` matches this child; failure → interactive:
   STOP and hand off; `run`: park. Then run two read-only reviews framed as
   devil's-advocate critiques — as parallel subagents if supported, otherwise
   performed inline, sequentially (the reviews still happen, in-session) — a
   spec-compliance reviewer (does the diff FULLY satisfy this slice's acceptance
   criteria and the child's spec/runbook, no gaps?) and a quality reviewer (logic
   bugs, security, missing tests, repo-convention violations). Both return the
   structured-finding JSON above.
   Implementer fixes; re-run BOTH reviewers on the amended diff, feeding each round
   to `converge.py`. Stop on `converged`; on `progress`, run another round; on
   `no_progress`, run one more round to confirm — a single `no_progress` is not
   a stall, only two consecutive ones are (same rule as the pin at setup step 3).
   Residual (non-blocking) nits are recorded in the PR body, not loop fuel. There
   is NO round budget. When work is delegated, trust-but-verify every
   subagent summary. The
   local CodeRabbit CLI pass is RETIRED here. The post-PR **Claude Review action** is a
   config-conditional gate: it applies only when `claude-review` is listed in the
   repo's `merge.required_checks` (then it fires automatically on PR open, drive-loop
   step 5, and
   is resolved in the merge phase, step 1, as just another required check); when that
   check is absent, no Claude Review gate runs — skip it cleanly and note the skip, the
   same shape as the Copilot N/A path. CodeRabbit's bot review and Copilot are likewise
   gated in the merge phase, not run locally pre-PR.
5. **PR**: rebase on `origin/main`; `gh pr create` → base `main`, title prefixed
   `[k/N]`, body `Part of #<n>` for a NON-FINAL slice or `Closes #<n>` for the FINAL
   one (same-repo — children's PRs always close issues in their own repo), a link to
   the ledger comment, the already-merged slices, summary, and a test
   plan including every `pr-test-plan` gate's record. Comment the PR URL on the
   child, and record the PR number in slice `k`'s ledger row
   (`[>] k. … — #<pr> OPEN`). When `claude-review` is listed in the repo's `merge.required_checks`, opening
   the PR automatically triggers the **Claude Review action**
   (`.github/workflows/claude-review.yml` — the `claude-review` required check): it
   reviews the head, posts inline comments, and submits a formal APPROVE /
   REQUEST_CHANGES review, resolved in the merge phase, step 1, as just another
   required check. When `claude-review` is not a required check, no such gate
   runs — skip it cleanly and note the skip. When
   `copilot_review` is enabled, request a Copilot review via the
   `requested_reviewers` call in the reference's "Review threads + Copilot review"
   section; a 422 means Copilot review is not available on this repo → treat Copilot
   as **N/A** (do not gate on it) and note that. Record whether the request succeeded —
   a successful request means Copilot's eventual review is one of the facets
   `pr_watch.py`'s fingerprint watches for once the merge phase arms a tick on it
   (§3 "Ask GitHub what is unmet", the `check-pending:<name>` bullet); nothing here
   waits on it directly. Set Project Status = **In Review**.
6. **Merge phase** for slice `k`'s PR, through the same width-1 FIFO merge queue,
   with the step-4 amendment below.
7. **On MERGED, in THIS order:**
   a. rewrite slice `k`'s ledger row to `[x] k. … — #<pr> MERGED`, then verify per
      "Verify after every edit" above;
   b. if slices remain, cut and check out slice `k+1`'s branch from freshly fetched
      `origin/main` **in the SAME worktree** — still `[ ]` in the ledger, because the
      mark belongs to whoever starts the next drive;
   c. only THEN delete slice `k`'s branch — git refuses to delete a branch that is
      checked out in a worktree, so (b) must precede (c) — and delete
      `refs/epic/<n>/scratch-s<k>` if a budget breach created it;
   d. set Project Status back to **In Progress**;
   e. hand off — and the handoff DIFFERS BY MODE; see "Who owns which step" below.

   The ledger rewrite is (a), FIRST, deliberately: a crash anywhere after it leaves
   a recoverable state, because the merge is already recorded.

### Who owns which step (HARD)

The per-slice loop is NOT one actor looping. Merging is the one serialized step and
everything upstream of it runs across the wave concurrently; a drive subagent never
rebases for merge, never arms `--auto` and never merges — if your harness supports
subagents that actor is the per-child subagent, otherwise it is the single
in-session driver executing the same sequence inline. A literal "loop back to step
2" would put slice `k+1`'s WHOLE implementation — implementer, budget check, review
rounds, PR-open — inside the width-1 merge-queue executor. That is the
serialization architecture inverted.

**In `run`:** the drive owns drive-loop steps 1–5 and RETURNS; the run loop owns
steps 6–7 — if your harness supports subagents that split falls between the drive
subagent and the run loop, otherwise it falls between the inline drive step and the
run loop that called it. At 7e the merge-phase executor RETURNS. The child's next
row is now `[ ]`, so it re-enters the wave on the next cycle and a FRESH drive picks
it up at step 1. Merge-queue marshalling never implements anything.

**In interactive `next` / `<child#>`:** after 7d, **STOP** and report `slice k/N`
plus the ledger. Steps 7b and 7c still run, so the branch teardown is legal and the
worktree is left on slice `k+1`'s branch, ready for the next invocation. Do NOT
loop back to step 1 — driving a whole multi-PR child to completion is `run`'s job.

Only when the ledger is COMPLETE does the child issue close (the final slice's
`Closes #<n>` does it), Project Status become **Done**, and the worktree get swept.

### Budget breach

The slice branch already holds red-green commits for scope that is about to be
deferred. That work is PRESERVED, not discarded:

1. Park the oversized diff at `refs/epic/<n>/scratch-s<k>`
   (`git update-ref refs/epic/<n>/scratch-s<k> HEAD`).
2. Hard-reset the slice branch to `origin/main`.
3. Split the in-flight slice in the ledger: slice `k` keeps the in-scope part, its
   remainder is inserted as a NEW slice `k+1`, later slices renumber. Inserting
   AFTER the in-flight row is what keeps the well-formedness invariant intact. Post
   the amendment comment naming what moved and why, then verify per "Verify after
   every edit" above.
4. Re-drive slice `k` from drive-loop step 2, handing the implementer the scratch
   ref to cherry-pick the in-scope part from.

The scratch ref is deleted when slice `k` merges (drive-loop step 7c).

**No force-push is ever implied.** The budget check fires at drive-loop step 3
(first green); the first push happens at drive-loop step 5 (`gh pr create`). Nothing
pushes before PR creation, and the budget is never re-checked after the PR opens —
so the hard reset only ever rewrites UNPUSHED local history, and the scratch ref is
local.

### Convergence contract (replaces every review round budget)

A STALL is two consecutive `no_progress` verdicts from `converge.py`. A stall is
treated as a PIN FAULT until proven otherwise:

1. Re-run `verify_pin.py` over the pin; surface every `stale` claim.
2. Re-run the pin's adversarial reviewer (setup step 3) against the PLAN, not
   the diff, supplying the stalled findings as evidence.
3. Pin amends → post the amendment as a child comment, reset the convergence
   history, restart the loop. Bounded by `REPIN_ATTEMPTS` (1) **per slice** — a
   second re-pin ON THE SAME SLICE means the problem is not the pin. Per slice, not
   per child: otherwise a five-slice child gets ONE re-pin across all five review
   loops and a stall in slice 4 goes straight to terminal park. Pin does NOT amend (no `stale` claim, no
   plan defect found) → the pin is not the fault; skip straight to item 4.
4. Terminal handling — reached when the pin does not amend, or when a stall
   recurs after a re-pin → interactive: ASK the operator with the surviving
   findings and the suspect claims (via `AskUserQuestion` if your harness
   supports structured questions; otherwise as numbered plain-text questions,
   waiting for the reply); `run`: park.

The convergence history is reset **per slice** — a slice's review loop never
inherits the previous slice's verdicts.

The only hard ceiling is a resource: `CHILD_DRIVE_CEILING_S` (7200) **per slice**,
from THAT slice's drive start to THAT slice's merge-queue entry — not per child, or
a five-slice child would be capped at the budget of one.
CI/CodeRabbit/Copilot waits carry no deadline of
their own — `pr_watch.py` ticks indefinitely and a long silence is reported,
never parked. Time spent waiting at the head of the merge queue is NOT charged
to the child.

### 3. Merge phase (default) — or stop

**If `--stop-at-pr`:** report (child, **`slice k/N`** and the ledger state — every
row with its mark and PR — worktree, branch, PR URL, gates, reviews —
including a **Claude review status** field = one of "pending" / "approved (green)"
/ "changes requested (red)" / "N/A (not required)" (the Claude Review gate applies
only when `claude-review` is listed in the repo's `merge.required_checks`; when
absent, skip it and note the skip. This mirrors the Copilot "N/A (not enabled)"
state), CodeRabbit status, and a **Copilot status** field = one of "not requested"
/ "requested, pending" / "clean" / "N/A (not enabled)") and STOP. Worktree stays
intact. Status stays In Review. No `--auto` was armed (it is armed only in the
merge phase), so nothing to disarm.

**Otherwise drive to merge, through the queue.** A child enters the merge phase
only at the head of the FIFO merge queue (`schedule.py`), and only one PR is ever
in the merge phase — width-1 is what lets each PR rebase exactly once, onto the
`main` its predecessor just produced.

1. **Ask GitHub what is unmet** — `python epic/scripts/mergeability.py --repo
   <owner/name> --pr <n>` returns the COMPLETE requirement set from the live
   ruleset plus current PR state. This is the authority; the repo's `epic.yaml`
   `merge` block is a declaration of intent that the script cross-checks and
   reports drift against. Resolve by code (where a bullet below says "park", that
   means: `run` follows the circuit-breakers below; interactive modes STOP and
   hand off with the same diagnostic):
   - `behind-base` → update the branch onto freshly fetched `origin/main`.
   - `conflict` → rebase and resolve. Budget `CONFLICT_ATTEMPTS` **per slice PR**
     (its natural scope — never read it as per-child), which also
     bounds RECURRING `behind-base`: exceeding it means the base is moving faster
     than a CI cycle completes → park with exactly that diagnosis.
   - `check-failing:<name>` → diagnose from the run, dispatch the implementer if
     your harness supports subagents (otherwise make the fix inline), push.
   - `check-pending:<name>` → arm the watch and YIELD, never sleep and never
     block. Arm it — the first tick of a watch, and again right after a
     push — with `python epic/scripts/pr_watch.py --repo <owner/name> --pr <n>
     --reset-backoff`; every tick after that passes NO flag (or
     `--resume-backoff`, which asserts the same default). Re-passing
     `--reset-backoff` on every tick pins the watch at the floor and defeats
     the backoff — literally worse than the fixed staircase this replaced,
     since it polls every 15s forever instead of widening toward 900s. It
     returns immediately with one of: `{"event":"activity",...}` (exit 0 —
     re-run `mergeability.py` and act), `{"event":"waiting","next_tick_in_s":N}`
     (exit 1 — schedule the next tick at N seconds, clamped to your
     scheduler's range), `{"event":"pr-closed",...}` (exit 0 — stop watching),
     or `{"event":"error",...}` (exit 2 — sustained `gh` outage, diagnose).
     There is no key to select and no deadline to set: the watch reports ANY
     PR activity and `mergeability.py` stays the sole authority on what is
     actionable.
   - `check-missing:<name>` → a required check never started; diagnose why
     (workflow trigger misconfigured? branch protection stale?) rather than
     waiting forever — if it still hasn't started, park with a diagnostic naming
     the missing check.
   - `thread-unresolved:<id>` → drive to a terminal state: addressed (fix, push,
     then CALL `resolveReviewThread` — changing the code is not resolving the
     thread), rebutted (reply with rationale, then resolve — disagreeing with a
     reviewer is allowed, ignoring one is not), or outdated (`isOutdated` because
     the code moved; resolve with a reply naming the change).
   - `changes-requested` → address via implementer, push; each push dismisses
     stale approvals, so always wait for review of the LATEST head.
   - `approval-missing` → the driver must NEVER approve its own PR. Park
     waiting-on-human with the PR intact and unarmed; this park kind is reported
     distinctly and never counts toward the systemic-cause signature threshold.
   - `blocked-unexplained:<state>` → the module's fail-closed backstop: a
     blocking `mergeStateStatus` (`BLOCKED`, `UNKNOWN`, or any value added later)
     that checks, threads, and review decision could not explain. Treat it as a
     genuine blocker, never as noise — GitHub is refusing the merge for a reason
     the driver could not derive. Some states (notably `UNKNOWN`) are transient
     while GitHub computes mergeability, so treat this the same as
     `check-pending:<name>` above: arm the watch and YIELD, never sleep and
     never block — the very next tick, whether it reports `activity` or
     `waiting`, re-enters this requirement-resolution step and re-runs
     `mergeability.py` fresh regardless. If the same `blocked-unexplained:<state>`
     still comes back on that re-check: disarm `--auto` if it was armed, then
     park with the raw `mergeStateStatus` value named in the diagnostic —
     interactive STOPs and hands off with the same diagnostic — since that string
     is what a human needs to diagnose it.
   - `draft` → mark ready.
   - every `custom_gate` whose hook gates merge.

   A **re-armed review**: if the head-of-queue rebase resolved conflicts, the diff
   is no longer the one the pre-PR reviewers approved — re-run the pre-PR review
   loop on the rebased head before arming. A clean fast-forward does not re-arm it.

2. **Arm `gh pr merge <pr> --auto --<merge.method>`** — only once
   `mergeability.py` returns an EMPTY requirement set and the rebased head's
   checks are green. Arming earlier risks merging the instant CI goes green with
   a finding still open.

3. **HARD exit condition**: the merge phase does not exit successfully until
   `mergeability.py` returns empty (equivalently `mergeStateStatus == CLEAN`) or
   the PR is MERGED. There is no partial satisfaction — every requirement the
   repo imposes must be resolved.

4. On MERGED (verify `state == MERGED`), branch on whether this was the FINAL
   slice — `slices.py` decides, and a child with NO ledger counts as a final slice
   per Migration:
   - **Non-final slice MERGED** → drive-loop step 7 above: rewrite the row, cut
     slice `k+1` in the same worktree, delete slice `k`'s branch, Status back to
     **In Progress**, then hand off per the mode split. NEVER close the child and
     NEVER sweep the worktree — applied to a non-final slice, the close/Done/sweep
     path force-closes a child with slices outstanding, precisely the unrecoverable
     outcome the fail-closed rule exists to prevent.
   - **Final slice MERGED** (the ledger is now complete, or the child has no
     ledger) → the existing path, unchanged: confirm the child issue auto-closed
     (close it if not), Status = **Done**, sweep the worktree (remove + prune +
     delete branch). If this was the LAST child (epic now complete: every
     sub-issue `state == CLOSED`, none parked-open), apply the epic-completion
     rule: close the epic issue if still open and set the epic's own Project
     Status = **Done**.

5. Report — including `slice k/N` and the ledger state; interactive modes then
   STOP (they drive ONE SLICE only, per the mode split above).

**HARD: before any STOP or park, if `--auto` was armed, run
`gh pr merge <pr> --disable-auto` and note the disarm in the report** — never
leave a STOPPED PR armed to auto-merge unresolved findings.

## Mode: `run` (autonomous — epic to completion)

An orchestrator loop. Each cycle:

1. Recover ALL state from `gh` — stateless recovery is unchanged and HARD. Apply
   the recovery table to EVERY incomplete-ledger child this cycle, not only after a
   crash, and run the close-out path for every child whose ledger is complete. This
   recovery also runs `python epic/scripts/status.py --epic <n> --repo <owner/name>
   --worktree-prefix <worktree_prefix>`:
   its `complete`/`drift`/`slice_drift` are cross-checked against this cycle's own
   findings, its per-child `slices` gives `k/N` for the report, and
   its `watches[]` (`child`, `pr`, `quiet_s`, `last_activity`) is the silence report
   for step 6's reschedule and the final report — `status.py` is read-only and never
   overrides `schedule.py`'s own authoritative wave/queue computation in step 2.
   `--worktree-prefix` is REQUIRED (slice-PR discovery needs it) and takes ONE value
   per invocation: it is a Layer-1 `epic-config` key, identical for every child of
   the epic no matter which repo that child lives in, and cross-repo epics stay safe
   because discovery is already scoped per child repo.
2. `python epic/scripts/schedule.py --epic <n> --repo <owner/name> --max-parallel
   <epic-config.max_parallel> --worktree-prefix <worktree_prefix>` → the runnable
   wave, the FIFO merge queue, any
   halt reason, and `ledger_errors` (`--repo` names the epic's own home repo, already resolved in step 1
   — never inferred from cwd, since the epic may be homed in a separate planning
   repo from the checkout you are standing in; `--worktree-prefix` is REQUIRED, same
   one-value-per-invocation rule as `status.py` above). ALWAYS pass `--max-parallel` from
   the resolved config — `schedule.py` defaults to 3 when the flag is omitted, so
   a configured `max_parallel` of, say, 5 is silently ignored unless this flag
   carries it through; `schedule.py`'s `runnable()` is the ONLY place the global
   cap is enforced (see "Concurrency is capped twice" below). Eligibility now reads
   off the ledger: a child with NO ledger keeps today's rule (no PR, Status not In
   Progress); an INCOMPLETE ledger is eligible exactly when its next non-merged row
   is `[ ]`, and sorts AHEAD of untouched Todo children; a COMPLETE ledger is never
   eligible — it is closing out. A `[>]` row holds a `max_parallel` slot whether it
   carries an open PR or is mid-implementation, which is what keeps the wave and the
   slot-holders disjoint.
   **Then PARK every child named in `ledger_errors`, before doing anything else
   with the wave (HARD).** Each entry is a child whose ledger EXISTS but does not
   parse, or whose ledger fetch failed: comment `FAILED: <the parse diagnostic>` on
   the child with the usual `epic-park:` trailer, set Status = **Parked**, leave
   worktree + PR intact, and do not drive it again this run. `schedule.py` REPORTS
   the corrupt ledger and nothing else consumes that field: a child whose ledger
   does not parse is neither eligible nor slot-holding, so left unparked it does not
   get driven over — it STALLS SILENTLY, sitting outside both the wave and the slot
   accounting with nothing that will ever surface it. Parking is what makes the
   failure visible and gives a human the diagnostic; the fail-closed guarantee has
   to survive the JSON boundary. Siblings continue; a park never stalls the wave.
3. Dispatch one **drive subagent per wave member, in parallel**, if your harness
   supports subagents; otherwise drive the wave sequentially, in-session, in the
   wave order `schedule.py` returned (a child without a PR yet isn't in the merge
   queue, so the merge queue can't order this step). `--serial` forces the
   sequential path. **Before each child's drive subagent starts** (or, in the
   serial path, before driving it inline), do BOTH, HARD and in this order: set that
   child's Project Status = **In Progress**, and — when the child already HAS a
   ledger — write the `[>]` mark on the slice
   about to be driven, then verify per "Verify after every edit" above. Neither is
   optional. A child with no ledger yet has no row
   to mark, and needs none: Status alone excludes it until setup posts the ledger
   born marked. `halt_reason()`'s live-work escape keys
   off the Status value; once a ledger exists `schedule.py`'s slot count and its
   own-child exclusion
   key off the `[>]` row instead, because Status oscillates back to In Progress
   between slices and can no longer tell an implementing child from an idle one. Skipping
   either means a just-started, not-yet-PR-opened
   child looks identical to an untouched Todo child on the very next cycle, so it
   gets dispatched a SECOND time — two drive subagents then race on the same
   worktree/branch/PR, and the second one's preflight STOPs on `worktree-exists`.
   The mark is set HERE, by the caller, never inside the drive: setting it inside
   would reopen that window a `git fetch` wide.
4. Tick every live watch — every child at Status = In Review with an open PR that
   has arm-and-yielded (§3 "Ask GitHub what is unmet", the `check-pending:<name>`
   bullet) is a live watch. For each one, run `python epic/scripts/pr_watch.py
   --repo <owner/name> --pr <n>` with NO flag — re-passing `--reset-backoff` on
   every tick pins the watch at its floor and defeats the backoff, exactly the
   mistake that bullet warns against. On `{"event":"activity",...}` (exit 0),
   re-drive that child THIS cycle — via a fresh drive subagent if your harness
   supports them, otherwise by re-entering its drive step inline — so it re-runs
   `mergeability.py` and acts on what moved. On `{"event":"pr-closed",...}`
   (exit 0), stop watching: the PR is no longer OPEN. On `{"event":"waiting",
   "next_tick_in_s":N}` (exit 1), keep `N` for step 6's wake-delay minimum. On
   `{"event":"error",...}` (exit 2), that one watch hit a sustained `gh` outage —
   diagnose it per the error-handling policy without letting it block ticking the
   other live watches.
5. Marshal the merge queue: admit `merge_queue[0]` ONLY, run the merge phase for
   it — its requirement-resolution step (§3 "Ask GitHub what is unmet") re-derives
   what's unmet straight from `gh` and `mergeability.py` every time it runs, so a
   child resumed mid-merge on a later wake needs no separate resume path, it just
   re-enters that step where GitHub's live state says it is — then recompute. On a
   NON-FINAL slice merging, run drive-loop step 7 (a through d) and then RETURN: the
   child's next row is `[ ]`, so it re-enters the wave next cycle and a fresh drive
   picks up slice `k+1` at step 1. The merge executor never implements the next
   slice itself.
6. Reschedule. The wake delay is the MINIMUM `next_tick_in_s` across the ticks
   step 4 just collected, clamped to your scheduler's range (`ScheduleWakeup`
   has a 60s floor, so early ticks clamp up; an in-session loop honours them
   as-is). One scheduler for the whole epic, never one per child. No eligible unparked child left and the
   epic complete (every sub-issue `state == CLOSED`, none parked-open, and the
   sub-issue list is non-empty — an EMPTY children fetch is NEVER completion; treat
   it as a recovery failure and STOP to diagnose, since `epic_complete([])` is
   vacuously true and closing a live epic on a bad fetch is unrecoverable) → apply
   the epic-completion rule, final report, TERMINATE.

**Merging is the one serialized step.** Everything upstream of it — worktree
setup, context, pin, implementation, gates, pre-PR reviews, PR-open, prose-gate
resolution — runs across the whole wave concurrently. Only the merge phase is
width-one: strict up-to-date checks mean two PRs merging at once would invalidate
each other's rebase, so the FIFO merge queue admits `merge_queue[0]` alone,
letting each PR rebase exactly once onto the `main` its predecessor just
produced. Parallelism buys the wave everything before that line.

**A drive subagent owns exactly one SLICE of exactly one child** — dispatched per
wave member if your
harness supports subagents, otherwise executed inline, sequentially, in the wave
order `schedule.py` returned (`--serial` forces this path even when subagents
are available): [setup on the first slice: worktree → context → pin → ledger] →
cut slice `k` → implement → budget check → `pre-review` gates → pre-PR
reviews → PR-open → Status = In Review → prose-gate resolution — drive-loop steps
1 through 5, and no further. A single
invocation of this sequence ends one of two ways: every prose gate goes clean,
or the invocation yields a `waiting` outcome for the run loop to resume on a
later tick (see below) — either way it NEVER rebases for merge, NEVER arms
`--auto`, NEVER merges, never advances the ledger past its own slice, and never
touches another child's worktree or branch. `--serial` is unaffected by slices: it
already drives wave members sequentially, and a child's slices were always
sequential.

**Prose-gate resolution yields rather than waits.** Bot-review latency (CI,
CodeRabbit, Copilot, Claude Review) is the largest single cost in a child's
lifecycle, but a drive subagent cannot survive a scheduled wake if your
harness supports subagents — so a subagent that has nothing left to do but
wait arms the watch and RETURNS with a `waiting` outcome naming the PR and its
`next_tick_in_s`; otherwise the same step, run inline, arms the watch and
returns control to the run loop the same way. The run loop owns every tick and
re-drives the child — via a fresh subagent or by re-entering the inline step —
when activity fires. The child is left at Status = In Review with an open PR,
which is exactly the state the run loop re-derives from `gh` on the next wake.
Nothing sits idle, and a killed session loses at most one cursor.

**Concurrency is capped twice**: globally by `epic-config.max_parallel`
(`MAX_PARALLEL`, default 3) across all involved repos — enforced by
`schedule.py`'s `runnable()` when it computes the wave — and per repo by
that repo's `worktrees.max_concurrent`, enforced by `preflight.py`'s
`check()` via its `concurrency-cap` violation before each child's drive
starts.

**Unattended invariants:** no interactive questions of any kind (on an
architectural fork: pick the
most conservative defensible default — smallest blast radius, reversible, matches
existing repo patterns (e.g. extend an existing module over introducing a new service) —
record decision + rationale in PR body and a child comment; park only if no defensible
default exists. HARD EXCEPTION: for a contract/API-defining child or a P0 child, NEVER
auto-decide an architectural fork — park for human input instead; a wrong default there
is consumed downstream before any human sees it). Stateless — recover ALL
state each wake from `gh` (epic-config, sub-issues, blockedBy, Project fields,
PR map, ledgers, `git worktree list`). On any resume, confirm each in-flight branch is
fast-forwardable with a clean working tree before touching it; on divergence,
rebase/reconcile within `CONFLICT_ATTEMPTS` — NEVER force-overwrite. **A child
whose next non-merged row is `[>]` with no PR, with an existing `git worktree list`
entry for it, is a resume candidate, not a permanent live-work signal** (and so is
a legacy ledger-less child at Status = In Progress with no PR): `schedule.py`
deliberately excludes it from the wave — it is what holds the slot — so
`run` does not re-dispatch it through the normal wave path, but
if its worktree is confirmed idle (no drive step for it is active THIS cycle —
whether that step ran as a subagent, if your harness supports them, or inline;
otherwise the same idleness check applies to the single in-session driver), resume
it directly rather than leaving it to sit forever behind `halt_reason()`'s
live-work escape — and for a ledger-less child that resume SYNTHESIZES the ledger
as its first act, per Migration. Left
unresumed indefinitely, such a child is a silent stall: the
escape correctly keeps the epic from false-halting on it (an incomplete ledger
counts as live work, so the epic never false-halts mid-sequence), but nothing ever
drives it to completion either — treat a child in this state that has
exceeded `CHILD_DRIVE_CEILING_S` **since its LEDGER was last mutated**, with no
active drive, as due for resume on the very next cycle. The clock is re-keyed to
the ledger because Status now oscillates every slice and "since Status last
changed" would reset on every merge; for a child with NO ledger there is nothing
to key on, so that one falls back to the Status-changed-age clock. **Never
STOP or park with `--auto` armed** — run `gh pr merge <pr> --disable-auto`
first and record it.

Tunables (do not exceed): `MAX_PARALLEL=3`, `STALL_ROUNDS=2`, `REPIN_ATTEMPTS=1`,
`RESLICE_ATTEMPTS=1`,
`WATCH_FLOOR_S=15`, `WATCH_MULT=1.8`, `WATCH_CEIL_S=900`,
`CHILD_DRIVE_CEILING_S=7200`, `CONFLICT_ATTEMPTS=2`, `PARK_SIGNATURE_THRESHOLD=3`.
`STALL_ROUNDS` names the convergence contract's two-consecutive-`no_progress`
threshold; `RESLICE_ATTEMPTS` bounds budget-breach splits per slice (a second
breach on the same slice means the seam is wrong, not the size);
`WATCH_FLOOR_S`/`WATCH_MULT`/`WATCH_CEIL_S` are `pr_watch.py`'s own
jittered-exponential-backoff parameters (floor, multiplier, ceiling) for the
delay it requests between ticks; the rest are shared with the per-child
mechanics described above. `REPIN_ATTEMPTS` and `CHILD_DRIVE_CEILING_S` are
counted **per slice**, `CONFLICT_ATTEMPTS` **per slice PR**, and `MAX_PARALLEL`
per child (a child holds ONE slot however many slices it has left).

CI/CodeRabbit/Copilot waits are never bounded by a deadline. A watch ends only
when the PR stops being OPEN, when `pr_watch.py --stop` is run, or when the run
terminates. A long silence is REPORTED by `status.py` (`watches[]`: `child`,
`pr`, `quiet_s`, and `last_activity` — the list of facet names that moved on
the last activity tick) and is never by itself a reason to park.
`status.py` finds cursors via `EPIC_WATCH_DIR` (or the default
`~/.cache/epic/watch`) only — it has no `--state-dir`-equivalent flag, so a
driver that ticks watches with `pr_watch.py --state-dir <custom>` MUST also
export `EPIC_WATCH_DIR=<custom>`, or `watches[]` comes back silently empty.
This does not
weaken `CHILD_DRIVE_CEILING_S` above: that ceiling exists to catch a child that
is genuinely abandoned — a `[>]`-with-no-PR row (or a legacy ledger-less child at
Status = In Progress with no PR) with no active drive, the same state named
above. A child that has yielded to the run
loop is at Status = In Review with an open PR — its `[>]` row names that PR — and
has a live watch, so it is never subject to this ceiling in the first place, and is
never parked on elapsed time alone however long its `quiet_s` grows.

**Circuit breakers:**
- Convergence stall after re-pin / gate unfixable / a resource ceiling exceeded /
  a subagent BLOCKED with no defensible path (if your harness runs steps via
  subagents — otherwise an inline step stalled the same way) → **park**: if
  `--auto` is armed, FIRST run `gh pr merge <pr> --disable-auto`; if this child
  has a live watch, run `python epic/scripts/pr_watch.py --repo <owner/name>
  --pr <n> --stop` too — a parked child's cursor otherwise stays live and keeps
  contributing to step 6's wake-delay minimum forever; comment
  `FAILED: <precise reason + evidence URLs>` on the child, with a machine-readable
  trailer `epic-park: {"code":…, "gate":…, "signature":…, "waiting_on_human":…}`;
  set Status = **Parked**; leave worktree + PR intact. **Siblings continue** — a
  park never stalls the wave, and the merge queue keeps draining around it.
- **Armed-but-refusing**: the head-of-queue PR has `--auto` armed and
  `mergeability.py` reports an EMPTY requirement set, yet the PR still has not
  merged within one hour (3600s) measured from the PR's own
  `autoMergeRequest.enabledAt` (as reported by `gh`, not from when this cycle
  happened to notice it) — GitHub is refusing a merge that
  nothing in the visible requirement set explains (an org-level ruleset, a
  GitHub-side merge queue, a required deployment). Disarm
  (`gh pr merge <pr> --disable-auto`), then park with a diagnostic recording
  that GitHub reports nothing outstanding yet refuses to merge, naming the
  current `mergeStateStatus`, with the same `epic-park:` trailer as above;
  interactive modes STOP and hand off with the same diagnostic. This unblocks
  the queue: the next child is admitted to the merge phase on the following
  cycle.
- `approval-missing` parks are `waiting_on_human: true` and are excluded from the
  systemic-cause count: an epic correctly waiting on your approval is working.
- **Global halt** (no reschedule, full report) exactly when `schedule.py` returns
  a halt reason: `systemic:<signature>` (`PARK_SIGNATURE_THRESHOLD` parks sharing
  one signature — assume CI down, `main` broken or a ruleset change, and
  re-verify via `gh api repos/<owner>/<repo>/rules/branches/main`),
  `no-runnable-work`, or `transitive-block`.

## Failure handling

- Blocked child requested explicitly → name the unmet blockers, STOP.
- Subagent BLOCKED/NEEDS_CONTEXT (if your harness runs steps via subagents;
  otherwise treat an inline step's BLOCKED/NEEDS_CONTEXT failure the same way) →
  more context / stronger model / split / escalate; never silently retry.
- Repo-specific caveats (emulator/simulator wedges, screenshot determinism, third-party
  API rate limits, migration safety) → `toolchain.notes` + `gates` in that repo's
  epic.yaml.
- Epic body edits are NEVER needed for ticking — sub-issue closure updates
  `subIssuesSummary` automatically; the Project board is the human-facing view.
- Transient `gh`/GraphQL failures (5xx, timeout, rate limit) → follow the
  `## Error handling` policy in `references/github-graphql.md`: classify transient
  vs permanent, never blind-retry a mutation (re-verify first), sleep-to-reset on
  rate limits, and in `run` mode park the child on exhausted retries rather than
  crashing the loop.
