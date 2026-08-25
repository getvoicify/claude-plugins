"""Wave selection and merge-queue ordering. `runnable()`/`merge_queue()`/
`halt_reason()` do no I/O; `main()` is the thin impure shell."""

import argparse
import hashlib
import json
import re
import sys

import gh
import mergeability
import slices as slices_mod

_PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2}


def _priority_rank(child):
    return _PRIORITY_RANK.get(child.get("priority"), 99)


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
    if child.get("ledger_error"):
        return False
    rows = _ledger(child)
    if rows is None:
        return child.get("pr") is None and child.get("status") != "In Progress"
    if slices_mod.is_complete(rows):
        return False
    return slices_mod.is_dispatchable(rows)


def child_holds_slot(child):
    """Does this child occupy a max_parallel slot without being dispatchable?

    Named apart from `slices.holds_slot`, which takes ledger rows."""
    if child.get("ledger_error"):
        return False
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


_CLEAN_STATES = {"clean", "na"}


def became_ready_at(child):
    """Latest gate-clearing timestamp, or None if any gate is not clean."""
    pr = child.get("pr")
    if not pr or pr.get("state") != "OPEN":
        return None
    gates = pr.get("gates") or {}
    if any(s not in _CLEAN_STATES for s in gates.values()):
        return None
    stamps = [t for t in (pr.get("gate_cleared_at") or {}).values() if t]
    return max(stamps) if stamps else pr.get("opened_at")


def merge_queue(children):
    """Merge-ready children in FIFO readiness order; ties break on position."""
    ready = []
    for child in children:
        stamp = became_ready_at(child)
        if stamp is not None:
            ready.append((stamp, child["position"], child["number"]))
    ready.sort()
    return [number for _, _, number in ready]


def park_signature(gate, reason):
    """Stable 12-char digest of (gate, normalized reason)."""
    normalized = re.sub(r"\s+", " ", (reason or "").strip().lower())
    payload = f"{gate}|{normalized}".encode()
    return hashlib.sha256(payload).hexdigest()[:12]


def halt_reason(children, parks, threshold=3):
    """Why the run must halt, or None to keep going."""
    counts = {}
    for park in parks or []:
        if park.get("waiting_on_human"):
            continue
        sig = park_signature(park.get("gate"), park.get("reason"))
        counts[sig] = counts.get(sig, 0) + 1
    for sig in sorted(counts):
        if counts[sig] >= threshold:
            return f"systemic:{sig}"

    if all(c["state"] == "CLOSED" for c in children or []):
        return None
    if runnable(children, max_parallel=len(children) or 1, in_flight=0):
        return None
    # Live work that runnable() deliberately excludes from its own eligible
    # set is NOT a halt signal — two forms: a child with an open PR (past
    # the point runnable() will start it), and a child that is In Progress
    # with no PR yet (already being driven, between dispatch and PR-open).
    # Both are children runnable() will never re-offer, so without this
    # escape a perfectly healthy epic mid-dispatch reads as "no runnable
    # work" / "transitive-block" and the run halts on top of live work.
    if any(
        c["state"] == "OPEN"
        and (
            (c.get("pr") or {}).get("state") == "OPEN"
            or c.get("status") == "In Progress"
            or (not c["parked"] and _incomplete_ledger(c))
        )
        for c in children
    ):
        return None

    blocked_open = [
        c for c in children if c["state"] == "OPEN" and not c["parked"]
    ]
    return "transitive-block" if blocked_open else "no-runnable-work"


_CHILDREN_QUERY = """
query($owner:String!,$name:String!,$epic:Int!){
  repository(owner:$owner,name:$name){
    issue(number:$epic){
      subIssues(first:100){
        nodes{
          number state
          repository{ nameWithOwner }
          blockedBy(first:20){nodes{number}}
          projectItems(first:5){
            nodes{
              status: fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}
              priority: fieldValueByName(name:"Priority"){... on ProjectV2ItemFieldSingleSelectValue{name}}
            }
          }
        }
      }
    }
  }
}
"""

_PR_MAP_QUERY = """
query($owner:String!,$name:String!){
  repository(owner:$owner,name:$name){
    pullRequests(first:100, orderBy:{field:UPDATED_AT, direction:DESC}){
      nodes{ number state headRefName body closingIssuesReferences(first:100){nodes{number}} }
    }
  }
}
"""

_PARK_TRAILER_RE = re.compile(r"epic-park:\s*(\{.*\})")
_FAILED_RE = re.compile(r"FAILED:\s*(.+)")


def _project_field(nodes, key):
    for node in nodes or []:
        value = node.get(key)
        if value and value.get("name"):
            return value["name"]
    return None


def _fetch_children(repo, epic):
    owner, name = repo.split("/")
    data = gh.graphql(_CHILDREN_QUERY, owner=owner, name=name, epic=epic)
    nodes = data["repository"]["issue"]["subIssues"]["nodes"]
    children = []
    for position, node in enumerate(nodes):
        items = (node.get("projectItems") or {}).get("nodes")
        status = _project_field(items, "status")
        priority = _project_field(items, "priority")
        # Children may live in a different repo than the epic (SKILL.md's
        # "Checkout resolution (cross-repo children)"). Fall back to the
        # epic's own repo when the query omits it (older fixtures/tests, or
        # a schema that hasn't backfilled it) so single-repo epics are
        # unaffected.
        child_repo = ((node.get("repository") or {}).get("nameWithOwner")) or repo
        children.append({
            "number": node["number"],
            "state": node["state"],
            "repo": child_repo,
            "position": position,
            "priority": priority,
            "blocked_by": [
                b["number"] for b in (node.get("blockedBy") or {}).get("nodes") or []
            ],
            "parked": status == "Parked",
            "status": status,
            "pr": None,
        })
    return children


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


_REQUIRED_CHECK_FAIL_PREFIXES = ("check-failing:", "check-missing:", "blocked-unexplained:")


def _latest(stamps):
    values = [s for s in stamps if s]
    return max(values) if values else None


def _compute_gates(pr_detail, ruleset, threads, reviews):
    """Real prose-gate readiness, derived from the same signals
    `mergeability.py` uses for its merge/no-merge requirement set — reused
    directly via `mergeability.requirements()` rather than re-deriving the
    check/review/thread logic here.

    Folded to four named gates that map onto the requirement codes a drive
    subagent actually resolves BEFORE merge-queue entry:
      - "checks": required status checks (CI, and `claude-review` when it is
        one of them — see D3/SKILL.md).
      - "threads": unresolved review threads.
      - "review": formal review decision (CHANGES_REQUESTED / REVIEW_REQUIRED),
        aggregating every reviewer (human or bot — CodeRabbit, Copilot,
        Claude Review all submit formal reviews that fold into GitHub's own
        `reviewDecision`).
      - "draft": PR still marked draft.
    Structural, merge-phase-only concerns (`behind-base`, `conflict`) are
    deliberately excluded — those are resolved once, at merge-queue head-of-
    line admission, not while a child is still being driven in parallel.

    Returns (gates, gate_cleared_at). A gate absent from `gate_cleared_at`
    contributes no timestamp — `became_ready_at()` only needs ONE real stamp
    among all clean gates to skip the `opened_at` fallback.
    """
    reqs = mergeability.requirements(pr_detail, ruleset, threads)
    codes = {r["code"] for r in reqs}

    def has(prefix):
        return any(c.startswith(prefix) for c in codes)

    gates, cleared = {}, {}

    if has("check-pending:"):
        gates["checks"] = "pending"
    elif any(has(p) for p in _REQUIRED_CHECK_FAIL_PREFIXES):
        gates["checks"] = "red"
    else:
        gates["checks"] = "clean"
        stamp = _latest(c.get("completedAt") for c in pr_detail.get("statusCheckRollup") or [])
        if stamp:
            cleared["checks"] = stamp

    gates["threads"] = "pending" if has("thread-unresolved:") else "clean"

    if "changes-requested" in codes:
        gates["review"] = "red"
    elif "approval-missing" in codes:
        gates["review"] = "pending"
    else:
        gates["review"] = "clean"
        stamp = _latest(
            r.get("submittedAt") for r in reviews or [] if r.get("state") != "COMMENTED"
        )
        if stamp:
            cleared["review"] = stamp

    gates["draft"] = "red" if pr_detail.get("isDraft") else "clean"

    return gates, cleared


def _populate_prs(children, pr_maps):
    """Attach each child's PR, including its real gate readiness (`gates` +
    `gate_cleared_at`, computed via `mergeability.requirements()` on the
    child's OWN repo) and `opened_at` from a dedicated `gh pr view --json
    createdAt` call — the FIFO merge-queue fallback for gate-free/absent-gate
    children depends on this field being present.

    Gate/ruleset/thread lookups only run for an OPEN pr — `became_ready_at()`
    never considers a non-OPEN PR, so fetching them for closed/merged PRs
    would be pure waste.

    A failed lookup is NOT swallowed into a silently-None opened_at (that
    would re-strand the child from the merge queue, the exact bug this
    field exists to fix) — it propagates to main()'s GhError handler
    instead, which exits 2 with the standard error shape.
    """
    for child in children:
        repo = child["repo"]
        pr = (pr_maps.get(repo) or {}).get(child["number"])
        if not pr:
            continue
        extra = gh.run_json(
            ["pr", "view", str(pr["number"]), "--repo", repo, "--json", "createdAt,reviews"]
        )
        gates, cleared = {}, {}
        if pr["state"] == "OPEN":
            pr_detail, ruleset, threads = mergeability._fetch(repo, pr["number"])
            gates, cleared = _compute_gates(pr_detail, ruleset, threads, extra.get("reviews"))
        child["pr"] = {
            "state": pr["state"],
            "gates": gates,
            "gate_cleared_at": cleared,
            "opened_at": extra.get("createdAt"),
        }


def _populate_slices(children, include_closed=False):
    """Attach each child's parsed ledger as `child["slices"]`.

    None means the child has no ledger (pre-upgrade, or not yet posted) and the
    legacy rules apply. An unparseable ledger is NOT None — it sets
    `ledger_error` so the caller can park rather than silently fall back to the
    legacy path, which would treat a corrupt ledger as no ledger at all.

    By default a CLOSED child's ledger is never fetched — every consumer of
    `child["slices"]` in `schedule.py` only cares about OPEN children, so
    fetching a closed one would be pure API cost on every wake. `status.py`
    is the one caller that DOES need a CLOSED child's ledger (to detect a
    child closed with slices outstanding), so it passes `include_closed=True`
    — an infrequent reporting command, where the extra fetches are
    acceptable.
    """
    for child in children:
        child["slices"] = None
        child["ledger_error"] = None
        if not include_closed and child["state"] != "OPEN":
            continue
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


def _fetch_parks(children):
    """Machine-readable `epic-park:` trailers on every parked child's issue,
    read from the CHILD's own repo (cross-repo children may be parked in a
    repo other than the epic's home repo)."""
    parks = []
    for child in children:
        if not child.get("parked"):
            continue
        data = gh.run_json(["issue", "view", str(child["number"]), "--repo", child["repo"],
                             "--json", "comments"])
        for comment in reversed(data.get("comments") or []):
            body = comment.get("body") or ""
            trailer_match = _PARK_TRAILER_RE.search(body)
            if not trailer_match:
                continue
            try:
                info = json.loads(trailer_match.group(1))
            except json.JSONDecodeError:
                info = {}
            reason_match = _FAILED_RE.search(body)
            parks.append({
                "gate": info.get("gate"),
                "reason": reason_match.group(1).strip() if reason_match else "",
                "waiting_on_human": bool(info.get("waiting_on_human")),
            })
            break
    return parks


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Compute the runnable wave, the FIFO merge queue, and any halt reason."
    )
    parser.add_argument("--epic", type=int, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--max-parallel", type=int, default=3)
    parser.add_argument("--worktree-prefix", required=True)
    args = parser.parse_args(argv)

    try:
        children = _fetch_children(args.repo, args.epic)
        by_repo = {}
        for c in children:
            by_repo.setdefault(c["repo"], set()).add(c["number"])
        pr_maps = _fetch_pr_maps(by_repo, args.worktree_prefix)
        _populate_prs(children, pr_maps)
        _populate_slices(children)
        parks = _fetch_parks(children)
    except gh.GhError as err:
        message = err.stderr or str(err)
        print(json.dumps({"error": message}))
        sys.stderr.write(message + "\n")
        return 2

    in_flight = sum(
        1 for c in children
        if c["state"] == "OPEN" and not c["parked"] and child_holds_slot(c)
    )
    wave = runnable(children, args.max_parallel, in_flight)
    queue = merge_queue(children)
    halt = halt_reason(children, parks)
    ledger_errors = [
        {"child": c["number"], "error": c["ledger_error"]}
        for c in children if c.get("ledger_error")
    ]
    print(json.dumps({
        "wave": wave, "merge_queue": queue, "halt": halt,
        "ledger_errors": ledger_errors,
    }))
    return 1 if halt else 0


if __name__ == "__main__":
    raise SystemExit(main())
