"""The HARD worktree constraints, as violation codes. The `check()` function
itself does no I/O; `main()` is the thin impure shell that gathers git facts
via `gh.run_git`/`gh.run_json` — all shelling out stays confined to gh.py."""
import argparse
import json
import os
import re
import sys

import gh
from config import ConfigError, validate_prefix


def check(prefix, child, worktrees, max_concurrent, inside_worktree, invalid_start=False,
          slice_number=1, current_branch=None):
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
    return any(
        current_branch.startswith(f"{prefix}-{child}-s{k}-")
        for k in (slice_number - 1, slice_number)
    )


def _parse_worktree_list(porcelain_text):
    """Parse `git worktree list --porcelain` output into entry dicts."""
    entries = []
    entry = None
    for line in (porcelain_text or "").splitlines():
        if line.startswith("worktree "):
            if entry is not None:
                entries.append(entry)
            entry = {"path": line[len("worktree "):], "branch": None, "detached": False}
        elif entry is None:
            continue
        elif line.startswith("branch "):
            entry["branch"] = line[len("branch "):].removeprefix("refs/heads/")
        elif line.strip() == "detached":
            entry["detached"] = True
    if entry is not None:
        entries.append(entry)
    return entries


def _fetch(prefix, child):
    """Git facts a preflight check needs: sibling worktree names, whether cwd
    is itself inside a linked worktree, whether cwd's branch state is an
    invalid start (detached HEAD or the repo's default branch), and the
    branch currently checked out in this child's own worktree (or None)."""
    porcelain = gh.run_git(["worktree", "list", "--porcelain"])
    entries = _parse_worktree_list(porcelain)
    names = [os.path.basename(e["path"].rstrip("/")) for e in entries]

    cwd = os.path.realpath(os.getcwd())
    main_entry = entries[0] if entries else None
    # Match the LONGEST worktree path that contains cwd, not the first one
    # found. Linked worktrees commonly live nested under the main checkout
    # (this repo's own layout: `.claude/worktrees/<child>`), so the main
    # entry's path is itself a string prefix of every linked entry's path —
    # a first-match scan would always resolve to main and never detect that
    # cwd is actually inside a linked (nested) worktree.
    current = None
    best_len = -1
    for e in entries:
        p = os.path.realpath(e["path"])
        if (cwd == p or cwd.startswith(p + os.sep)) and len(p) > best_len:
            current = e
            best_len = len(p)
    inside_worktree = bool(current and main_entry and current is not main_entry)

    current_branch = (current or {}).get("branch")
    detached = (current or {}).get("detached", False)
    # No try/except here: a failure to determine the default branch must not
    # silently mean "not invalid" — that's a safety check failing open. Let
    # GhError propagate to main(), which exits 2 with the standard error
    # shape instead of proceeding on an unknown answer.
    info = gh.run_json(["repo", "view", "--json", "defaultBranchRef"])
    default_branch = (info.get("defaultBranchRef") or {}).get("name")
    invalid_start = bool(detached or (current_branch and current_branch == default_branch))

    child_branch = None
    for e in entries:
        if os.path.basename(e["path"].rstrip("/")) == f"{prefix}-{child}":
            child_branch = e.get("branch")
            break

    return names, inside_worktree, invalid_start, child_branch


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the HARD worktree constraints.")
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--child", type=int, required=True)
    parser.add_argument("--max-concurrent", type=int, required=True)
    parser.add_argument("--slice", type=int, default=1, dest="slice_number")
    args = parser.parse_args(argv)

    try:
        names, inside_worktree, invalid_start, child_branch = _fetch(args.prefix, args.child)
    except gh.GhError as err:
        message = err.stderr or str(err)
        print(json.dumps({"error": message}))
        sys.stderr.write(message + "\n")
        return 2

    violations = check(
        args.prefix, args.child, names, args.max_concurrent, inside_worktree, invalid_start,
        args.slice_number, child_branch,
    )
    print(json.dumps({"violations": violations}))
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
