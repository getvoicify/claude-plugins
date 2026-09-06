import http.server
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import threading

import pytest

import install

SOURCE_DIR = pathlib.Path(install.__file__).resolve().parent

APP_SLUG = "voicify-adamu"
BOT_USER_ID = 987654
STUB_TOKEN = "ghs_from_the_installed_copy"


def write_app_config(path, key_path):
    """The config.json provision.py would have left behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "app_id": "111111",
        "app_slug": APP_SLUG,
        "private_key_path": str(key_path),
        "bot_user_id": BOT_USER_ID,
        "bot_name": f"{APP_SLUG}[bot]",
        "org": "getvoicify",
        "created_at": "2026-01-01T00:00:00Z",
    }, indent=2) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def rsa_key(tmp_path):
    """A throwaway private key, so no test ever reads the live one."""
    private = tmp_path / "app-key.pem"
    subprocess.run(["openssl", "genrsa", "-out", str(private), "2048"],
                   check=True, capture_output=True)
    return private


@pytest.fixture
def home(tmp_path, monkeypatch, rsa_key):
    """A throwaway home with every override set, so nothing can reach the real one."""
    app_home = tmp_path / "github-app"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GH_APP_HOME", str(app_home))
    monkeypatch.setenv("GH_APP_CONFIG", str(app_home / "config.json"))
    monkeypatch.setenv("GH_APP_CACHE_DIR", str(app_home / "cache"))
    monkeypatch.delenv("GH_APP_GITCONFIG", raising=False)
    write_app_config(app_home / "config.json", rsa_key)
    (tmp_path / ".gitconfig").write_text("[core]\n\tautocrlf = input\n", encoding="utf-8")
    return tmp_path


def run(capsys, argv=()):
    """Run install.main and return `(returncode, stdout, stderr)`."""
    returncode = install.main(list(argv))
    captured = capsys.readouterr()
    return returncode, captured.out, captured.err


def installed(capsys, argv=()):
    """Install, asserting it succeeded, and hand back the scripts directory."""
    returncode, _out, err = run(capsys, argv)
    assert returncode == 0, err
    return install.scripts_dir()


def mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_it_copies_the_four_scripts_the_helper_chain_needs(home, capsys):
    scripts = installed(capsys)

    assert sorted(path.name for path in scripts.glob("*.py")) == [
        "broker.py", "credential_helper.py", "gitconfig.py", "hook.py",
    ]


def test_the_installed_scripts_are_byte_identical_to_the_source(home, capsys):
    scripts = installed(capsys)

    for name in install.INSTALLED_SCRIPTS:
        assert (scripts / name).read_bytes() == (SOURCE_DIR / name).read_bytes()


def test_the_install_directory_is_private_and_its_scripts_executable(home, capsys):
    scripts = installed(capsys)

    assert mode_of(scripts) == 0o700
    assert mode_of(install.app_home()) == 0o700
    for name in install.INSTALLED_SCRIPTS:
        assert mode_of(scripts / name) == 0o755


def test_it_installs_outside_the_source_tree_entirely(home, capsys):
    scripts = installed(capsys)

    assert SOURCE_DIR not in scripts.parents
    assert scripts != SOURCE_DIR


def provenance(scripts):
    return json.loads((scripts / install.PROVENANCE_NAME).read_text(encoding="utf-8"))


def test_it_records_where_the_scripts_came_from(home, capsys):
    record = provenance(installed(capsys))

    assert record["source_path"] == str(SOURCE_DIR)
    assert record["files"] == list(install.INSTALLED_SCRIPTS)
    assert record["installed_at"].endswith("Z")


def test_the_recorded_commit_is_the_head_of_the_source_repo(home, capsys):
    head = subprocess.run(["git", "-C", str(SOURCE_DIR), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()

    assert provenance(installed(capsys))["source_commit"] == head


def test_a_source_tree_outside_a_repo_records_no_commit_rather_than_failing(tmp_path):
    loose = tmp_path / "loose"
    loose.mkdir()

    assert install.source_commit(loose) is None


def helper_lines(text):
    return [line.strip() for line in text.splitlines() if line.strip().startswith("helper = !")]


def test_the_rendered_gitconfig_points_at_the_installed_helper(home, capsys):
    scripts = installed(capsys)
    text = install.gitconfig_path().read_text(encoding="utf-8")

    assert str(scripts / "credential_helper.py") in text


def test_the_rendered_gitconfig_never_names_the_source_tree(home, capsys):
    installed(capsys)
    text = install.gitconfig_path().read_text(encoding="utf-8")

    assert str(SOURCE_DIR) not in text, (
        "a worktree or plugin-cache path disappears, and git then falls "
        "silently through to the operator's own credentials"
    )
    assert "worktrees" not in text
    assert str(SOURCE_DIR / "credential_helper.py") not in text


def test_the_rendered_gitconfig_is_readable_only_by_its_owner(home, capsys):
    installed(capsys)

    assert mode_of(install.gitconfig_path()) == 0o600


def test_running_it_twice_leaves_the_same_scripts_and_gitconfig(home, capsys):
    scripts = installed(capsys)
    before = {name: (scripts / name).read_bytes() for name in install.INSTALLED_SCRIPTS}
    gitconfig_before = install.gitconfig_path().read_text(encoding="utf-8")

    returncode, _out, err = run(capsys)

    assert returncode == 0, err
    assert {name: (scripts / name).read_bytes() for name in install.INSTALLED_SCRIPTS} == before
    assert install.gitconfig_path().read_text(encoding="utf-8") == gitconfig_before


def test_it_refuses_to_clobber_a_changed_installed_script_without_force(home, capsys):
    scripts = installed(capsys)
    edited = scripts / "broker.py"
    edited.write_text("# hand-edited\n", encoding="utf-8")

    returncode, stdout, stderr = run(capsys)

    assert returncode != 0
    assert edited.read_text(encoding="utf-8") == "# hand-edited\n"
    assert "--force" in stderr
    assert "broker.py" in stderr
    assert "Traceback" not in stderr
    assert stdout == ""


def test_force_overwrites_a_changed_installed_script(home, capsys):
    scripts = installed(capsys)
    (scripts / "broker.py").write_text("# hand-edited\n", encoding="utf-8")

    returncode, _out, err = run(capsys, ["--force"])

    assert returncode == 0, err
    assert (scripts / "broker.py").read_bytes() == (SOURCE_DIR / "broker.py").read_bytes()


def test_it_never_touches_the_private_key_the_config_or_the_cache(home, capsys, rsa_key):
    config = pathlib.Path(os.environ["GH_APP_CONFIG"])
    cache = pathlib.Path(os.environ["GH_APP_CACHE_DIR"])
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "getvoicify__claude-plugins.json").write_text("{}", encoding="utf-8")
    before = (rsa_key.read_bytes(), config.read_bytes(), (cache / "getvoicify__claude-plugins.json").read_bytes())

    installed(capsys)

    assert (rsa_key.read_bytes(), config.read_bytes(),
            (cache / "getvoicify__claude-plugins.json").read_bytes()) == before


def test_it_leaves_an_existing_settings_json_exactly_as_it_found_it(home, capsys):
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text('{"model": "opus"}\n', encoding="utf-8")

    installed(capsys)

    assert settings.read_text(encoding="utf-8") == '{"model": "opus"}\n'


def test_it_does_not_create_a_settings_json_that_was_not_there(home, capsys):
    installed(capsys)

    assert not (home / ".claude" / "settings.json").exists()


def test_it_prints_the_settings_the_operator_would_add_without_writing_them(home, capsys):
    scripts = installed(capsys)
    _returncode, stdout, _err = run(capsys)
    snippet = stdout[stdout.index("{"):stdout.rindex("}") + 1]

    parsed = json.loads(snippet)
    assert parsed["env"]["GIT_CONFIG_GLOBAL"] == str(install.gitconfig_path())
    assert str(scripts / "hook.py") in json.dumps(parsed["hooks"])


def test_it_prints_both_paths_it_wrote(home, capsys):
    _returncode, stdout, _err = run(capsys)

    assert str(install.scripts_dir()) in stdout
    assert str(install.gitconfig_path()) in stdout


def test_the_home_is_overridable_by_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_APP_HOME", str(tmp_path / "elsewhere"))

    assert install.app_home() == tmp_path / "elsewhere"
    assert install.scripts_dir() == tmp_path / "elsewhere" / "scripts"


def test_the_default_home_is_the_stable_one_under_claude(monkeypatch):
    monkeypatch.delenv("GH_APP_HOME", raising=False)

    assert install.app_home() == pathlib.Path.home() / ".claude" / "github-app"


class _StubHandler(http.server.BaseHTTPRequestHandler):
    """The two App endpoints the credential helper walks through."""

    def do_GET(self):
        self._reply(200, {"id": 42})

    def do_POST(self):
        self._reply(201, {"token": STUB_TOKEN, "expires_at": "2099-01-01T00:00:00Z"})

    def _reply(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def stub_api():
    """A loopback stand-in for api.github.com."""
    server = http.server.HTTPServer(("127.0.0.1", 0), _StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def ask_for_credentials(helper, env):
    """Run `helper get` the way git would, and return the completed process."""
    return subprocess.run(
        [str(helper), "get"],
        input="protocol=https\nhost=github.com\npath=getvoicify/claude-plugins.git\n\n",
        capture_output=True, text=True, timeout=60, env=env,
    )


def test_the_installed_credential_helper_imports_its_installed_sibling(home, capsys, stub_api):
    scripts = installed(capsys)

    result = ask_for_credentials(scripts / "credential_helper.py", dict(os.environ, GH_APP_API_ROOT=stub_api))

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"username=x-access-token\npassword={STUB_TOKEN}\n", result.stderr


def test_the_installed_helper_outlives_the_source_tree_it_was_copied_from(tmp_path, monkeypatch, rsa_key, stub_api):
    doomed = tmp_path / "worktree" / "scripts"
    doomed.parent.mkdir(parents=True)
    shutil.copytree(SOURCE_DIR, doomed, ignore=shutil.ignore_patterns("__pycache__"))
    app_home = tmp_path / "github-app"
    write_app_config(app_home / "config.json", rsa_key)
    env = dict(os.environ,
               HOME=str(tmp_path),
               GH_APP_HOME=str(app_home),
               GH_APP_CONFIG=str(app_home / "config.json"),
               GH_APP_CACHE_DIR=str(app_home / "cache"),
               GH_APP_API_ROOT=stub_api)
    env.pop("GH_APP_GITCONFIG", None)

    assert subprocess.run([sys.executable, str(doomed / "install.py")],
                          capture_output=True, text=True, timeout=60, env=env).returncode == 0
    shutil.rmtree(doomed.parent)

    result = ask_for_credentials(app_home / "scripts" / "credential_helper.py", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"username=x-access-token\npassword={STUB_TOKEN}\n", result.stderr
    assert str(doomed) not in (app_home / "gitconfig").read_text(encoding="utf-8")


def test_the_install_script_is_executable_with_a_python_shebang():
    script = SOURCE_DIR / "install.py"

    assert os.access(script, os.X_OK)
    assert script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")


@pytest.fixture
def orphaned(tmp_path, rsa_key):
    """An install whose source tree is gone, the way a merged worktree leaves it.

    Every script sits in one directory in the source tree, so a missing sibling
    resolves there and nothing notices. Only the installed copy — with the tree
    it came from deleted — shows whether the installed set closes over its own
    imports.
    """
    doomed = tmp_path / "worktree" / "scripts"
    doomed.parent.mkdir(parents=True)
    shutil.copytree(SOURCE_DIR, doomed, ignore=shutil.ignore_patterns("__pycache__"))
    app_home = tmp_path / "github-app"
    write_app_config(app_home / "config.json", rsa_key)
    (tmp_path / ".gitconfig").write_text("[core]\n\tautocrlf = input\n", encoding="utf-8")
    env = dict(os.environ,
               HOME=str(tmp_path),
               GH_APP_HOME=str(app_home),
               GH_APP_CONFIG=str(app_home / "config.json"),
               GH_APP_CACHE_DIR=str(app_home / "cache"),
               GH_APP_GITCONFIG=str(app_home / "gitconfig"),
               GH_APP_AUDIT_LOG=str(app_home / "audit.log"))
    env.pop("GIT_CONFIG_GLOBAL", None)
    result = subprocess.run([sys.executable, str(doomed / "install.py")],
                            capture_output=True, text=True, timeout=60, env=env)
    assert result.returncode == 0, result.stderr
    shutil.rmtree(doomed.parent)
    return app_home / "scripts", env


def in_process(env, script, argv=(), stdin=None, cwd=None):
    """Run an installed script the way whatever calls it would."""
    return subprocess.run([sys.executable, str(script), *argv], input=stdin,
                          capture_output=True, text=True, timeout=60, env=env,
                          cwd=None if cwd is None else str(cwd))


def hook_payload(command, cwd):
    """The PreToolUse payload Claude Code writes on the hook's stdin."""
    return json.dumps({"tool_name": "Bash", "cwd": str(cwd),
                       "tool_input": {"command": command}})


def test_every_installed_script_imports_once_the_source_tree_is_gone(orphaned):
    scripts, env = orphaned

    broken = {}
    for script in sorted(scripts.glob("*.py")):
        result = subprocess.run([sys.executable, "-c", f"import {script.stem}"],
                                capture_output=True, text=True, timeout=60,
                                env=env, cwd=str(scripts))
        if result.returncode != 0:
            broken[script.name] = result.stderr.strip().splitlines()[-1]

    assert broken == {}, (
        "an installed script that cannot import its own siblings is dead on "
        "arrival, and the source tree hides it because everything is one "
        f"directory there: {broken}"
    )


HOOK_COMMANDS = [
    "git push origin main",
    "git commit -m 'a message about credential.helper'",
    "gh pr create --fill",
    "cd sub && git status",
    "ls -la",
]


@pytest.mark.parametrize("command", HOOK_COMMANDS)
def test_the_installed_hook_decides_rather_than_crashing(orphaned, tmp_path, command):
    scripts, env = orphaned

    result = in_process(env, scripts / "hook.py", stdin=hook_payload(command, tmp_path))

    assert result.returncode in (0, 2), (
        "exit 1 is a non-blocking hook error: Claude Code runs the command "
        f"anyway, so a crashing hook enforces nothing at all. {result.stderr}"
    )
    assert "Traceback" not in result.stderr
    assert "ModuleNotFoundError" not in result.stderr


def test_the_installed_hook_still_blocks_a_bypass(orphaned, tmp_path):
    scripts, env = orphaned

    result = in_process(env, scripts / "hook.py",
                        stdin=hook_payload("git -c credential.helper= push", tmp_path))

    assert result.returncode == 2, result.stderr
    assert "credential.helper" in result.stderr
    assert result.stdout == ""


def test_the_installed_hook_still_puts_git_back_on_the_app_gitconfig(orphaned, tmp_path):
    scripts, env = orphaned

    result = in_process(env, scripts / "hook.py",
                        stdin=hook_payload("git push origin main", tmp_path))

    assert result.returncode == 0, result.stderr
    updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["command"]
    assert env["GH_APP_GITCONFIG"] in updated
    assert updated.endswith("git push origin main")


def test_the_installed_gitconfig_renders_once_the_source_tree_is_gone(orphaned, tmp_path):
    scripts, env = orphaned
    output = tmp_path / "rendered-gitconfig"

    result = in_process(env, scripts / "gitconfig.py", ["--output", str(output)])

    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    assert f"{BOT_USER_ID}+{APP_SLUG}[bot]@users.noreply.github.com" in (
        output.read_text(encoding="utf-8"))


def test_the_installed_broker_runs_as_its_own_process_once_the_source_tree_is_gone(orphaned):
    scripts, env = orphaned

    result = in_process(env, scripts / "broker.py", ["--help"])

    assert result.returncode == 0, result.stderr
    assert "owner" in result.stdout, (
        "the hook shells out to broker.py by path, so it has to keep working "
        "as a standalone process; --help is the only entry point that reaches "
        "no network"
    )


def test_the_install_set_is_the_import_closure_of_the_entry_points():
    assert install.INSTALLED_SCRIPTS == install.import_closure(SOURCE_DIR)


def test_the_install_set_leaves_out_what_no_entry_point_reaches():
    assert "provision.py" not in install.INSTALLED_SCRIPTS, (
        "provision.py opens a browser and a loopback listener to register the "
        "App once; nothing on the credential path may reach it"
    )
    assert "install.py" not in install.INSTALLED_SCRIPTS


def test_a_sibling_a_script_grows_a_dependency_on_joins_the_install_set(tmp_path):
    source = tmp_path / "scripts"
    source.mkdir()
    (source / "broker.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "credential_helper.py").write_text("import broker\n", encoding="utf-8")
    (source / "gitconfig.py").write_text("import broker\nimport newcomer\n", encoding="utf-8")
    (source / "hook.py").write_text("import broker\nimport gitconfig\n", encoding="utf-8")
    (source / "newcomer.py").write_text("VALUE = 2\n", encoding="utf-8")
    (source / "provision.py").write_text("import broker\n", encoding="utf-8")
    (source / "install.py").write_text("import gitconfig\n", encoding="utf-8")

    assert install.import_closure(source) == (
        "broker.py", "credential_helper.py", "gitconfig.py", "hook.py", "newcomer.py"
    ), "a hand-maintained tuple goes stale the moment somebody adds an import"


def test_the_closure_follows_a_from_import_as_well_as_a_plain_one(tmp_path):
    source = tmp_path / "scripts"
    source.mkdir()
    (source / "broker.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "credential_helper.py").write_text("from broker import VALUE\n", encoding="utf-8")
    (source / "hook.py").write_text("import os\n", encoding="utf-8")

    assert install.import_closure(source) == ("broker.py", "credential_helper.py", "hook.py")


def test_the_closure_ignores_imports_that_are_not_siblings(tmp_path):
    source = tmp_path / "scripts"
    source.mkdir()
    (source / "credential_helper.py").write_text("import json\nimport urllib.request\n",
                                                 encoding="utf-8")
    (source / "hook.py").write_text("import pathlib\n", encoding="utf-8")

    assert install.import_closure(source) == ("credential_helper.py", "hook.py")
