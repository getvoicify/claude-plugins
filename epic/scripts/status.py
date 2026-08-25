"""Drift detection, sweep planning and the completion predicate. The pure
functions below do no I/O; `main()` is the thin impure shell and is
read-only — it never mutates anything (`--sweep` execution belongs to the
driver, not this script)."""
import argparse
import datetime
import json
import re
import sys

import gh
import slices as slices_mod
import watch_state
from schedule import discover_slice_prs, select_child_pr, _populate_slices


def epic_complete(children):
    """True when EVERY sub-issue is closed (never trust subIssuesSummary)."""
    return all(c["state"] == "CLOSED" for c in children or [])


def drift(children, epic):
    """Project-field values that disagree with reality. Reality wins."""
    out = []
    for child in sorted(children or [], key=lambda c: c["number"]):
        if child["state"] == "CLOSED" and child.get("status") != "Done":
            out.append(
                {"target": f"child:{child['number']}", "field": "status",
                 "actual": child.get("status"), "expected": "Done"}
            )
    if (
        epic
        and epic.get("state") == "CLOSED"
        and epic_complete(children)
        and epic.get("status") != "Done"
    ):
        out.append(
            {"target": "epic", "field": "status", "actual": epic.get("status"),
             "expected": "Done"}
        )
    return out


def sweep_plan(children):
    """Worktrees safe to remove: the child's PR is MERGED and, when the child
    has a ledger, that ledger is COMPLETE.

    A merged PR no longer means a child is finished under the slice model —
    it can mean the child is merely between slices, with more slices still to
    land in the SAME worktree. `SKILL.md` tells the operator this JSON is
    exactly what `--sweep` would remove, so a between-slices child (or one
    whose ledger failed to parse — fail-closed, never treated as safe) must
    not appear here even though its representative PR is MERGED. A child
    with NO ledger at all (pre-migration) keeps the original MERGED-only
    rule.
    """
    out = []
    for c in sorted(children or [], key=lambda c: c["number"]):
        if (c.get("pr") or {}).get("state") != "MERGED" or not c.get("branch"):
            continue
        if c.get("ledger_error"):
            continue
        rows = c.get("slices")
        if rows is not None and not slices_mod.is_complete(rows):
            continue
        out.append({"child": c["number"], "action": "remove-worktree", "branch": c["branch"]})
    return out


def watch_report(children, cursors, now_iso):
    """Live PR watches and how long each has been quiet.

    A long silence is reported here and NEVER parked — the run stays alive
    while an operator gets told which gate has gone quiet and for how long.
    """
    out = []
    for child in sorted(children or [], key=lambda c: c["number"]):
        pr = child.get("pr") or {}
        if pr.get("state") != "OPEN":
            continue
        cursor = (cursors or {}).get(child["number"])
        if not cursor or not cursor.get("last_activity_at"):
            continue
        out.append({
            "child": child["number"],
            "pr": pr.get("number"),
            "quiet_s": watch_state.elapsed_s(cursor["last_activity_at"], now_iso),
            "last_activity": list(cursor.get("last_changed") or []),
        })
    return out


_TITLE_SLICE_RE = re.compile(r"^\[(?P<k>\d+)/(?P<n>\d+)\]")


def slice_drift(children):
    """Ledger states that contradict reality, as drift records.

    A closed or Done child with slices outstanding is the unrecoverable case
    the fail-closed rule exists to prevent, so it is reported loudly rather
    than inferred away.
    """
    drift = []
    for child in children:
        if child.get("ledger_error"):
            drift.append({"child": child["number"], "kind": "unparseable-ledger"})
            continue

        rows = child.get("slices")
        if rows is None:
            continue

        complete = slices_mod.is_complete(rows)
        if not complete and (child.get("state") == "CLOSED" or child.get("status") == "Done"):
            drift.append({"child": child["number"], "kind": "done-with-incomplete-ledger"})
            continue

        pr = child.get("pr") or {}
        # Restricted to an OPEN slice PR (spec, "Status and drift"):
        # `select_child_pr` falls back to the highest slice number once no
        # OPEN PR exists, so after every non-final slice merges the
        # representative PR is the MERGED prior slice's PR, still titled for
        # the slice that just landed — comparing that title against
        # `next_slice` would false-fire on every between-slices child.
        if pr.get("state") == "OPEN":
            match = _TITLE_SLICE_RE.match(pr.get("title") or "")
            if match:
                nxt = slices_mod.next_slice(rows)
                expected = (nxt["index"] if nxt else len(rows), len(rows))
                if (int(match.group("k")), int(match.group("n"))) != expected:
                    drift.append({"child": child["number"], "kind": "title-ledger-mismatch"})
    return drift


def _slice_report(child):
    """Pure per-child slice summary for the report payload."""
    rows = child.get("slices")
    return {
        "number": child["number"],
        "slices": None if rows is None else {
            "merged": sum(1 for r in rows if r["state"] == "merged"),
            "total": len(rows),
            "complete": slices_mod.is_complete(rows),
        },
    }


def _now():
    """ISO-8601 UTC stamp. A monkeypatch point for the tests."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _load_cursors(children):
    """Watch cursors for every child with an open PR, keyed by child number.

    This always resolves the cursor directory via `watch_state.state_dir`'s
    own default lookup (`EPIC_WATCH_DIR`, else `~/.cache/epic/watch`) — there
    is no `--state-dir`-equivalent override here. A driver that runs
    `pr_watch.py --state-dir <custom>` writes cursors somewhere this
    function will never look, so `watches[]` comes back silently empty
    rather than erroring. Such a driver MUST set `EPIC_WATCH_DIR` to that
    same directory for the silence report to see anything.
    """
    cursors = {}
    for child in children or []:
        pr = child.get("pr") or {}
        if pr.get("state") == "OPEN" and pr.get("number"):
            cursors[child["number"]] = watch_state.load(child["repo"], pr["number"])
    return cursors


_ISSUE_QUERY = """
query($owner:String!,$name:String!,$epic:Int!){
  repository(owner:$owner,name:$name){
    issue(number:$epic){
      state
      projectItems(first:5){
        nodes{ status: fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}} }
      }
      subIssues(first:100){
        nodes{
          number state
          repository{ nameWithOwner }
          projectItems(first:5){
            nodes{ status: fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}} }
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
      nodes{ number state title headRefName body closingIssuesReferences(first:100){nodes{number}} }
    }
  }
}
"""


def _project_status(project_items):
    for node in (project_items or {}).get("nodes") or []:
        value = node.get("status")
        if value and value.get("name"):
            return value["name"]
    return None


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


def _fetch_pr_maps(by_repo_mapping, prefix):
    """PR maps keyed by repo — one `_fetch_pr_map` call per DISTINCT child
    repo, mirroring `schedule.py`. A child homed in a repo other than the
    epic's own would otherwise never show a PR here either, re-entering the
    wave forever from `status`'s point of view too."""
    return {
        repo: _fetch_pr_map(repo, prefix, sorted(children))
        for repo, children in sorted(by_repo_mapping.items())
    }


def _fetch(repo, epic, prefix):
    owner, name = repo.split("/")
    data = gh.graphql(_ISSUE_QUERY, owner=owner, name=name, epic=epic)
    issue = data["repository"]["issue"]
    epic_dict = {"state": issue["state"], "status": _project_status(issue.get("projectItems"))}

    children = []
    for node in issue["subIssues"]["nodes"]:
        # Children may live in a different repo than the epic. Fall back to
        # the epic's own repo when the query omits it (older fixtures/tests)
        # so single-repo epics are unaffected.
        child_repo = ((node.get("repository") or {}).get("nameWithOwner")) or repo
        children.append({
            "number": node["number"],
            "state": node["state"],
            "repo": child_repo,
            "status": _project_status(node.get("projectItems")),
        })

    by_repo = {}
    for c in children:
        by_repo.setdefault(c["repo"], set()).add(c["number"])
    pr_maps = _fetch_pr_maps(by_repo, prefix)
    for child in children:
        pr = (pr_maps.get(child["repo"]) or {}).get(child["number"])
        if pr:
            child["pr"] = {
                "state": pr["state"],
                "number": pr["number"],
                "title": pr.get("title"),
            }
            child["branch"] = pr.get("headRefName")
        else:
            child["pr"] = None
            child["branch"] = None

    return children, epic_dict


def main(argv=None):
    parser = argparse.ArgumentParser(description="Report epic status, drift, and sweep plan.")
    parser.add_argument("--epic", type=int, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--worktree-prefix", required=True)
    parser.add_argument("--sweep-plan", action="store_true",
                         help="include what --sweep would change (read-only; never mutates)")
    args = parser.parse_args(argv)

    try:
        children, epic = _fetch(args.repo, args.epic, args.worktree_prefix)
        # A CLOSED child's ledger matters here — status is what catches a
        # child closed with slices outstanding — so unlike schedule.py this
        # explicitly opts into fetching it too.
        _populate_slices(children, include_closed=True)
    except gh.GhError as err:
        message = err.stderr or str(err)
        print(json.dumps({"error": message}))
        sys.stderr.write(message + "\n")
        return 2

    result = {
        "complete": epic_complete(children),
        "drift": drift(children, epic),
        "slice_drift": slice_drift(children),
        "sweep_plan": sweep_plan(children) if args.sweep_plan else [],
        "watches": watch_report(children, _load_cursors(children), _now()),
        "children": [_slice_report(c) for c in sorted(children, key=lambda c: c["number"])],
    }
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
