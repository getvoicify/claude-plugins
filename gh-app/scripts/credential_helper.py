#!/usr/bin/env python3
"""A git credential helper backed by the GitHub App installation-token broker.

Git runs this as `credential_helper.py get` and feeds it `key=value` lines on
stdin. Every failure path is silent-and-zero on purpose: printing nothing lets
git fall through to the next helper in the chain, so a missing installation or
a broken broker degrades to whatever credentials the user already had rather
than breaking the git operation outright.
"""
import sys

import broker


USERNAME = "x-access-token"


def parse_input(text):
    """The `key=value` lines git wrote, up to the terminating blank line."""
    fields = {}
    for line in text.splitlines():
        if not line.strip():
            break
        key, separator, value = line.partition("=")
        if separator:
            fields[key.strip()] = value
    return fields


def repo_from_path(path):
    """`(owner, repo)` for a git credential `path`, or None if it is not one."""
    trimmed = (path or "").strip("/")
    if trimmed.endswith(".git"):
        trimmed = trimmed[: -len(".git")]
    parts = trimmed.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return parts[0], parts[1]


def main(argv=None, stdin=None):
    """Answer git's `get`, treating everything else as a no-op."""
    argv = sys.argv[1:] if argv is None else argv
    text = (sys.stdin if stdin is None else stdin).read()
    if not argv or argv[0] != "get":
        return 0

    fields = parse_input(text)
    if fields.get("protocol") != "https" or fields.get("host") != "github.com":
        return 0

    target = repo_from_path(fields.get("path"))
    if target is None:
        return 0

    try:
        token = broker.token_for_repo(*target)
    except Exception as err:
        sys.stderr.write(f"gh-app credential helper: falling through: {err}\n")
        return 0

    sys.stdout.write(f"username={USERNAME}\npassword={token}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
