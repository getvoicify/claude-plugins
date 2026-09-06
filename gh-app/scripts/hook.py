#!/usr/bin/env python3
"""A PreToolUse hook that keeps Bash's git and gh on the GitHub App identity.

Configuration alone cannot enforce the App, because `gh` erases the credential
chain: it runs git with `-c credential.helper=` plus its own
`gh auth git-credential` helper, and command-line config outranks every config
file. So every gh-driven git operation authenticates as the human operator no
matter what the rendered gitconfig says. Exporting `GH_TOKEN` fixes both halves
at once — gh's own API calls and the git operations gh drives.

Nothing here may ever break Bash. The hook ships before the App is provisioned,
so a missing config, an unreadable payload, or a repo it cannot identify all
mean "pass the command through untouched".
"""
import datetime
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys

import broker
import gitconfig


EXIT_BLOCK = 2

BROKER_SCRIPT = pathlib.Path(__file__).resolve().parent / "broker.py"

REMOTE_TIMEOUT_SECONDS = 10

BROKER_TIMEOUT_SECONDS = 10

REMOTE_PREFIXES = (
    "git@github.com:",
    "ssh://git@github.com/",
    "https://github.com/",
)

SEPARATORS = (";", "&&", "||", "|", "&", "(", ")", "{", "}", "\n")

WRAPPERS = ("env", "sudo", "command", "exec", "nohup", "time", "builtin")

SHELLS = ("sh", "bash", "zsh", "dash", "ksh", "ash")

EXPORTERS = ("export", "declare", "typeset", "readonly", "local")

NESTING_LIMIT = 4

NO_GIT_INSIDE = frozenset({
    "awk", "basename", "cat", "cd", "chmod", "cp", "cut", "date", "diff",
    "dirname", "du", "echo", "false", "fgrep", "find", "grep", "head", "jq",
    "kill", "less", "ln", "ls", "mkdir", "more", "mv", "printf", "ps", "pwd",
    "readlink", "realpath", "rg", "rm", "rmdir", "sed", "sleep", "sort",
    "stat", "tail", "tee", "test", "touch", "tr", "true", "uniq", "wc",
    "which", "whoami",
})

ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

CREDENTIAL_OVERRIDE = re.compile(r"^credential\.(?:.+\.)?helper=", re.IGNORECASE)

INLINE_CREDENTIALS = re.compile(r"https://[^/\s@]+@github\.com", re.IGNORECASE)

SSH_GITHUB_URL = re.compile(r"^(?:git@github\.com:|ssh://git@github\.com/)", re.IGNORECASE)

REPO_FLAGS = ("--repo", "-R")

CREDENTIAL_KEY = re.compile(r"^credential\.(?:.+\.)?helper$", re.IGNORECASE)

HEREDOC_DELIMITER = re.compile(
    r"<<-?\s*(?:'([^']*)'|\"([^\"]*)\"|([A-Za-z_][A-Za-z0-9_]*))")

CONFIG_READS = ("--get", "--get-all", "--get-regexp", "--get-urlmatch",
                "--get-color", "--get-colorbool", "--list", "-l")

ENV_BYPASSES = (
    ("GIT_CONFIG_COUNT=",
     "blocked: GIT_CONFIG_COUNT= with GIT_CONFIG_KEY_*/GIT_CONFIG_VALUE_* injects config "
     "straight into git, and that outranks every config file — the same defeat as "
     "-c credential.helper=, spelled as an environment variable. Drop the assignment and "
     "let the GitHub App credential helper answer."),
    ("GIT_CONFIG_SYSTEM=",
     "blocked: GIT_CONFIG_SYSTEM= repoints git at a system config you control, which can "
     "reintroduce a personal credential helper underneath the Claude gitconfig. Drop the "
     "assignment."),
    ("GIT_ASKPASS=",
     "blocked: GIT_ASKPASS= feeds git a password of its own, which authenticates as whoever "
     "owns that secret rather than as the GitHub App. Drop the assignment."),
)

DEFAULT_AUDIT_LOG = "~/.claude/github-app/audit.log"
AUDIT_DIR_MODE = 0o700
AUDIT_FILE_MODE = 0o600

REDACTED = "<redacted>"

INLINE_SECRET = re.compile(r"(https://)[^/\s@]+(@)", re.IGNORECASE)

SECRET_WORD = r"[A-Za-z0-9_]*(?:token|password|passwd)[A-Za-z0-9_]*"

SECRET_VALUE = r"\"[^\"]*\"|'[^']*'|[^\s'\"]+"

SECRET_ASSIGNMENT = re.compile(
    rf"(?<![A-Za-z0-9])({SECRET_WORD})\s*=\s*(?:{SECRET_VALUE})", re.IGNORECASE)

SECRET_FLAG = re.compile(
    rf"(--?[A-Za-z0-9-]*(?:token|password|passwd)[A-Za-z0-9-]*)\s+"
    rf"(?:\"[^\"]*\"|'[^']*'|[^-\s]\S*)", re.IGNORECASE)

SECRET_TOKENS = (
    # `v1.` first: a legacy installation token is `v1.` plus forty hex digits,
    # and the bare-hex rule below would otherwise leave the `v1.` behind.
    re.compile(r"\bv1\.[0-9a-fA-F]{8,}\b"),
    re.compile(r"github_pat_[A-Za-z0-9_]+"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]+"),
    # A classic PAT is forty hex digits and so is a commit SHA; nothing in the
    # string tells them apart. Losing a SHA from the log costs a little
    # context, leaking a PAT costs the account, so the log blanks both.
    re.compile(r"\b[0-9a-fA-F]{40}\b"),
)


def tokenize(command):
    """The words a shell would see, operators kept as words of their own."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return command.split()


def segments(tokens):
    """`tokens` split at the operators that start a fresh command."""
    found = []
    current = []
    for token in tokens:
        if token in SEPARATORS:
            found.append(current)
            current = []
        else:
            current.append(token)
    found.append(current)
    return [segment for segment in found if segment]


def head_index(segment):
    """Where the program sits in a segment, past its env assignments and wrappers."""
    seen_wrapper = False
    for index, word in enumerate(segment):
        if ASSIGNMENT.match(word) or word in WRAPPERS:
            seen_wrapper = seen_wrapper or word in WRAPPERS
            continue
        if seen_wrapper and word.startswith("-"):
            continue
        return index
    return None


def head(segment):
    """The program a segment runs, past its env assignments and wrappers."""
    index = head_index(segment)
    return None if index is None else os.path.basename(segment[index])


def command_segments(command):
    """Every command `command` would run, newline-separated ones included.

    Segmenting line by line is what catches `cd sub<newline>gh pr create`:
    shlex reads a newline as plain whitespace, so one tokenization of the whole
    string would see a single long `cd` invocation and hand gh no token. The
    block checks run both ways — see `blocked_reason` — because a quoted body
    has to survive as one token there, so that a commit message about `git
    remote set-url` reads as the prose it is.
    """
    found = []
    for line in command.splitlines():
        found.extend(segments(tokenize(line)))
    return found


def substitutions(command):
    """Every command substitution body in `command`: `$(...)` and backticks.

    Hand-scanned rather than matched with a regex because `$(...)` nests, and a
    body that swallows too little is exactly the blindness this closes.
    """
    found = []
    index = 0
    while index < len(command):
        if command[index] == "`":
            end = command.find("`", index + 1)
            if end < 0:
                break
            found.append(command[index + 1:end])
            index = end + 1
        elif command.startswith("$(", index):
            depth = 1
            cursor = index + 2
            while cursor < len(command) and depth:
                depth += {"(": 1, ")": -1}.get(command[cursor], 0)
                cursor += 1
            if depth:
                break
            found.append(command[index + 2:cursor - 1])
            index = cursor
        else:
            index += 1
    return found


def shell_body(segment, start):
    """The script a `sh -c <script>` segment runs, or None if it runs none."""
    for index in range(start, len(segment) - 1):
        word = segment[index]
        if word.startswith("-") and not word.startswith("--") and word.endswith("c"):
            return segment[index + 1]
    return None


def nested_commands(command):
    """Every command string `command` hands to a shell of its own to run.

    Without this a wrapper is a blind spot: `bash -c "git push"` shows shlex a
    single `bash` invocation with an opaque argument, and the whole hook — the
    token, the gitconfig, the audit line — falls silently through.
    """
    found = substitutions(command)
    for segment in command_segments(command):
        index = head_index(segment)
        if index is None:
            continue
        program = os.path.basename(segment[index])
        if program in SHELLS:
            body = shell_body(segment, index + 1)
            if body is not None:
                found.append(body)
        elif program == "eval":
            found.append(" ".join(segment[index + 1:]))
    return found


def invokes(command, program, depth=NESTING_LIMIT):
    """Whether any command in `command` runs `program`, through wrappers included."""
    if any(head(segment) == program for segment in command_segments(command)):
        return True
    if depth <= 0:
        return False
    return any(invokes(nested, program, depth - 1) for nested in nested_commands(command))


def may_run_git(command):
    """Whether `command` could reach git — which anything unrecognised could.

    The safe list is the whole point: a wrapper, a script or a task runner can
    all shell out to git, so only a program known to hold no git inside it
    escapes the `GIT_CONFIG_GLOBAL` self-heal. Guessing wrong here costs one
    harmless env var; guessing the other way costs the App's identity.

    gh is emphatically not on that list. `gh pr checkout`, `gh repo clone` and
    `gh pr merge` all run git themselves, and the token alone does not settle
    who a commit is from — without the config path the identity comes off the
    operator's own `~/.gitconfig`. The variable is only a path to a file, so
    handing it to gh costs nothing and closes that.
    """
    for segment in command_segments(command):
        program = head(segment)
        if program is not None and program not in NO_GIT_INSIDE:
            return True
    return False


def sets_gh_token(command):
    """Whether the command really assigns `GH_TOKEN`, rather than just naming it.

    A substring test cannot tell an assignment from prose, and reading a PR body
    that reminds someone to set the variable as if it were an assignment hands
    that gh call straight back to the operator's personal credentials.
    """
    for segment in command_segments(command):
        index = head_index(segment)
        program = None if index is None else os.path.basename(segment[index])
        for position, word in enumerate(segment):
            if word == "GH_TOKEN" and program in EXPORTERS and position > index:
                return True
            if not word.startswith("GH_TOKEN="):
                continue
            if index is None or position < index or program in EXPORTERS:
                return True
    return False


def credential_override(tokens):
    """Whether the command overrides a credential helper on git's command line."""
    for index, token in enumerate(tokens):
        if CREDENTIAL_OVERRIDE.match(token) and index and tokens[index - 1] == "-c":
            return True
        if token.startswith("-c") and CREDENTIAL_OVERRIDE.match(token[2:]):
            return True
    return False


def ssh_remote_rewrite(tokens):
    """Whether the command repoints a remote at an SSH GitHub URL."""
    for segment in segments(tokens):
        if head(segment) != "git" or "remote" not in segment or "set-url" not in segment:
            continue
        if any(SSH_GITHUB_URL.match(word) for word in segment):
            return True
    return False


def credential_helper_write(tokens):
    """Whether the command writes a credential helper into a git config file."""
    for segment in segments(tokens):
        if head(segment) != "git" or "config" not in segment:
            continue
        if any(word in CONFIG_READS for word in segment):
            continue
        if any(CREDENTIAL_KEY.match(word) for word in segment):
            return True
    return False


def foreign_gitconfig(tokens):
    """The `GIT_CONFIG_GLOBAL` value the command sets, if it is not ours."""
    ours = str(gitconfig.gitconfig_path())
    for token in tokens:
        if not token.startswith("GIT_CONFIG_GLOBAL="):
            continue
        value = token.partition("=")[2]
        if str(pathlib.Path(value).expanduser()) != ours:
            return value
    return None


def scan_quotes(line, quote):
    """The quote `line` leaves open, and the heredoc delimiter it opens."""
    delimiter = None
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if quote is None:
            if char in "'\"":
                quote = char
            elif line.startswith("<<", index):
                match = HEREDOC_DELIMITER.match(line, index)
                if match:
                    if delimiter is None:
                        delimiter = next(word for word in match.groups() if word is not None)
                    index = match.end()
                    continue
        elif char == quote:
            quote = None
        index += 1
    return quote, delimiter


def code_lines(command):
    """The lines of `command` a shell would read as code rather than as text.

    A line that opens inside a quote, or that falls inside a heredoc body, is
    prose: a commit message about `git remote set-url` or a PR comment
    explaining `git config credential.helper` says those words without running
    them. Every other line is a command in its own right and has to be checked
    as one, which is what a single tokenization of the whole string cannot do.
    """
    found = []
    quote = None
    heredoc = None
    for line in command.splitlines():
        if heredoc is not None:
            if line.strip() == heredoc:
                heredoc = None
            continue
        if quote is None:
            found.append(line)
        quote, delimiter = scan_quotes(line, quote)
        if delimiter is not None and quote is None:
            heredoc = delimiter
    return found


def blocked_reason(command, tokens):
    """Why this command must not run, or None when it may.

    Checked as a whole and then line by line, because neither pass catches
    what the other does. shlex reads a newline as plain whitespace, so one
    tokenization of `cd sub<newline>git config --global credential.helper x`
    sees a single long `cd` invocation and every rule keyed on the program a
    segment runs — the `git config` and `git remote set-url` rules — looks
    straight past it. The whole-command pass is what keeps a quoted body one
    token, so a commit message about a bypass reads as the prose it is; the
    per-line pass keeps that true for itself by skipping the lines
    `code_lines` knows are quoted or heredoc text.
    """
    reason = bypass_reason(command, tokens)
    if reason is not None:
        return reason
    for line in code_lines(command):
        reason = bypass_reason(line, tokenize(line))
        if reason is not None:
            return reason
    return None


def bypass_reason(command, tokens):
    """Why this one command must not run, or None when it may."""
    if credential_override(tokens):
        return ("blocked: -c credential.helper= overrides the credential chain on the "
                "command line, which outranks every config file and drops Claude back "
                "onto your personal credentials. Drop the -c flag and let the "
                "GitHub App credential helper answer.")
    if INLINE_CREDENTIALS.search(command):
        return ("blocked: an inline https://<credentials>@github.com URL authenticates as "
                "whoever owns that secret, not as the GitHub App — and leaks the secret "
                "into the transcript. Use a plain https://github.com/<owner>/<repo> URL.")
    if any(token.startswith("GIT_SSH_COMMAND=") for token in tokens):
        return ("blocked: GIT_SSH_COMMAND= pushes git onto SSH, where the GitHub App has "
                "no identity at all. Leave the remote on https://github.com/ so the App "
                "credential helper can answer.")
    if ssh_remote_rewrite(tokens):
        return ("blocked: git remote set-url to an SSH GitHub URL undoes the insteadOf "
                "rewrite that keeps git on the App. Set the remote to "
                "https://github.com/<owner>/<repo>.git instead.")
    for prefix, reason in ENV_BYPASSES:
        if any(token.startswith(prefix) for token in tokens):
            return reason
    if credential_helper_write(tokens):
        return ("blocked: git config writes credential.helper into a config file, and with "
                f"GIT_CONFIG_GLOBAL set that file is the Claude gitconfig at "
                f"{gitconfig.gitconfig_path()} — so a personal helper would replace the "
                "GitHub App's there and outlive this session. Nothing needs setting: the App "
                "helper is already rendered into that file. To change your own git, unset "
                "GIT_CONFIG_GLOBAL in your own shell and run it there.")
    foreign = foreign_gitconfig(tokens)
    if foreign is not None:
        return (f"blocked: GIT_CONFIG_GLOBAL={foreign} points away from the Claude "
                f"gitconfig at {gitconfig.gitconfig_path()}, which carries the App's "
                "credential chain and commit identity. Drop the assignment.")
    return None


def repo_from_remote(url):
    """`(owner, repo)` for a GitHub remote URL, or None if it names no GitHub repo."""
    text = (url or "").strip()
    for prefix in REMOTE_PREFIXES:
        if text.lower().startswith(prefix):
            rest = text[len(prefix):]
            break
    else:
        return None
    if rest.endswith(".git"):
        rest = rest[: -len(".git")]
    parts = rest.strip("/").split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return parts[0], parts[1]


def every_segment(command, depth=NESTING_LIMIT):
    """Every command segment in `command`, through shell wrappers included."""
    found = list(command_segments(command))
    if depth > 0:
        for nested in nested_commands(command):
            found.extend(every_segment(nested, depth - 1))
    return found


def named_repo(segment):
    """The `--repo`/`-R` value a gh segment carries, or None if it names none.

    A word with whitespace in it is a quoted body rather than a flag, so a PR
    comment explaining how to pass `-R owner/repo` stays the prose it is.
    """
    for index, word in enumerate(segment):
        if len(word.split()) != 1:
            continue
        if word in REPO_FLAGS:
            return segment[index + 1] if index + 1 < len(segment) else ""
        if word.startswith("--repo="):
            return word.partition("=")[2]
        if word.startswith("-R") and len(word) > 2:
            return word[2:]
    return None


def named_directory(segment, start):
    """The directory a `git -C <dir>` segment runs in, or None if it names none.

    Only the options ahead of the subcommand count, which is git's own rule:
    the `-C` in `git diff -C50` is a rename threshold, not a directory.
    """
    index = start + 1
    while index < len(segment):
        word = segment[index]
        if word == "-C":
            return segment[index + 1] if index + 1 < len(segment) else ""
        if word.startswith("-C") and len(word) > 2 and len(word.split()) == 1:
            return word[2:]
        if word == "-c":
            index += 2
            continue
        if not word.startswith("-"):
            return None
        index += 1
    return None


def repo_from_flag(value):
    """`(owner, repo)` for a gh `--repo` value, or None if it names no GitHub repo."""
    text = value or ""
    if not text or len(text.split()) != 1:
        return None
    from_url = repo_from_remote(text)
    if from_url is not None:
        return from_url
    parts = text.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    owner, repo = parts
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    return (owner, repo) if repo else None


def target_repo(command, cwd):
    """The repo the command actually targets, or None when nothing resolves one.

    Reading the target off `cwd` alone exports the wrong installation's token
    over a command that says outright what it is aiming at: `gh pr create
    --repo other/repo`, `gh issue list -R other/repo`, `git -C ../other push`.
    The token that arrives is for whatever repo the shell happens to sit in,
    which turns a call the operator's own credentials would have answered into
    a 404. So when the command names a target, that target wins.

    When the named target resolves to nothing, the answer is no repo at all
    rather than a fall back to `cwd`: no token leaves gh on the operator's
    credentials, which may well work, while the wrong token cannot.
    """
    for segment in every_segment(command):
        index = head_index(segment)
        if index is None:
            continue
        program = os.path.basename(segment[index])
        if program == "gh":
            named = named_repo(segment)
            if named is not None:
                return repo_from_flag(named)
        elif program == "git":
            directory = named_directory(segment, index)
            if not directory:
                if directory is not None:
                    return None
                continue
            return repo_for_cwd(os.path.join(str(cwd or "."), directory))
    return repo_for_cwd(cwd)


def repo_for_cwd(cwd):
    """`(owner, repo)` for the origin of the repo at `cwd`, or None."""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd or "."), "remote", "get-url", "origin"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=REMOTE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return repo_from_remote(result.stdout.decode("utf-8", "replace"))


def token_export(owner, repo):
    """The prefix that hands `gh` an App token without ever spelling it out.

    `export` rather than a bare `GH_TOKEN=... gh ...` prefix because the bare
    form binds only to the first command of a chain: `GH_TOKEN=x cd sub && gh
    ...` leaves gh with no token at all. Command substitution rather than a
    minted literal so the token never reaches the transcript or the audit log,
    and the `unset` keeps the soft fallback: no installation, no token, and gh
    goes on using whatever credentials the operator already had.

    The watchdog is what makes that fallback reachable: a blackholed
    api.github.com — a captive portal, a dropped VPN — would otherwise leave the
    substitution waiting forever, and with it the operator\'s whole gh command,
    silently and with no output. `timeout(1)` is not on macOS, so the bound is
    spelled in portable shell: background the broker, arm a sleeper that kills
    it, and wait. The sleeper\'s output goes to /dev/null so it never holds the
    substitution open.
    """
    call = " ".join(shlex.quote(part) for part in
                    (sys.executable, str(BROKER_SCRIPT), owner, repo))
    bounded = (f"{call} 2>/dev/null & __gh_app_broker=$!; "
               f"{{ sleep {BROKER_TIMEOUT_SECONDS}; kill -9 $__gh_app_broker; }} "
               ">/dev/null 2>&1 & __gh_app_timer=$!; "
               "wait $__gh_app_broker; kill -9 $__gh_app_timer 2>/dev/null")
    return (f'export GH_TOKEN="$({bounded})"; '
            '[ -n "$GH_TOKEN" ] || unset GH_TOKEN; ')


def redact(command):
    """`command` with every shape of secret it could carry blanked out.

    The audit log outlives the session, so it errs towards blanking too much:
    a redacted argument still tells you what ran, a leaked token does not.
    """
    text = INLINE_SECRET.sub(r"\1" + REDACTED + r"\2", command)
    text = SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}={REDACTED}", text)
    text = SECRET_FLAG.sub(lambda match: f"{match.group(1)} {REDACTED}", text)
    for pattern in SECRET_TOKENS:
        text = pattern.sub(REDACTED, text)
    return text


def audit_log_path():
    """Where decisions are recorded: `$GH_APP_AUDIT_LOG`, else the default."""
    return pathlib.Path(os.environ.get("GH_APP_AUDIT_LOG") or DEFAULT_AUDIT_LOG).expanduser()


def audit(action, reason, command, cwd, target):
    """Append one decision to the audit log, never at the cost of the command.

    The log is append-only, so it cannot get the write-and-rename treatment
    `broker.write_secret` gives the files it replaces wholesale. It gets the
    other two halves: `O_NOFOLLOW` so a symlink planted at the log path cannot
    redirect the trail into a file somebody else can read, and `os.fchmod`
    before the first byte so a log that already existed world-readable never
    holds a line of it. A refused open is still just a missing log line — the
    command it describes runs either way.
    """
    entry = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cwd": cwd,
        "repo": f"{target[0]}/{target[1]}" if target else None,
        "action": action,
        "reason": reason,
        "command_redacted": redact(command),
    }
    path = audit_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, AUDIT_DIR_MODE)
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                         AUDIT_FILE_MODE)
        os.fchmod(handle, AUDIT_FILE_MODE)
        with os.fdopen(handle, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry) + "\n")
    except OSError:
        pass
    return entry


def gitconfig_export(command):
    """The prefix that puts a stripped environment back on the Claude gitconfig.

    Subagents and alternate entry points do not always inherit
    `GIT_CONFIG_GLOBAL`, and without it git falls back to the operator's own
    `~/.gitconfig` — personal helper, personal commit identity and all.
    """
    if "GIT_CONFIG_GLOBAL" in os.environ or not may_run_git(command):
        return ""
    rendered = gitconfig.gitconfig_path()
    if not rendered.exists():
        return ""
    return f"export GIT_CONFIG_GLOBAL={shlex.quote(str(rendered))}; "


def decide(data):
    """`(action, command, reason, target)` for one PreToolUse payload.

    `ignore` is not one of the three audited actions: a Bash call that runs
    neither git nor gh is none of this hook's business, and the log is a record
    of identity decisions rather than a transcript of everything Claude runs.
    """
    command = (data.get("tool_input") or {}).get("command") or ""
    tokens = tokenize(command)
    prefix = gitconfig_export(command)
    runs_gh = invokes(command, "gh")
    if not (prefix or runs_gh or invokes(command, "git")):
        return "ignore", command, "no git or gh in the command", None

    target = target_repo(command, data.get("cwd"))

    blocked = blocked_reason(command, tokens)
    if blocked:
        return "block", command, blocked, target

    reasons = ["git keeps the App gitconfig"] if prefix else []
    if runs_gh and not sets_gh_token(command):
        if target is None:
            reasons.append("no GitHub origin here: gh keeps the operator's credentials")
        else:
            prefix += token_export(*target)
            reasons.append("gh carries the App token")

    if not prefix:
        return "pass", command, "; ".join(reasons) or "nothing to change", target
    return "rewrite", prefix + command, "; ".join(reasons), target


def main(argv=None, stdin=None):
    """Read the PreToolUse payload on stdin and write the decision on stdout."""
    try:
        data = json.load(sys.stdin if stdin is None else stdin)
    except (ValueError, OSError):
        return 0
    if not isinstance(data, dict) or data.get("tool_name") != "Bash":
        return 0
    if not broker.config_path().exists():
        return 0

    tool_input = data.get("tool_input") or {}
    action, command, reason, target = decide(data)
    if action == "ignore":
        return 0
    audit(action, reason, tool_input.get("command") or "", data.get("cwd") or "", target)
    if action == "block":
        sys.stderr.write(f"{reason}\n")
        return EXIT_BLOCK
    if action == "rewrite":
        updated = dict(tool_input)
        updated["command"] = command
        json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                          "updatedInput": updated}}, sys.stdout)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
