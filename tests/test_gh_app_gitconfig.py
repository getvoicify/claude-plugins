import json
import os
import pathlib
import shlex
import shutil
import stat
import subprocess
import sys

import pytest

import credential_helper
import gitconfig

GITCONFIG_SCRIPT = pathlib.Path(gitconfig.__file__)
HELPER_SCRIPT = pathlib.Path(credential_helper.__file__)

APP_ID = 111111
BOT_USER_ID = 987654
APP_SLUG = "voicify-adamu"
BOT_NAME = f"{APP_SLUG}[bot]"

PERSONAL_NAME = "Real Person"
PERSONAL_EMAIL = "person@example.com"
PERSONAL_USERNAME = "personal-login"
PERSONAL_PASSWORD = "personal-secret-not-real"

GH_USERNAME = "gh-fallback-login"
GH_PASSWORD = "gh-fallback-secret-not-real"

CREDENTIAL_SECTION = '[credential "https://github.com"]'
URL_SECTION = '[url "https://github.com/"]'


def write_app_config(home, **overrides):
    """The config.json provision.py would have written, with tweaks applied."""
    config = {
        "app_id": APP_ID,
        "app_slug": APP_SLUG,
        "private_key_path": str(home / ".claude" / "github-app" / f"{APP_SLUG}.private-key.pem"),
        "bot_user_id": BOT_USER_ID,
        "bot_name": BOT_NAME,
        "org": "getvoicify",
        "created_at": "2026-01-01T00:00:00Z",
    }
    config.update(overrides)
    path = pathlib.Path(os.environ["GH_APP_CONFIG"])
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {key: value for key, value in config.items() if value is not None}
    path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    return path


def write_personal_gitconfig(home):
    """A stand-in for the operator's own ~/.gitconfig, personal helper and all."""
    helper = home / "personal-helper.sh"
    helper.write_text(
        "#!/bin/sh\n"
        'test "$1" = get || exit 0\n'
        "cat > /dev/null\n"
        f"echo username={PERSONAL_USERNAME}\n"
        f"echo password={PERSONAL_PASSWORD}\n",
        encoding="utf-8",
    )
    helper.chmod(0o700)
    (home / ".gitconfig").write_text(
        "[core]\n"
        "\tautocrlf = input\n"
        "[user]\n"
        f"\tname = {PERSONAL_NAME}\n"
        f"\temail = {PERSONAL_EMAIL}\n"
        '[credential "https://github.com"]\n'
        f"\thelper = !{helper}\n",
        encoding="utf-8",
    )
    return helper


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A throwaway home: fake gh on PATH, an App config, a personal gitconfig."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GH_APP_GITCONFIG", raising=False)
    monkeypatch.setenv("GH_APP_CONFIG", str(tmp_path / ".claude" / "github-app" / "config.json"))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        "#!/bin/sh\n"
        f'cat > "{tmp_path}/gh-stdin.txt"\n'
        "for arg in \"$@\"; do last=$arg; done\n"
        'test "$last" = get || exit 0\n'
        f"echo username={GH_USERNAME}\n"
        f"echo password={GH_PASSWORD}\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o700)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    write_app_config(tmp_path)
    write_personal_gitconfig(tmp_path)
    return tmp_path


def gh_stub(home):
    """The fake `gh` the fixture put on PATH."""
    return home / "bin" / "gh"


def render(capsys, argv=()):
    """Run gitconfig.py and return `(returncode, text, stdout, stderr)`."""
    returncode = gitconfig.main(list(argv))
    captured = capsys.readouterr()
    path = gitconfig.gitconfig_path()
    text = path.read_text(encoding="utf-8") if path.exists() else None
    return returncode, text, captured.out, captured.err


def rendered(capsys, argv=()):
    """The rendered gitconfig, asserting the run succeeded."""
    returncode, text, _out, err = render(capsys, argv)
    assert returncode == 0, err
    return text


def section(text, header):
    """The non-blank lines of one `[section]` block, its header excluded."""
    lines = text.splitlines()
    body = []
    for line in lines[lines.index(header) + 1:]:
        if line.startswith("["):
            break
        if line.strip():
            body.append(line.strip())
    return body


def test_the_include_of_the_operators_gitconfig_comes_before_the_credential_reset(home, capsys):
    text = rendered(capsys)

    assert section(text, "[include]") == [f"path = {home / '.gitconfig'}"]
    assert text.index("[include]") < text.index("[credential]") < text.index(CREDENTIAL_SECTION)


def test_an_unscoped_helper_reset_clears_helpers_the_include_pulled_in(home, capsys):
    text = rendered(capsys)

    assert section(text, "[credential]") == ["helper ="]


def test_the_scoped_helpers_are_the_reset_then_ours_then_ghs(home, capsys):
    text = rendered(capsys)

    assert section(text, CREDENTIAL_SECTION)[:3] == [
        "helper =",
        f"helper = !{sys.executable} {HELPER_SCRIPT}",
        f"helper = !{gh_stub(home)} auth git-credential",
    ]


def test_the_credential_section_asks_git_for_the_repo_path(home, capsys):
    text = rendered(capsys)

    assert "useHttpPath = true" in section(text, CREDENTIAL_SECTION)


def test_ssh_remotes_are_rewritten_without_a_second_push_rule(home, capsys):
    text = rendered(capsys)

    assert section(text, URL_SECTION) == [
        "insteadOf = git@github.com:",
        "insteadOf = ssh://git@github.com/",
    ]
    assert "pushInsteadOf" not in text


def test_the_bot_identity_carries_the_bot_user_id_not_the_app_id(home, capsys):
    text = rendered(capsys)

    assert section(text, "[user]") == [
        f"name = {BOT_NAME}",
        f"email = {BOT_USER_ID}+{APP_SLUG}[bot]@users.noreply.github.com",
    ]
    assert f"{APP_ID}+" not in text


def test_the_default_output_lives_beside_the_app_config_and_is_printed(home, capsys):
    returncode, text, stdout, _err = render(capsys)

    assert returncode == 0
    assert gitconfig.gitconfig_path() == home / ".claude" / "github-app" / "gitconfig"
    assert str(gitconfig.gitconfig_path()) in stdout
    assert text


@pytest.mark.parametrize("bot_user_id", [None, 0, ""])
def test_a_config_that_cannot_name_the_bot_refuses_to_render(home, capsys, bot_user_id):
    write_app_config(home, bot_user_id=bot_user_id)

    returncode, text, stdout, stderr = render(capsys)

    assert returncode != 0
    assert text is None
    assert not gitconfig.gitconfig_path().exists()
    assert stdout == ""
    assert "bot_user_id" in stderr
    assert "Traceback" not in stderr


def test_a_machine_without_gh_renders_the_chain_without_the_fallback(home, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(home / "empty-bin"))
    monkeypatch.setattr(gitconfig, "HOMEBREW_GH", str(home / "nowhere" / "gh"))

    returncode, text, _stdout, stderr = render(capsys)

    assert returncode == 0
    assert section(text, CREDENTIAL_SECTION) == [
        "helper =",
        f"helper = !{sys.executable} {HELPER_SCRIPT}",
        "useHttpPath = true",
    ]
    assert "None" not in text
    assert "gh" in stderr


def mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_the_rendered_gitconfig_is_readable_only_by_its_owner(home, capsys):
    rendered(capsys)
    path = gitconfig.gitconfig_path()

    assert mode_of(path) == 0o600
    assert mode_of(path.parent) == 0o700
    assert not mode_of(path) & (stat.S_IRWXG | stat.S_IRWXO)


def test_rendering_twice_leaves_the_same_bytes(home, capsys):
    first = rendered(capsys)
    second = rendered(capsys)

    assert first == second


def test_the_output_flag_puts_the_file_where_it_says(home, capsys):
    elsewhere = home / "elsewhere" / "gitconfig"

    returncode = gitconfig.main(["--output", str(elsewhere)])
    stdout = capsys.readouterr().out

    assert returncode == 0
    assert str(elsewhere) in stdout
    assert elsewhere.read_text(encoding="utf-8").startswith("[include]")
    assert not gitconfig.gitconfig_path().exists()


def test_the_environment_moves_the_default_location(home, monkeypatch, capsys):
    elsewhere = home / "env-home" / "gitconfig"
    monkeypatch.setenv("GH_APP_GITCONFIG", str(elsewhere))

    text = rendered(capsys)

    assert gitconfig.gitconfig_path() == elsewhere
    assert text.startswith("[include]")


GIT = shutil.which("git")

needs_git = pytest.mark.skipif(GIT is None, reason="real git is not installed")

CREDENTIAL_QUERY = "protocol=https\nhost=github.com\npath=owner/repo.git\n"


def git(args, stdin=None, **env_extra):
    """Run real git with the operator's system config kept out of the way."""
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    env.update(env_extra)
    return subprocess.run([GIT, *args], input=stdin, env=env,
                          capture_output=True, text=True, timeout=60)


def config_values(path, key):
    """What real git reads back for `key`, includes expanded, in file order."""
    result = git(["config", "--file", str(path), "--includes", "--get-all", key])
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def fill(path, home):
    """What `git credential fill` answers when `path` is the global config."""
    return git(["credential", "fill"], stdin=CREDENTIAL_QUERY,
               GIT_CONFIG_GLOBAL=str(path),
               GH_APP_CONFIG=str(home / "no-such-config.json"))


@needs_git
def test_real_git_reads_the_reset_between_the_operators_helper_and_ours(home, capsys):
    rendered(capsys)

    assert config_values(gitconfig.gitconfig_path(), "credential.https://github.com.helper") == [
        f"!{home / 'personal-helper.sh'}",
        "",
        f"!{sys.executable} {HELPER_SCRIPT}",
        f"!{gh_stub(home)} auth git-credential",
    ]


@needs_git
def test_real_git_still_sees_the_operators_own_settings_through_the_include(home, capsys):
    rendered(capsys)

    assert config_values(gitconfig.gitconfig_path(), "core.autocrlf") == ["input"]


@needs_git
def test_the_bot_identity_overrides_the_one_the_include_brought_in(home, capsys):
    rendered(capsys)
    path = gitconfig.gitconfig_path()

    assert git(["config", "--file", str(path), "--includes", "--get", "user.email"]).stdout.strip() == (
        f"{BOT_USER_ID}+{APP_SLUG}[bot]@users.noreply.github.com"
    )
    assert git(["config", "--file", str(path), "--includes", "--get", "user.name"]).stdout.strip() == BOT_NAME


@needs_git
def test_real_git_walks_past_the_operators_helper_to_ours_and_then_to_gh(home, capsys):
    rendered(capsys)

    result = fill(gitconfig.gitconfig_path(), home)

    assert result.returncode == 0, result.stderr
    assert f"username={GH_USERNAME}" in result.stdout
    assert PERSONAL_USERNAME not in result.stdout
    assert PERSONAL_PASSWORD not in result.stdout
    assert "path=owner/repo.git" in (home / "gh-stdin.txt").read_text(encoding="utf-8")
    assert "gh-app credential helper: falling through" in result.stderr, (
        "our helper must run before gh, and stay silent so git falls through"
    )


@needs_git
def test_the_empty_helper_lines_are_what_keep_the_operators_helper_out(home, capsys):
    text = rendered(capsys)
    without_resets = home / "gitconfig-without-resets"
    without_resets.write_text(
        "\n".join(line for line in text.splitlines() if line.strip() != "helper =") + "\n",
        encoding="utf-8",
    )

    result = fill(without_resets, home)

    assert f"username={PERSONAL_USERNAME}" in result.stdout, (
        "without the resets the operator's helper answers first, so they are load-bearing"
    )


@needs_git
def test_an_ssh_remote_resolves_to_https_for_both_fetch_and_push(home, capsys):
    rendered(capsys)
    repo = home / "repo"
    repo.mkdir()
    assert git(["-C", str(repo), "init", "-q", "-b", "main"]).returncode == 0
    assert git(["-C", str(repo), "remote", "add", "origin", "git@github.com:owner/repo.git"]).returncode == 0
    scoped = {"GIT_CONFIG_GLOBAL": str(gitconfig.gitconfig_path())}

    assert config_values(gitconfig.gitconfig_path(), "url.https://github.com/.insteadOf") == [
        "git@github.com:", "ssh://git@github.com/",
    ]
    assert git(["-C", str(repo), "remote", "get-url", "origin"], **scoped).stdout.strip() == (
        "https://github.com/owner/repo.git"
    )
    assert git(["-C", str(repo), "remote", "get-url", "--push", "origin"], **scoped).stdout.strip() == (
        "https://github.com/owner/repo.git"
    )


def app_config(home):
    """The config.json the fixture wrote, parsed."""
    return json.loads(pathlib.Path(os.environ["GH_APP_CONFIG"]).read_text(encoding="utf-8"))


def test_the_helper_can_be_pointed_at_a_copy_outside_the_source_tree(home):
    elsewhere = home / "installed" / "credential_helper.py"

    text = gitconfig.render(app_config(home), gh=None, helper=elsewhere)

    assert f"helper = !{sys.executable} {elsewhere}" in text
    assert str(HELPER_SCRIPT) not in text


def test_the_helper_defaults_to_the_script_beside_this_module(home):
    text = gitconfig.render(app_config(home), gh=None)

    assert f"helper = !{sys.executable} {HELPER_SCRIPT}" in text


SPACED_USERNAME = "x-access-token"
SPACED_PASSWORD = "spaced-helper-secret-not-real"


@pytest.fixture
def spaced(home, monkeypatch):
    """Interpreter, helper and gh moved under directories whose names hold a space.

    Nothing in a normal checkout has a space in it, so the only way to reach
    git's word-splitting of the helper command is to put one there on purpose.
    """
    receipt = home / "helper-argv.json"
    helper_dir = home / "gt dir"
    helper_dir.mkdir()
    helper = helper_dir / "credential_helper.py"
    helper.write_text(
        "import json, sys\n"
        "sys.stdin.read()\n"
        f"json.dump(sys.argv, open({str(receipt)!r}, 'w'))\n"
        "if sys.argv[1:2] == ['get']:\n"
        f"    sys.stdout.write('username={SPACED_USERNAME}\\npassword={SPACED_PASSWORD}\\n')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(gitconfig, "HELPER_SCRIPT", helper)

    interpreter = home / "py dir" / "python3"
    interpreter.parent.mkdir()
    interpreter.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    interpreter.chmod(0o700)
    monkeypatch.setattr(sys, "executable", str(interpreter))

    gh = home / "gh dir" / "gh"
    gh.parent.mkdir()
    shutil.copyfile(gh_stub(home), gh)
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", f"{gh.parent}{os.pathsep}{os.environ['PATH']}")
    return helper, receipt


@needs_git
def test_real_git_runs_our_helper_when_its_path_contains_a_space(spaced, home, capsys):
    _helper, receipt = spaced
    rendered(capsys)

    result = fill(gitconfig.gitconfig_path(), home)

    assert result.returncode == 0, result.stderr
    assert f"password={SPACED_PASSWORD}" in result.stdout, (
        "an unquoted path lets git split the helper command on the space, so it "
        "silently falls through to gh and every git operation runs as the operator"
    )
    assert GH_PASSWORD not in result.stdout
    assert PERSONAL_PASSWORD not in result.stdout
    assert receipt.exists(), "our helper never ran at all"


@needs_git
def test_the_helper_receives_its_whole_path_not_the_half_before_the_space(spaced, home, capsys):
    helper, receipt = spaced
    rendered(capsys)

    fill(gitconfig.gitconfig_path(), home)

    assert json.loads(receipt.read_text(encoding="utf-8")) == [str(helper), "get"]


@needs_git
def test_the_gh_fallback_still_runs_when_its_own_path_contains_a_space(spaced, home, monkeypatch, capsys):
    silent = home / "gt dir" / "silent_helper.py"
    silent.write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
    monkeypatch.setattr(gitconfig, "HELPER_SCRIPT", silent)
    rendered(capsys)

    result = fill(gitconfig.gitconfig_path(), home)

    assert f"password={GH_PASSWORD}" in result.stdout, (
        "the gh fallback is quoted too, or a spaced install path strands git with no helper"
    )
    assert PERSONAL_PASSWORD not in result.stdout


def test_a_path_with_a_space_is_shell_quoted_in_the_rendered_helper_lines(spaced, home, capsys):
    helper, _receipt = spaced
    text = rendered(capsys)

    assert section(text, CREDENTIAL_SECTION)[:3] == [
        "helper =",
        f"helper = !{shlex.quote(sys.executable)} {shlex.quote(str(helper))}",
        f"helper = !{shlex.quote(str(home / 'gh dir' / 'gh'))} auth git-credential",
    ]


def test_paths_without_spaces_are_left_exactly_as_they_were(home, capsys):
    text = rendered(capsys)

    assert f"helper = !{sys.executable} {HELPER_SCRIPT}" in text
    assert "'" not in text


def test_the_script_renders_the_same_file_when_run_standalone(home, capsys):
    in_process = rendered(capsys)
    standalone = home / "standalone" / "gitconfig"

    result = subprocess.run([sys.executable, str(GITCONFIG_SCRIPT), "--output", str(standalone)],
                            env=dict(os.environ), capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert str(standalone) in result.stdout
    assert standalone.read_text(encoding="utf-8") == in_process
