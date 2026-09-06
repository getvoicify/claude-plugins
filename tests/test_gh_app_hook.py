import io
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import time

import pytest

import broker
import gitconfig
import hook

HOOK_SCRIPT = pathlib.Path(hook.__file__)

APP_ID = 111111
APP_SLUG = "voicify-adamu"
BOT_USER_ID = 987654

OWNER = "getvoicify"
REPO = "claude-plugins"

GIT = shutil.which("git")

needs_git = pytest.mark.skipif(GIT is None, reason="real git is not installed")


def app_dir(home):
    return home / ".claude" / "github-app"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A throwaway home holding a provisioned App config and a rendered gitconfig."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GH_TOKEN", raising=False)
    directory = app_dir(tmp_path)
    directory.mkdir(parents=True)
    monkeypatch.setenv("GH_APP_CONFIG", str(directory / "config.json"))
    monkeypatch.setenv("GH_APP_AUDIT_LOG", str(directory / "audit.log"))
    monkeypatch.setenv("GH_APP_GITCONFIG", str(directory / "gitconfig"))
    (directory / "config.json").write_text(
        json.dumps({
            "app_id": APP_ID,
            "app_slug": APP_SLUG,
            "private_key_path": str(directory / f"{APP_SLUG}.private-key.pem"),
            "bot_user_id": BOT_USER_ID,
        }) + "\n",
        encoding="utf-8",
    )
    (directory / "gitconfig").write_text("[user]\n\tname = bot\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(directory / "gitconfig"))
    return tmp_path


def git(args):
    """Run real git, quietly, for building the fixture repos."""
    return subprocess.run([GIT, *args], capture_output=True, text=True, timeout=60)


@pytest.fixture
def repo(home):
    """A git work tree whose origin is a GitHub HTTPS remote."""
    if GIT is None:
        pytest.skip("real git is not installed")
    path = home / "work"
    path.mkdir()
    assert git(["-C", str(path), "init", "-q", "-b", "main"]).returncode == 0
    assert git(["-C", str(path), "remote", "add", "origin",
                f"https://github.com/{OWNER}/{REPO}.git"]).returncode == 0
    (path / "sub").mkdir()
    return path


def payload(command, cwd=None, tool_name="Bash", **extra):
    """The PreToolUse payload Claude Code writes on stdin."""
    tool_input = {"command": command}
    tool_input.update(extra)
    return {"tool_name": tool_name, "cwd": "" if cwd is None else str(cwd),
            "tool_input": tool_input}


def run(capsys, data):
    """Run hook.main on `data` and return `(returncode, stdout, stderr)`."""
    returncode = hook.main([], stdin=io.StringIO(json.dumps(data)))
    captured = capsys.readouterr()
    return returncode, captured.out, captured.err


def passes(capsys, data):
    """Assert the hook left the command alone."""
    returncode, stdout, stderr = run(capsys, data)
    assert returncode == 0, stderr
    assert stdout == ""
    return stderr


def test_a_tool_other_than_bash_is_left_alone(home, capsys):
    returncode, stdout, _stderr = run(capsys, payload("gh pr create", tool_name="Edit"))

    assert returncode == 0
    assert stdout == ""


def test_an_unprovisioned_machine_never_touches_the_command(home, repo, capsys):
    pathlib.Path(os.environ["GH_APP_CONFIG"]).unlink()

    returncode, stdout, stderr = run(capsys, payload("gh pr create", cwd=repo))

    assert returncode == 0, stderr
    assert stdout == ""


def test_a_command_that_touches_neither_git_nor_gh_passes_through(home, repo, capsys):
    passes(capsys, payload("ls -la && echo done", cwd=repo))


def test_an_unreadable_payload_never_breaks_bash(home, capsys):
    returncode = hook.main([], stdin=io.StringIO("not json at all"))
    captured = capsys.readouterr()

    assert returncode == 0
    assert captured.out == ""


BLOCKED = [
    ("git -c credential.helper= push origin main", "credential.helper"),
    ("git -c credential.https://github.com.helper= fetch origin", "credential.helper"),
    ("git clone https://someone:hunter2@github.com/o/r.git", "github.com"),
    ("git push https://ghp_notarealtokenatall@github.com/o/r.git main", "github.com"),
    ('GIT_SSH_COMMAND="ssh -i /tmp/key" git push origin main', "GIT_SSH_COMMAND"),
    ("git remote set-url origin git@github.com:o/r.git", "set-url"),
    ("git remote set-url origin ssh://git@github.com/o/r.git", "set-url"),
    ("GIT_CONFIG_GLOBAL=/tmp/elsewhere git push origin main", "GIT_CONFIG_GLOBAL"),
    ("export GIT_CONFIG_GLOBAL=/tmp/elsewhere; git push origin main", "GIT_CONFIG_GLOBAL"),
    ("GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper "
     "GIT_CONFIG_VALUE_0='!gh auth git-credential' git push", "GIT_CONFIG_COUNT"),
    ("export GIT_CONFIG_COUNT=1; git push origin main", "GIT_CONFIG_COUNT"),
    ("GIT_CONFIG_SYSTEM=/tmp/elsewhere git push origin main", "GIT_CONFIG_SYSTEM"),
    ("GIT_ASKPASS=/tmp/ask git push origin main", "GIT_ASKPASS"),
    ("git config --global credential.helper store", "credential.helper"),
    ("git config credential.helper '!gh auth git-credential'", "credential.helper"),
    ("git config --global --unset credential.helper", "credential.helper"),
    ("git config --global credential.https://github.com.helper osxkeychain",
     "credential.helper"),
]


@pytest.mark.parametrize("command, needle", BLOCKED)
def test_a_deliberate_bypass_is_blocked_with_a_reason(home, repo, capsys, command, needle):
    returncode, stdout, stderr = run(capsys, payload(command, cwd=repo))

    assert returncode == 2
    assert stdout == ""
    assert needle in stderr
    assert "Traceback" not in stderr


@pytest.mark.parametrize("command, needle", BLOCKED)
def test_a_bypass_on_a_line_of_its_own_is_still_blocked(home, repo, capsys, command, needle):
    returncode, stdout, stderr = run(capsys, payload(f"cd sub\n{command}", cwd=repo))

    assert returncode == 2, (
        "a newline reads as plain whitespace, so a whole-command tokenization "
        "sees one long `cd` and every rule keyed on the program looks past it"
    )
    assert stdout == ""
    assert needle in stderr


@pytest.mark.parametrize("command", [
    'git commit -m "fix the credential helper chain"',
    "git config --get credential.helper",
    f"git remote set-url origin https://github.com/{OWNER}/{REPO}.git",
    "git log --oneline -- vendor/github.com/o/r",
    "git status",
    "git config --global user.name bot",
    "git config --global --get credential.helper",
    "git config --get-regexp credential",
    'git commit -m "document GIT_CONFIG_COUNT and GIT_ASKPASS"',
])
def test_a_near_miss_is_not_a_bypass(home, repo, capsys, command):
    returncode, _stdout, stderr = run(capsys, payload(command, cwd=repo))

    assert returncode == 0, stderr


def test_pointing_git_config_global_at_our_own_file_is_not_a_bypass(home, repo, capsys):
    ours = os.environ["GH_APP_GITCONFIG"]

    returncode, _stdout, stderr = run(capsys, payload(f"GIT_CONFIG_GLOBAL={ours} git push", cwd=repo))

    assert returncode == 0, stderr


def decision(capsys, data):
    """The `hookSpecificOutput` the hook printed, asserting it rewrote something."""
    returncode, stdout, stderr = run(capsys, data)
    assert returncode == 0, stderr
    assert stdout, "expected a rewrite on stdout"
    return json.loads(stdout)["hookSpecificOutput"]


def rewritten(capsys, data):
    """The rewritten command string."""
    return decision(capsys, data)["updatedInput"]["command"]


def test_a_gh_command_gets_the_app_token_exported_ahead_of_it(home, repo, capsys):
    command = rewritten(capsys, payload("gh pr create --fill", cwd=repo))

    assert command.startswith('export GH_TOKEN="$(')
    assert f"{sys.executable} {pathlib.Path(broker.__file__)} {OWNER} {REPO} 2>/dev/null" in command
    assert '[ -n "$GH_TOKEN" ] || unset GH_TOKEN; ' in command
    assert command.endswith("gh pr create --fill")


def test_the_token_is_never_written_into_the_command_text(home, repo, capsys, monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("the hook must not mint a token itself")

    monkeypatch.setattr(broker, "token_for_repo", explode)

    command = rewritten(capsys, payload("gh pr list", cwd=repo))

    assert 'GH_TOKEN="$(' in command, "the token must arrive by command substitution"
    assert "ghs_" not in command


def test_the_export_precedes_a_whole_compound_chain(home, repo, capsys):
    command = rewritten(capsys, payload("cd sub && gh pr create", cwd=repo))

    assert command.startswith("export GH_TOKEN=")
    assert command.endswith("cd sub && gh pr create")
    assert not command.startswith("GH_TOKEN=")


@pytest.mark.parametrize("command", [
    'export GH_TOKEN="$(cat token)"; gh pr create',
    "GH_TOKEN=abc gh pr create",
    "export GH_TOKEN=abc; gh pr create",
])
def test_a_command_already_carrying_the_token_is_not_wrapped_twice(
        home, repo, capsys, command):
    passes(capsys, payload(command, cwd=repo))


@pytest.mark.parametrize("command", [
    'gh pr create --body "remember to set GH_TOKEN"',
    "gh pr create -t x   # GH_TOKEN",
    'gh issue comment 1 --body "run export GH_TOKEN=... first"',
    "gh api /repos/o/r --field body=GH_TOKEN=unset",
])
def test_prose_that_merely_names_the_variable_still_gets_the_app_token(
        home, repo, capsys, command):
    assert 'export GH_TOKEN="$(' in rewritten(capsys, payload(command, cwd=repo)), (
        "a mention of the variable is not an assignment, and must not drop gh "
        "back onto the operator's personal credentials"
    )


def test_a_body_mentioning_the_variable_really_reaches_gh_with_the_app_token(
        home, repo, capsys, monkeypatch):
    stub_broker(home, monkeypatch)
    binaries, observed = stub_gh(home)
    command = rewritten(
        capsys, payload('gh pr create --body "remember to set GH_TOKEN"', cwd=repo))

    result = in_a_real_shell(command, repo, binaries)

    assert result.returncode == 0, result.stderr
    assert observed.read_text(encoding="utf-8") == SENTINEL


def test_the_decision_leaves_the_permission_flow_alone(home, repo, capsys):
    output = decision(capsys, payload("gh pr create", cwd=repo))

    assert output["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in output
    assert "permissionDecision" not in json.dumps(output)


def test_the_updated_input_carries_every_other_field_forward(home, repo, capsys):
    data = payload("gh pr create", cwd=repo, description="Open the PR",
                   timeout=120000, run_in_background=False)

    updated = decision(capsys, data)["updatedInput"]

    assert updated["description"] == "Open the PR"
    assert updated["timeout"] == 120000
    assert updated["run_in_background"] is False
    assert set(updated) == set(data["tool_input"])


def test_a_cwd_that_is_not_a_git_repo_passes_through(home, capsys):
    outside = home / "elsewhere"
    outside.mkdir()

    passes(capsys, payload("gh pr create", cwd=outside))


@needs_git
def test_a_repo_without_an_origin_passes_through(home, capsys):
    lonely = home / "lonely"
    lonely.mkdir()
    assert git(["-C", str(lonely), "init", "-q", "-b", "main"]).returncode == 0

    passes(capsys, payload("gh pr create", cwd=lonely))


@needs_git
def test_a_remote_that_is_not_github_passes_through(home, capsys):
    elsewhere = home / "gitlab"
    elsewhere.mkdir()
    assert git(["-C", str(elsewhere), "init", "-q", "-b", "main"]).returncode == 0
    assert git(["-C", str(elsewhere), "remote", "add", "origin",
                "https://gitlab.com/o/r.git"]).returncode == 0

    passes(capsys, payload("gh pr create", cwd=elsewhere))


@needs_git
def test_an_ssh_origin_still_names_the_repo(home, capsys):
    sshed = home / "sshed"
    sshed.mkdir()
    assert git(["-C", str(sshed), "init", "-q", "-b", "main"]).returncode == 0
    assert git(["-C", str(sshed), "remote", "add", "origin",
                f"git@github.com:{OWNER}/{REPO}.git"]).returncode == 0

    assert f" {OWNER} {REPO} " in rewritten(capsys, payload("gh pr create", cwd=sshed))


def test_a_plain_git_command_is_not_given_a_gh_token(home, repo, capsys):
    passes(capsys, payload("git status", cwd=repo))


OTHER_OWNER = "someone-else"
OTHER_REPO = "other-repo"


@pytest.fixture
def other_repo(home):
    """A second work tree, so an explicitly named target can differ from the cwd's."""
    if GIT is None:
        pytest.skip("real git is not installed")
    path = home / "elsewhere"
    path.mkdir()
    assert git(["-C", str(path), "init", "-q", "-b", "main"]).returncode == 0
    assert git(["-C", str(path), "remote", "add", "origin",
                f"https://github.com/{OTHER_OWNER}/{OTHER_REPO}.git"]).returncode == 0
    return path


@pytest.mark.parametrize("command", [
    f"gh pr create --repo {OTHER_OWNER}/{OTHER_REPO}",
    f"gh issue list -R {OTHER_OWNER}/{OTHER_REPO}",
    f"gh pr view --repo={OTHER_OWNER}/{OTHER_REPO}",
    f"gh pr view -R{OTHER_OWNER}/{OTHER_REPO}",
    f"gh pr view --repo https://github.com/{OTHER_OWNER}/{OTHER_REPO}",
])
def test_a_gh_command_that_names_its_repo_gets_that_repos_token(home, repo, capsys, command):
    rewrite = rewritten(capsys, payload(command, cwd=repo))

    assert f" {OTHER_OWNER} {OTHER_REPO} " in rewrite
    assert f" {OWNER} {REPO} " not in rewrite, (
        "the cwd's installation token 404s against the repo the command names"
    )


def test_a_gh_command_that_names_its_repo_is_audited_against_it(home, repo, capsys):
    run(capsys, payload(f"gh pr create --repo {OTHER_OWNER}/{OTHER_REPO}", cwd=repo))

    assert last_audit(home)["repo"] == f"{OTHER_OWNER}/{OTHER_REPO}"


def test_a_git_command_that_names_another_tree_targets_that_tree(
        home, repo, other_repo, capsys):
    run(capsys, payload(f"git -C {other_repo} push origin main", cwd=repo))

    assert last_audit(home)["repo"] == f"{OTHER_OWNER}/{OTHER_REPO}"


def test_a_relative_git_c_is_resolved_against_the_commands_own_cwd(
        home, repo, other_repo, capsys):
    run(capsys, payload("git -C ../elsewhere push origin main", cwd=repo))

    assert last_audit(home)["repo"] == f"{OTHER_OWNER}/{OTHER_REPO}"


def test_gh_alongside_a_named_tree_carries_that_trees_token(
        home, repo, other_repo, capsys):
    rewrite = rewritten(capsys, payload(f"git -C {other_repo} fetch && gh pr create", cwd=repo))

    assert f" {OTHER_OWNER} {OTHER_REPO} " in rewrite
    assert f" {OWNER} {REPO} " not in rewrite


@pytest.mark.parametrize("command", [
    "gh pr create --repo not-a-repo",
    "gh issue list -R",
    "gh pr view --repo https://example.com/o/r",
    "git -C /no/such/tree push && gh pr create",
])
def test_an_unresolvable_named_target_gets_no_token_at_all(home, repo, capsys, command):
    returncode, stdout, stderr = run(capsys, payload(command, cwd=repo))

    assert returncode == 0, stderr
    assert "GH_TOKEN" not in stdout, (
        "no token falls back to the operator's credentials; the wrong token just fails"
    )
    assert last_audit(home)["repo"] is None


@pytest.mark.parametrize("command", [
    'gh pr comment --body "pass -R owner/repo to target another repo"',
    "git diff -C50 --stat",
    'git commit -m "use git -C elsewhere to run it over there"',
])
def test_a_flag_named_in_prose_does_not_repoint_the_target(home, repo, capsys, command):
    run(capsys, payload(command, cwd=repo))

    assert last_audit(home)["repo"] == f"{OWNER}/{REPO}"


SENTINEL = "app-token-sentinel-not-real"


def stub_broker(home, monkeypatch, output=SENTINEL):
    """Stand in for broker.py, printing `output` instead of minting a token."""
    script = home / "stub_broker.py"
    script.write_text(
        "import sys\n"
        f"sys.stdout.write({output!r})\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(hook, "BROKER_SCRIPT", script)
    return script


def stub_gh(home):
    """A `gh` on PATH that records the GH_TOKEN it was handed."""
    observed = home / "gh-token-seen.txt"
    binaries = home / "stub-bin"
    binaries.mkdir(exist_ok=True)
    executable = binaries / "gh"
    executable.write_text(
        "#!/bin/sh\n"
        f'printf %s "${{GH_TOKEN-<unset>}}" > "{observed}"\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    return binaries, observed


def in_a_real_shell(command, cwd, binaries):
    """Run `command` through /bin/sh the way Bash would."""
    env = dict(os.environ, PATH=f"{binaries}{os.pathsep}{os.environ['PATH']}")
    return subprocess.run(["/bin/sh", "-c", command], cwd=str(cwd), env=env,
                          capture_output=True, text=True, timeout=60)


def test_a_real_shell_hands_the_token_to_gh_past_a_cd(home, repo, capsys, monkeypatch):
    stub_broker(home, monkeypatch)
    binaries, observed = stub_gh(home)
    command = rewritten(capsys, payload("cd sub && gh pr create", cwd=repo))

    result = in_a_real_shell(command, repo, binaries)

    assert result.returncode == 0, result.stderr
    assert observed.read_text(encoding="utf-8") == SENTINEL


def test_a_bare_assignment_prefix_would_have_lost_the_token(home, repo, capsys, monkeypatch):
    stub_broker(home, monkeypatch)
    binaries, observed = stub_gh(home)

    result = in_a_real_shell(f"GH_TOKEN={SENTINEL} cd sub && gh pr create", repo, binaries)

    assert result.returncode == 0, result.stderr
    assert observed.read_text(encoding="utf-8") == "<unset>", (
        "a bare VAR=value prefix binds only to `cd`, which is why the hook exports"
    )


def test_a_broker_that_prints_nothing_leaves_gh_on_the_operators_credentials(
        home, repo, capsys, monkeypatch):
    stub_broker(home, monkeypatch, output="")
    binaries, observed = stub_gh(home)
    command = rewritten(capsys, payload("gh pr create", cwd=repo))

    result = in_a_real_shell(command, repo, binaries)

    assert result.returncode == 0, result.stderr
    assert observed.read_text(encoding="utf-8") == "<unset>"


def test_a_broker_that_fails_noisily_keeps_its_stderr_out_of_the_token(
        home, repo, capsys, monkeypatch):
    script = stub_broker(home, monkeypatch)
    script.write_text(
        "import sys\n"
        "sys.stderr.write('broker exploded\\n')\n"
        "raise SystemExit(3)\n",
        encoding="utf-8",
    )
    binaries, observed = stub_gh(home)
    command = rewritten(capsys, payload("gh pr create", cwd=repo))

    result = in_a_real_shell(command, repo, binaries)

    assert observed.read_text(encoding="utf-8") == "<unset>"
    assert "broker exploded" not in result.stderr


def audit_lines(home):
    """Every decision recorded so far, newest last."""
    path = pathlib.Path(os.environ["GH_APP_AUDIT_LOG"])
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def last_audit(home):
    lines = audit_lines(home)
    assert lines, "the hook recorded no decision"
    return lines[-1]


def test_every_decision_lands_on_its_own_line(home, repo, capsys):
    run(capsys, payload("gh pr create", cwd=repo))
    run(capsys, payload("git status", cwd=repo))
    run(capsys, payload("git -c credential.helper= push", cwd=repo))

    assert [entry["action"] for entry in audit_lines(home)] == ["rewrite", "pass", "block"]


def test_an_audit_entry_says_when_where_and_why(home, repo, capsys):
    run(capsys, payload("gh pr create", cwd=repo))

    entry = last_audit(home)

    assert set(entry) == {"timestamp", "cwd", "repo", "action", "reason", "command_redacted"}
    assert broker.parse_expires_at(entry["timestamp"]) > 0
    assert entry["cwd"] == str(repo)
    assert entry["repo"] == f"{OWNER}/{REPO}"
    assert entry["reason"]
    assert entry["command_redacted"] == "gh pr create"


def test_the_audit_log_is_readable_only_by_its_owner(home, repo, capsys):
    run(capsys, payload("gh pr create", cwd=repo))
    path = pathlib.Path(os.environ["GH_APP_AUDIT_LOG"])

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not stat.S_IMODE(path.stat().st_mode) & (stat.S_IRWXG | stat.S_IRWXO)


def test_a_symlink_planted_at_the_audit_log_never_receives_a_decision(home, repo, capsys):
    target = home / "planted.log"
    target.write_text("", encoding="utf-8")
    pathlib.Path(os.environ["GH_APP_AUDIT_LOG"]).symlink_to(target)

    command = rewritten(capsys, payload("gh pr create", cwd=repo))

    assert command.endswith("gh pr create"), "a refused log must never break the command"
    assert target.read_text(encoding="utf-8") == "", (
        "a symlink planted at the log path must not redirect the audit trail"
    )


# Composed at runtime rather than written out: a bare 40-hex run is a classic PAT shape and
# "v1." + 40 hex is GitHub's legacy App installation-token shape, so either spelled literally
# here trips GitHub push protection and blocks every push of this file. Keep them composed.
_FORTY_HEX = ("0123456789abcdef" * 3)[:40]
CLASSIC_PAT_SHAPED = _FORTY_HEX
LEGACY_INSTALLATION_TOKEN_SHAPED = "v1." + _FORTY_HEX


SECRETS = [
    ('gh api -H "Authorization: token ghp_deadbeefdeadbeef0123456789"',
     "ghp_deadbeefdeadbeef0123456789"),
    ("gh auth login --with-token github_pat_11ABCDEFG0notarealsecret",
     "github_pat_11ABCDEFG0notarealsecret"),
    ("git push https://ghs_liveinstallationtoken123@github.com/o/r.git",
     "ghs_liveinstallationtoken123"),
    ("gh api /user --field password=hunter2correct", "hunter2correct"),
    ("gh api /user --field token=sneakyvalue123", "sneakyvalue123"),
]


@pytest.mark.parametrize("command, secret", SECRETS)
def test_a_secret_never_reaches_the_audit_log(home, repo, capsys, command, secret):
    run(capsys, payload(command, cwd=repo))

    recorded = last_audit(home)["command_redacted"]

    assert secret not in recorded
    assert secret not in pathlib.Path(os.environ["GH_APP_AUDIT_LOG"]).read_text(encoding="utf-8")
    assert "redacted" in recorded


@pytest.mark.parametrize("command, recorded", [
    ("gh api /user --field token=sneakyvalue123",
     "gh api /user --field token=<redacted>"),
    ("gh api /user --field password=hunter2correct",
     "gh api /user --field password=<redacted>"),
    ("git push https://ghs_liveinstallationtoken123@github.com/o/r.git main",
     "git push https://<redacted>@github.com/o/r.git main"),
    ("gh auth login --with-token github_pat_11ABCDEFG0notarealsecret",
     "gh auth login --with-token <redacted>"),
    (f'gh api -H "Authorization: token {CLASSIC_PAT_SHAPED}"',
     'gh api -H "Authorization: token <redacted>"'),
    (f'gh api -H "Authorization: token {LEGACY_INSTALLATION_TOKEN_SHAPED}"',
     'gh api -H "Authorization: token <redacted>"'),
    ('PASSWORD="hunter2correct" gh api /user',
     "PASSWORD=<redacted> gh api /user"),
    ("gh api /user --password hunter2correct",
     "gh api /user --password <redacted>"),
    ("gh auth login --token sneakyvalue123",
     "gh auth login --token <redacted>"),
])
def test_redaction_keeps_enough_of_the_command_to_audit_it(
        home, repo, capsys, command, recorded):
    run(capsys, payload(command, cwd=repo))

    assert last_audit(home)["command_redacted"] == recorded, (
        "the audit entry has to blank the secret and keep everything around it"
    )


def test_a_log_it_cannot_write_never_breaks_bash(home, repo, capsys, monkeypatch):
    monkeypatch.setenv("GH_APP_AUDIT_LOG", str(home / "config.json" / "audit.log"))
    (home / "config.json").write_text("not a directory", encoding="utf-8")

    command = rewritten(capsys, payload("gh pr create", cwd=repo))

    assert command.startswith("export GH_TOKEN=")


def test_a_git_command_in_a_stripped_environment_gets_the_gitconfig_back(
        home, repo, capsys, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)

    command = rewritten(capsys, payload("git push origin main", cwd=repo))

    assert command == f"export GIT_CONFIG_GLOBAL={os.environ['GH_APP_GITCONFIG']}; git push origin main"


def test_an_environment_that_already_has_the_gitconfig_is_left_alone(home, repo, capsys):
    assert os.environ["GIT_CONFIG_GLOBAL"]

    passes(capsys, payload("git push origin main", cwd=repo))


def test_nothing_is_self_healed_before_the_gitconfig_is_rendered(
        home, repo, capsys, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    pathlib.Path(os.environ["GH_APP_GITCONFIG"]).unlink()

    passes(capsys, payload("git push origin main", cwd=repo))


def test_a_command_needing_both_fixes_gets_the_gitconfig_first(home, repo, capsys, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)

    command = rewritten(capsys, payload("git fetch && gh pr create", cwd=repo))

    assert command.startswith(f"export GIT_CONFIG_GLOBAL={os.environ['GH_APP_GITCONFIG']}; ")
    assert 'export GH_TOKEN="$(' in command
    assert command.endswith("git fetch && gh pr create")


def test_a_command_touching_only_gh_is_given_the_gitconfig_too(home, repo, capsys, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)

    command = rewritten(capsys, payload("gh pr create", cwd=repo))

    assert command.startswith(f"export GIT_CONFIG_GLOBAL={os.environ['GH_APP_GITCONFIG']}; "), (
        "gh drives git of its own, so it needs the config path as much as git does"
    )


@needs_git
def test_a_commit_gh_makes_of_its_own_carries_the_bot_identity(
        home, repo, capsys, monkeypatch):
    pathlib.Path(os.environ["GH_APP_GITCONFIG"]).write_text(
        "[user]\n\tname = the-app[bot]\n"
        f"\temail = {BOT_USER_ID}+the-app[bot]@users.noreply.github.com\n",
        encoding="utf-8")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    stub_broker(home, monkeypatch)
    binaries = home / "stub-bin"
    binaries.mkdir(exist_ok=True)
    executable = binaries / "gh"
    executable.write_text(
        "#!/bin/sh\n"
        f'exec "{GIT}" -C "{repo}" commit --allow-empty -q -m "merged by gh"\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    command = rewritten(capsys, payload("gh pr merge --squash", cwd=repo))

    result = in_a_real_shell(command, repo, binaries)

    assert result.returncode == 0, result.stderr
    author = git(["-C", str(repo), "log", "-1", "--format=%an <%ae>"]).stdout.strip()
    assert author == f"the-app[bot] <{BOT_USER_ID}+the-app[bot]@users.noreply.github.com>", (
        "gh runs git itself for pr checkout, repo clone and pr merge; without the "
        "config path those commits carry the operator's personal identity"
    )


@needs_git
def test_the_self_healed_command_really_reaches_git_with_our_config(
        home, repo, capsys, monkeypatch):
    pathlib.Path(os.environ["GH_APP_GITCONFIG"]).write_text(
        "[user]\n\tname = the-app[bot]\n", encoding="utf-8")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    command = rewritten(capsys, payload("git config --get user.name", cwd=repo))

    result = in_a_real_shell(command, repo, home / "stub-bin-empty")

    assert result.stdout.strip() == "the-app[bot]"


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO_ROOT / "gh-app"
PLUGIN_JSON = PLUGIN_ROOT / ".claude-plugin" / "plugin.json"
HOOKS_JSON = PLUGIN_ROOT / "hooks" / "hooks.json"


def manifest(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_the_plugin_manifest_names_the_plugin_after_its_directory():
    plugin = manifest(PLUGIN_JSON)

    assert plugin["name"] == "gh-app"
    assert plugin["description"].strip()
    assert plugin["version"]


def test_the_hook_is_registered_for_every_bash_call():
    entries = manifest(HOOKS_JSON)["hooks"]["PreToolUse"]

    assert [entry["matcher"] for entry in entries] == ["Bash"]
    commands = [step["command"] for step in entries[0]["hooks"]]
    assert [step["type"] for step in entries[0]["hooks"]] == ["command"]
    assert len(commands) == 1
    assert "${CLAUDE_PLUGIN_ROOT}" in commands[0]
    assert "scripts/hook.py" in commands[0]


def test_the_registered_command_points_at_a_script_that_exists():
    command = manifest(HOOKS_JSON)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    resolved = command.replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN_ROOT)).replace('"', "")

    assert pathlib.Path(resolved.split()[-1]) == HOOK_SCRIPT
    assert HOOK_SCRIPT.exists()


def test_the_marketplace_lists_both_plugins():
    plugins = manifest(REPO_ROOT / ".claude-plugin" / "marketplace.json")["plugins"]

    assert [plugin["name"] for plugin in plugins] == ["epic", "gh-app"], (
        "the catalog ships both plugins; gh-app is registered alongside epic"
    )


def test_every_marketplace_source_resolves_to_a_plugin_on_disk():
    plugins = manifest(REPO_ROOT / ".claude-plugin" / "marketplace.json")["plugins"]

    for plugin in plugins:
        source = plugin["source"]
        assert source.startswith("./"), (
            f"{plugin['name']}: `source` must be a `./`-prefixed repo-relative path, "
            f"got {source!r}"
        )
        directory = (REPO_ROOT / source).resolve()
        assert directory.is_dir(), f"{plugin['name']}: {source} is not a directory"
        assert (directory / ".claude-plugin" / "plugin.json").is_file(), (
            f"{plugin['name']}: {source} carries no .claude-plugin/plugin.json"
        )
        assert manifest(directory / ".claude-plugin" / "plugin.json")["name"] == plugin["name"], (
            f"{plugin['name']}: the catalog entry and {source}'s plugin manifest "
            "must agree on the plugin name"
        )


def test_the_hook_decides_the_same_way_when_run_as_its_own_process(home, repo, capsys):
    data = payload("gh pr create", cwd=repo)
    in_process = rewritten(capsys, data)

    result = subprocess.run([sys.executable, str(HOOK_SCRIPT)], input=json.dumps(data),
                            env=dict(os.environ), capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["command"] == in_process


def test_a_blocked_command_exits_two_when_run_as_its_own_process(home, repo, capsys):
    data = payload("git -c credential.helper= push", cwd=repo)

    result = subprocess.run([sys.executable, str(HOOK_SCRIPT)], input=json.dumps(data),
                            env=dict(os.environ), capture_output=True, text=True, timeout=60)

    assert result.returncode == 2
    assert result.stdout == ""
    assert "credential.helper" in result.stderr


@pytest.mark.parametrize("command", [
    "cd sub; gh pr create",
    "gh pr list | head -5",
    "(cd sub && gh pr create)",
    "gh pr view || gh pr create",
    "cd sub\ngh pr create",
    "set -e\ncd sub\ngh pr create --fill",
])
def test_gh_is_found_however_the_command_is_strung_together(home, repo, capsys, command):
    assert rewritten(capsys, payload(command, cwd=repo)).endswith(command)


HEREDOC = (
    'gh pr comment --body "$(cat <<\'EOF\'\n'
    "git remote set-url origin git@github.com:o/r.git\n"
    "EOF\n"
    ')"'
)


BARE_HEREDOC = (
    "cat <<'EOF' > notes.md\n"
    "git config --global credential.helper store\n"
    "git remote set-url origin git@github.com:o/r.git\n"
    "EOF\n"
    "git status\n"
)

MULTILINE_MESSAGE = (
    'git commit -m "why the helper is pinned\n'
    "git config --global credential.helper store would undo it\n"
    '"'
)


def test_a_bypass_quoted_inside_a_body_is_prose_not_a_command(home, repo, capsys):
    command = rewritten(capsys, payload(HEREDOC, cwd=repo))

    assert command.endswith(HEREDOC), "a quoted body is text, so it must not be blocked"


@pytest.mark.parametrize("command", [BARE_HEREDOC, MULTILINE_MESSAGE])
def test_a_body_that_only_writes_about_a_bypass_is_still_prose(home, repo, capsys, command):
    returncode, _stdout, stderr = run(capsys, payload(command, cwd=repo))

    assert returncode == 0, (
        "checking line by line must not start reading heredoc bodies and "
        f"multi-line messages as commands: {stderr}"
    )


def test_bash_commands_that_are_none_of_our_business_are_not_logged(home, repo, capsys):
    run(capsys, payload("ls -la ~/Documents && cat secrets.txt", cwd=repo))

    assert audit_lines(home) == [], (
        "the log is about git and gh identity, not a transcript of every Bash call"
    )


def stub_git(home):
    """A `git` on PATH that records the GIT_CONFIG_GLOBAL it was handed."""
    observed = home / "git-config-seen.txt"
    binaries = home / "stub-bin"
    binaries.mkdir(exist_ok=True)
    executable = binaries / "git"
    executable.write_text(
        "#!/bin/sh\n"
        f'printf %s "${{GIT_CONFIG_GLOBAL-<unset>}}" > "{observed}"\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    return binaries, observed


WRAPPED = [
    'bash -c "git push"',
    "sh -c 'gh pr create'",
    'eval "git push"',
    "`git push`",
    "xargs git push",
    "./deploy.sh",
    "npm run deploy",
    "make push",
]


@pytest.mark.parametrize("command", WRAPPED)
def test_a_command_that_may_reach_git_gets_the_gitconfig_back(
        home, repo, capsys, monkeypatch, command):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)

    rewrite = rewritten(capsys, payload(command, cwd=repo))

    assert rewrite.startswith(f"export GIT_CONFIG_GLOBAL={os.environ['GH_APP_GITCONFIG']}; ")
    assert rewrite.endswith(command)


@needs_git
def test_a_shell_wrapper_really_reaches_git_with_our_config(home, repo, capsys, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    binaries, observed = stub_git(home)
    command = rewritten(capsys, payload('sh -c "git push origin main"', cwd=repo))

    result = in_a_real_shell(command, repo, binaries)

    assert result.returncode == 0, result.stderr
    assert observed.read_text(encoding="utf-8") == os.environ["GH_APP_GITCONFIG"]


@pytest.mark.parametrize("command", [
    'bash -c "gh pr create"',
    "sh -c 'gh pr create'",
    'eval "gh pr create"',
    "`gh pr create`",
])
def test_gh_reached_through_a_wrapper_still_carries_the_app_token(
        home, repo, capsys, command):
    assert 'export GH_TOKEN="$(' in rewritten(capsys, payload(command, cwd=repo))


def test_a_wrapped_gh_really_receives_the_token_in_a_real_shell(
        home, repo, capsys, monkeypatch):
    stub_broker(home, monkeypatch)
    binaries, observed = stub_gh(home)
    command = rewritten(capsys, payload("sh -c 'gh pr create'", cwd=repo))

    result = in_a_real_shell(command, repo, binaries)

    assert result.returncode == 0, result.stderr
    assert observed.read_text(encoding="utf-8") == SENTINEL


@pytest.mark.parametrize("command", ["npm run deploy", "./deploy.sh", "make push"])
def test_an_unrecognised_command_is_not_handed_the_token(
        home, repo, capsys, monkeypatch, command):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)

    rewrite = rewritten(capsys, payload(command, cwd=repo))

    assert "GH_TOKEN" not in rewrite, (
        "the token is only for gh; exporting it into arbitrary programs is needless exposure"
    )


@pytest.mark.parametrize("command", ["npm run deploy", "./deploy.sh", "make push"])
def test_an_unrecognised_command_is_never_blocked(home, repo, capsys, monkeypatch, command):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)

    returncode, _stdout, stderr = run(capsys, payload(command, cwd=repo))

    assert returncode == 0, stderr


@pytest.mark.parametrize("command", [
    "ls -la && echo done",
    "cat README.md",
    "grep -rn TODO . | head -20",
    "mkdir -p build && cp a b",
])
def test_a_plainly_harmless_command_is_still_none_of_our_business(
        home, repo, capsys, monkeypatch, command):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)

    passes(capsys, payload(command, cwd=repo))

    assert audit_lines(home) == []


def test_writing_a_credential_helper_says_what_to_do_instead(home, repo, capsys):
    returncode, _stdout, stderr = run(
        capsys, payload("git config --global credential.helper store", cwd=repo))

    assert returncode == 2
    assert "GIT_CONFIG_GLOBAL" in stderr, "the operator needs to know which file this writes"
    assert str(gitconfig.gitconfig_path()) in stderr


def test_a_broker_that_hangs_never_hangs_the_operators_command(
        home, repo, capsys, monkeypatch):
    monkeypatch.setattr(hook, "BROKER_TIMEOUT_SECONDS", 2, raising=False)
    script = stub_broker(home, monkeypatch)
    script.write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
    binaries, observed = stub_gh(home)
    command = rewritten(capsys, payload("gh pr create", cwd=repo))

    started = time.monotonic()
    result = subprocess.run(
        ["/bin/sh", "-c", command], cwd=str(repo),
        env=dict(os.environ, PATH=f"{binaries}{os.pathsep}{os.environ['PATH']}"),
        capture_output=True, text=True, timeout=30)
    elapsed = time.monotonic() - started

    assert result.returncode == 0, result.stderr
    assert elapsed < 20, "a blackholed api.github.com must not hang the command forever"
    assert observed.read_text(encoding="utf-8") == "<unset>", (
        "no token in time means fall back, not wait"
    )
