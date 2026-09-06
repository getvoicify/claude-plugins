#!/usr/bin/env python3
"""Render the Claude-scoped gitconfig that signs git as the GitHub App.

`GIT_CONFIG_GLOBAL` *replaces* `~/.gitconfig` rather than layering on top of it,
so this file opens by including the operator's own config and only then
overrides the three things Claude needs: the credential chain, the SSH-to-HTTPS
rewrites (a GitHub App has no SSH identity at all), and the bot's commit
identity.

Order is load-bearing. The include comes first so the empty `helper =` entries
below can discard the personal helper it pulls in — git treats an empty
`credential.helper` as "forget every helper configured so far" — and `gh` is
kept last so repos the App is not installed on still resolve through whatever
credentials the operator already had.

Every interpolated path is `shlex.quote`d because a leading `!` hands the rest
of the line to a shell: an unquoted path with a space in it splits into two
words, the helper never runs, and git falls silently through to the operator's
own credentials — the one failure this file exists to prevent.
"""
import argparse
import os
import pathlib
import shlex
import shutil
import sys

import broker
import provision


DEFAULT_GITCONFIG_PATH = "~/.claude/github-app/gitconfig"

HOMEBREW_GH = "/opt/homebrew/bin/gh"

HELPER_SCRIPT = pathlib.Path(__file__).resolve().parent / "credential_helper.py"

CREDENTIAL_SECTION = '[credential "https://github.com"]'


class GitconfigError(broker.BrokerError):
    """The config cannot name the bot, so no gitconfig is rendered."""


def gitconfig_path():
    """Where the rendered file lives: `$GH_APP_GITCONFIG`, else the default."""
    return pathlib.Path(os.environ.get("GH_APP_GITCONFIG") or DEFAULT_GITCONFIG_PATH).expanduser()


def personal_gitconfig():
    """The operator's own `~/.gitconfig`, which the rendered file includes."""
    return pathlib.Path("~/.gitconfig").expanduser()


def gh_path():
    """Where `gh` lives, or None on a machine that has none."""
    found = shutil.which("gh")
    if found:
        return found
    return HOMEBREW_GH if os.path.exists(HOMEBREW_GH) else None


def render(config, gh=None, helper=None):
    """The gitconfig text for `config`, byte-identical from one run to the next.

    `helper` names the credential helper the file points at. It defaults to the
    copy beside this module, and `install.py` overrides it so the long-lived
    file names the installed copy rather than whatever tree rendered it.
    """
    user_id = config.get("bot_user_id")
    if not user_id:
        raise GitconfigError(
            "config has no bot_user_id: run provision.py again rather than "
            "signing commits with the app id, which links them to no account"
        )
    slug = config["app_slug"]
    helper = HELPER_SCRIPT if helper is None else helper
    helpers = [
        "    helper =",
        f"    helper = !{shlex.quote(sys.executable)} {shlex.quote(str(helper))}",
    ]
    if gh:
        helpers.append(f"    helper = !{shlex.quote(gh)} auth git-credential")
    lines = [
        "[include]",
        f"    path = {personal_gitconfig()}",
        "",
        "[credential]",
        "    helper =",
        "",
        CREDENTIAL_SECTION,
        *helpers,
        "    useHttpPath = true",
        "",
        '[url "https://github.com/"]',
        "    insteadOf = git@github.com:",
        "    insteadOf = ssh://git@github.com/",
        "",
        "[user]",
        f"    name = {config.get('bot_name') or provision.bot_name(slug)}",
        f"    email = {provision.bot_email(user_id, slug)}",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    """Render the gitconfig and print where it landed."""
    parser = argparse.ArgumentParser(description="Render the Claude-scoped gitconfig.")
    parser.add_argument("--output",
                        help=f"where to write it (default: $GH_APP_GITCONFIG, "
                             f"else {DEFAULT_GITCONFIG_PATH})")
    args = parser.parse_args(argv)

    path = pathlib.Path(args.output).expanduser() if args.output else gitconfig_path()
    try:
        config = broker.load_config()
        gh = gh_path()
        if not gh:
            sys.stderr.write("gh not found: git cannot fall back to your own credentials "
                             "on repos the App is not installed on.\n")
        text = render(config, gh)
    except broker.BrokerError as err:
        sys.stderr.write(f"{err}\n")
        return 1
    provision.write_private(path, text)
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
