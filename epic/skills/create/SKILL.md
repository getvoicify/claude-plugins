---
name: create
description: Brainstorm a new epic into existence (spec, runbook, sub-issues, Project)
---

You are running an epic-creation brainstorm. The input is a rough idea (from
the request text after the skill name, or asked for if empty); the product is a fully materialized epic: a
reviewed spec + runbook landed via a docs PR, an epic issue in the planning repo
with a slim `epic-config` block, child issues in their working
repos linked as sub-issues with native blocked-by relations, and every item on
the configured ProjectV2 (`epic-config.project`, else `planning.project`) with Status/Priority set.

Epic home and project come from `planning:` in the cwd repo's `.agents/epic.yaml`
(fallback `.claude/epic.yaml`); when absent, ask the operator.

Read `../epic/references/github-graphql.md` before the materialize
phase — it has every mutation, ID, and gotcha (`blockingIssueId`, not
`blockedByIssueId`).

This is a CONVERSATION with distinct phases. Do not rush to materialize; nothing is
created on GitHub until the operator approves the full breakdown in phase 4.

## Phase 1 — Diverge (understand the problem)

1. Restate the rough idea. Ask the operator (batched via `AskUserQuestion` if your
   harness supports structured questions; otherwise as numbered plain-text
   questions, waiting for the reply) about:
   the user/business problem, success criteria, hard constraints, deadline pressure,
   and which repos are plausibly involved (your working repos — multi-select).
2. Spawn read-only Explore subagents (if supported; otherwise explore each repo
   inline, sequentially) over each implicated repo to map the affected
   surface: existing modules, prior art, related specs under the repo's docs
   dirs (`docs.spec_dir` / `docs.runbook_dir` from its effective epic.yaml config),
   open issues/PRs touching the same area (`gh search`).
3. Surface 2–3 distinct solution approaches with trade-offs. Present them; let the
   operator pick or blend. Challenge scope — actively propose what to CUT.

## Phase 2 — Converge (shape the work)

1. Agree the scope boundary: in / out / later.
2. Break the work into children, each: one repo, one coherent deliverable, TDD-able,
   sized ≤ ~1 day of driving, with at least one plausible slice seam. Children do
   not get smaller under this model — sizing is per child, not per PR; a child now
   yields as many PRs as its slice plan needs. Cross-repo epics are normal —
   contract-first ordering (e.g. API child blocks mobile/web children consuming it).
3. For each child, identify the seam its slice plan would use. Ordered; first
   applicable seam wins: mechanism before behaviour (land inert plumbing, data, or
   instrumentation first, then the small PR that switches behaviour onto it); per
   layer (schema, then repository, then service, then route); per call site; per
   independent bug; pure-helper extraction, separate from its use. Docs/config
   changes are separated from code changes. A one-slice plan (`N == 1`) is legal —
   the child only needs a *plausible* seam, not one it is forced to exercise.
4. Draw the dependency graph (these become native blocked-by relations — keep it a
   DAG, prefer shallow). Assign Priority (P0 = blocks the epic, P1 = core, P2 = nice).
5. For each child, check the target repo's `.agents/epic.yaml` gate catalog (to read
   the config, check `.agents/epic.yaml` first, then `.claude/epic.yaml`): tag the
   `custom_gates` whose `required_when` will match (e.g. migrations →
   `db-migration-safety`; iOS-touching → `ios-simulator-smoke`; UI → `axe-a11y-audit`).
   The repo's `pr_budget`, if set, is the mechanical diff-size backstop behind the
   sizing above — see the `epic-config` schema in Phase 5 for its keys and defaults.

## Phase 3 — Draft (spec + runbook)

1. Pick the `docs_repo` = the working repo where most children land (ask if unclear).
2. Write two files into a branch of the `docs_repo` checkout, following the
   `docs` dirs from its effective epic.yaml config (primary `.agents/epic.yaml`,
   fallback `.claude/epic.yaml`) and existing naming convention
   (`YYYY-MM-DD-<slug>-{design,plan}.md` style — mirror neighbors):
   - **Spec** (`docs.spec_dir`): problem, chosen approach + rejected alternatives,
     architecture/contract decisions, success criteria, out-of-scope list.
   - **Runbook** (`docs.runbook_dir`): per-child recipe — intent, files/modules in
     play, TDD order, verification commands (use the repo's `toolchain`), gate notes.
3. Present both drafts for operator review. Iterate until approved.

## Phase 3b — Adversarial stress-test (iterate to a clean round)

After the operator approves the drafts and BEFORE the phase-4 materialization gate,
stress-test the spec + runbook with read-only adversarial reviewer subagents framed
as devil's-advocate critics. Three lenses each round, dispatched in parallel if
supported, otherwise run sequentially inline:

- **Reality pin**: every load-bearing claim checked against the implicated repos'
  actual code — file paths, module names, API contracts, flag names, toolchain
  commands, "X already does Y" assertions. Cite file:line for each verdict.
- **Decomposition**: children crisply sized (≤ ~1 day, one repo), each cuttable at
  a mechanism/behaviour seam (see Phase 2 step 3's ordered heuristics), DAG sound
  (no hidden cross-child coupling, contract-first ordering holds), nothing missing
  that the spec's success criteria require, gates tagged per each repo's catalog.
- **Executability**: the runbook's per-child recipe is drivable by a session that
  reads ONLY that child + spec + runbook — TDD seams real, verification commands
  runnable, no step that presumes unstated context.

**Blocking** = a defect that would cause a driver session to build the wrong thing
or fail verification, or leave the epic's success criteria unmet (false claim,
unsound DAG, undrivable step, missing child); everything else is a **residual** (nit). Fix blocking findings by editing the drafts, then RE-RUN
all three lenses on the amended drafts. One round is rarely enough — fixes
introduce new defects and unblock deeper reads. Loop until a round returns ZERO
blocking findings (a clean round), budget `SPEC_REVIEW_ROUNDS` (default 3).
Residuals from the clean round go into the docs-PR body note (phase 5); budget
exhausted with blocking findings still open → present them to the operator as
explicit open questions; never silently drop findings of either kind. Material
amendments (scope, contract, child set) → re-present the changed sections to the
operator before phase 4.

## Phase 4 — Review (the gate before anything touches GitHub)

Present the complete materialization plan as one table: child title · repo ·
blockers · Priority · gates, plus the epic title and `worktree_prefix` (kebab-slug,
operator can override). Require explicit approval. Any edit → update and re-present.

## Phase 5 — Materialize (only after approval)

1. **Docs PR**: push the branch, `gh pr create` in `docs_repo` (conventional commit
   subject per that repo's standards); note the phase-3b stress-test outcome (rounds
   run, residual open questions if any) in the PR body. Record the PR URL.
2. **Epic issue** in the planning repo (`planning.repo`): title `Epic: <name>`;
   body = a short abstract, link to spec/runbook paths + docs PR, and the fenced
   `epic-config`:

   ```yaml
   epic: <assigned after creation — edit the body to backfill>
   repo: <owner>/<planning-repo>
   project: <ProjectV2 number — omit to fall back to `planning.project`>
   docs_repo: <owner/name>
   worktree_prefix: <kebab>
   spec: <docs.spec_dir>/<file>.md
   runbook: <docs.runbook_dir>/<file>.md
   custom_gates: [<union of children's gates>]
   pr_budget: # optional — omit for built-in defaults
     max_non_test_lines: <int, default 400>
     test_globs: [<fnmatch patterns, default "tests/**", "**/*_test.py", "**/test_*.py", "**/*.test.ts">]
     exclude_globs: [<fnmatch patterns, default "*.lock", "**/__snapshots__/**", "**/generated/**">]
   ```

   `pr_budget` is a diff-size backstop on top of the slice seams from Phase 2 step
   3. Omit the block, or any of its three keys, to fall back to the built-in
   defaults shown above — `config.py`'s `resolve_pr_budget` merges it **per key**
   against the target repo's `.agents/epic.yaml` `pr_budget` (if any), with
   precedence epic-config > repo `epic.yaml` > built-in defaults, so overriding
   only `max_non_test_lines` here keeps the repo's `test_globs`/`exclude_globs`
   rather than discarding them; the resolved values always appear in `config.py`'s
   JSON output, so nothing is silently defaulted without being reported. Glob
   matching is `fnmatch`, whose `*` crosses `/`: write `*.lock`, not `**/*.lock` —
   `fnmatch("poetry.lock", "**/*.lock")` is `False` (the pattern needs a literal
   `/`), so a root-level lockfile would NOT be excluded and would count toward the
   budget. The shipped `**/__snapshots__/**` and `**/generated/**` deliberately
   match only *nested* directories — broadening either risks excluding real source
   and making the budget looser than intended.

   Create, then immediately `gh issue edit` to backfill `epic:` with the real number.
   Tag with the Epic issue type if the org has one (skip silently if not).
3. **Children**: create each issue in its working repo — body: deliverable,
   acceptance criteria, runbook section pointer, gate tags. Then:
   - `addSubIssue` each to the epic (cross-repo works);
   - `reprioritizeSubIssue` to match the agreed drive order;
   - `addBlockedBy` per the dependency graph;
   - add epic + every child to the configured project (`epic-config.project`,
     else `planning.project`) (`addProjectV2ItemById`, idempotent),
     set Status = Todo and the agreed Priority on each.
4. **Verify** (trust-but-verify your own mutations): re-query the epic's `subIssues`
   + each child's `blockedBy` + `projectItems` and diff against the approved plan.
   Fix any gap before reporting.
5. **Report**: epic URL, docs PR URL, child URLs with their blockers/priorities, and
   the suggested first command: `/epic <n> next` (after the docs PR merges — the
   driver reads spec/runbook from `origin/main` of `docs_repo`).

## Constraints

- Never create GitHub objects before phase-4 approval. If the session dies mid-
  materialize, re-running phase 5 must be idempotent: check for an existing epic
  issue with the same title before creating; `addSubIssue`/`addProjectV2ItemById`
  tolerate re-runs.
- Child issues must be self-sufficient for a driver session that reads ONLY that
  child + spec + runbook (the `/epic` driver does not skim siblings).
- Respect each repo's commit-message and PR conventions (e.g. a repo may require a
  `[TICKET-123]` ticket key).
