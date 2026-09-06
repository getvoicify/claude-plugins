#!/usr/bin/env python3
"""Copy the App scripts somewhere stable and point the gitconfig at that copy.

The rendered gitconfig is long-lived and git reads it outside Claude Code
entirely, so the helper path baked into it has to outlive whatever tree
rendered it. A git worktree is deleted when its branch merges, a branch
checkout moves, and a plugin cache directory is rewritten on every update —
and the moment that path stops resolving, git skips the helper and quietly
signs everything as the human operator instead.

So nothing ever renders a gitconfig pointing into a source tree: the scripts
are copied to `~/.claude/github-app/scripts` first, and the file names the
copies. Only what the credential chain and the hook actually reach is
installed; the private key, `config.json`, and the token cache are never
touched, and neither is `~/.claude/settings.json` — enabling is a separate,
deliberate step the operator takes with the JSON printed at the end.

Which scripts those are is read off the import graph rather than listed by
hand. A hand-maintained list is right until somebody adds an import, and then
it is wrong in the one place nothing exercises: every script sits in a single
directory in the source tree, so a sibling missing from the install still
resolves there and every test passes while the installed copy raises
`ModuleNotFoundError` on its first line.
"""
import argparse
import ast
import datetime
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys

import broker
import gitconfig


DEFAULT_HOME = "~/.claude/github-app"

SCRIPTS_DIRNAME = "scripts"
HELPER_NAME = "credential_helper.py"
HOOK_NAME = "hook.py"

ENTRY_SCRIPTS = (HELPER_NAME, HOOK_NAME)

PROVENANCE_NAME = "INSTALLED.json"

DIR_MODE = 0o700
SCRIPT_MODE = 0o755
PROVENANCE_MODE = 0o644

SOURCE_DIR = pathlib.Path(__file__).resolve().parent


class InstallError(broker.BrokerError):
    """The scripts cannot be installed without losing something already there."""


def sibling_imports(path):
    """The modules `path` imports from its own directory.

    Read from the parsed source rather than by importing it: this runs at
    module scope, and importing a script to find out what it imports would run
    it — `provision.py` alone would open a browser.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names = [node.module]
        else:
            continue
        for name in names:
            sibling = f"{name.split('.')[0]}.py"
            if (path.parent / sibling).is_file():
                found.append(sibling)
    return found


def import_closure(source, entries=ENTRY_SCRIPTS):
    """Every script in `source` the entry points reach, directly or through a sibling."""
    seen = set()
    pending = list(entries)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        pending.extend(sibling_imports(source / name))
    return tuple(sorted(seen))


INSTALLED_SCRIPTS = import_closure(SOURCE_DIR)


def app_home():
    """Where the installed copies live: `$GH_APP_HOME`, else the default."""
    return pathlib.Path(os.environ.get("GH_APP_HOME") or DEFAULT_HOME).expanduser()


def scripts_dir():
    """The directory the installed scripts are copied into."""
    return app_home() / SCRIPTS_DIRNAME


def gitconfig_path():
    """Where the rendered gitconfig lands: `$GH_APP_GITCONFIG`, else beside the install."""
    override = os.environ.get("GH_APP_GITCONFIG")
    return pathlib.Path(override).expanduser() if override else app_home() / "gitconfig"


def source_commit(source=None):
    """The commit the copied scripts came from, or None outside a repo."""
    source = SOURCE_DIR if source is None else source
    try:
        result = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                                capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def differs(source, destination):
    """True when an installed copy is no longer the file it was copied from."""
    try:
        return destination.read_bytes() != source.read_bytes()
    except OSError:
        return False


def copy_scripts(source, target, force=False):
    """Copy the installed set into `target`, refusing to lose a changed copy."""
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, DIR_MODE)
    os.chmod(target, DIR_MODE)
    if not force:
        changed = [name for name in INSTALLED_SCRIPTS
                   if differs(source / name, target / name)]
        if changed:
            raise InstallError(
                f"{target} already holds a different {', '.join(changed)}: "
                f"re-run with --force to overwrite"
            )
    for name in INSTALLED_SCRIPTS:
        destination = target / name
        shutil.copyfile(source / name, destination)
        os.chmod(destination, SCRIPT_MODE)
    return target


def provenance(source, now=None):
    """What the installed copies are, and where they came from."""
    moment = datetime.datetime.now(datetime.timezone.utc) if now is None else now
    return {
        "source_path": str(source),
        "source_commit": source_commit(source),
        "installed_at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "files": list(INSTALLED_SCRIPTS),
    }


def write_provenance(target, source, now=None):
    """Record the provenance beside the copies, so a stale install is obvious."""
    path = target / PROVENANCE_NAME
    path.write_text(json.dumps(provenance(source, now), indent=2) + "\n", encoding="utf-8")
    os.chmod(path, PROVENANCE_MODE)
    return path


def render_gitconfig(target):
    """Render the gitconfig against the *installed* helper, never the source one."""
    config = broker.load_config()
    gh = gitconfig.gh_path()
    if not gh:
        sys.stderr.write("gh not found: git cannot fall back to your own credentials "
                         "on repos the App is not installed on.\n")
    return broker.write_private(gitconfig_path(),
                                gitconfig.render(config, gh, helper=target / HELPER_NAME))


def settings_snippet(target):
    """The settings.json the operator would add — printed, never written."""
    return json.dumps({
        "env": {"GIT_CONFIG_GLOBAL": str(gitconfig_path())},
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"python3 {shlex.quote(str(target / HOOK_NAME))}",
                        },
                    ],
                },
            ],
        },
    }, indent=2)


def main(argv=None):
    """Install the scripts, render the gitconfig, and print what to enable."""
    parser = argparse.ArgumentParser(
        description="Copy the GitHub App scripts to a stable location and render the gitconfig.")
    parser.add_argument("--force", action="store_true",
                        help="overwrite installed copies that no longer match the source")
    args = parser.parse_args(argv)

    try:
        target = copy_scripts(SOURCE_DIR, scripts_dir(), force=args.force)
        write_provenance(target, SOURCE_DIR)
        rendered = render_gitconfig(target)
    except broker.BrokerError as err:
        sys.stderr.write(f"{err}\n")
        return 1

    print(f"scripts:   {target}")
    print(f"gitconfig: {rendered}")
    print()
    print("Nothing here edits ~/.claude/settings.json. To enable it, add:")
    print(settings_snippet(target))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
