import io
import os
import pathlib
import subprocess

import pytest

import broker
import credential_helper


def _stdin(**fields):
    """Git writes `key=value` lines terminated by a blank line."""
    lines = [f"{key}={value}" for key, value in fields.items()]
    return io.StringIO("\n".join(lines) + "\n\n")


def _github_stdin(**overrides):
    fields = {
        "protocol": "https",
        "host": "github.com",
        "path": "getvoicify/claude-plugins.git",
    }
    fields.update(overrides)
    return _stdin(**fields)


@pytest.fixture
def token(monkeypatch):
    """Stub the broker so no test ever mints a real token."""
    calls = []

    def fake(owner, repo):
        calls.append((owner, repo))
        return "ghs_secret"

    monkeypatch.setattr(broker, "token_for_repo", fake)
    return calls


def _fail_with(monkeypatch, error):
    def fake(owner, repo):
        raise error
    monkeypatch.setattr(broker, "token_for_repo", fake)


def test_parse_input_reads_key_value_lines():
    assert credential_helper.parse_input(_github_stdin().read()) == {
        "protocol": "https",
        "host": "github.com",
        "path": "getvoicify/claude-plugins.git",
    }


def test_parse_input_stops_at_the_blank_line():
    parsed = credential_helper.parse_input("protocol=https\n\nhost=evil.example\n")

    assert parsed == {"protocol": "https"}


def test_parse_input_keeps_values_containing_equals_signs():
    assert credential_helper.parse_input("path=a=b\n")["path"] == "a=b"


def test_repo_from_path_strips_the_git_suffix():
    assert credential_helper.repo_from_path("getvoicify/claude-plugins.git") == (
        "getvoicify", "claude-plugins")


def test_repo_from_path_accepts_a_bare_path():
    assert credential_helper.repo_from_path("getvoicify/claude-plugins") == (
        "getvoicify", "claude-plugins")


def test_repo_from_path_tolerates_a_leading_slash():
    assert credential_helper.repo_from_path("/getvoicify/claude-plugins.git") == (
        "getvoicify", "claude-plugins")


@pytest.mark.parametrize("path", ["", "claude-plugins", "a/b/c", "/", "getvoicify/"])
def test_repo_from_path_rejects_anything_else(path):
    assert credential_helper.repo_from_path(path) is None


def test_get_prints_the_token_as_a_credential(token, capsys):
    assert credential_helper.main(["get"], stdin=_github_stdin()) == 0
    assert capsys.readouterr().out == "username=x-access-token\npassword=ghs_secret\n"
    assert token == [("getvoicify", "claude-plugins")]


def test_get_stays_silent_when_the_app_is_not_installed(monkeypatch, capsys):
    _fail_with(monkeypatch, broker.NotInstalledError("not installed on getvoicify/claude-plugins"))

    assert credential_helper.main(["get"], stdin=_github_stdin()) == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not installed" in captured.err


def test_get_stays_silent_on_any_other_broker_failure(monkeypatch, capsys):
    _fail_with(monkeypatch, broker.ConfigError("no config"))

    assert credential_helper.main(["get"], stdin=_github_stdin()) == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no config" in captured.err


def test_get_stays_silent_on_an_unexpected_exception(monkeypatch, capsys):
    _fail_with(monkeypatch, RuntimeError("something exploded"))

    assert credential_helper.main(["get"], stdin=_github_stdin()) == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "something exploded" in captured.err


def test_get_ignores_other_hosts(token, capsys):
    assert credential_helper.main(["get"], stdin=_github_stdin(host="gitlab.com")) == 0
    assert capsys.readouterr().out == ""
    assert token == []


def test_get_ignores_non_https_protocols(token, capsys):
    assert credential_helper.main(["get"], stdin=_github_stdin(protocol="ssh")) == 0
    assert capsys.readouterr().out == ""
    assert token == []


def test_get_ignores_a_missing_path(token, capsys):
    stdin = _stdin(protocol="https", host="github.com")

    assert credential_helper.main(["get"], stdin=stdin) == 0
    assert capsys.readouterr().out == ""
    assert token == []


def test_get_ignores_an_unparseable_path(token, capsys):
    assert credential_helper.main(["get"], stdin=_github_stdin(path="nonsense")) == 0
    assert capsys.readouterr().out == ""
    assert token == []


@pytest.mark.parametrize("verb", ["store", "erase"])
def test_store_and_erase_are_no_ops(verb, token, capsys):
    assert credential_helper.main([verb], stdin=_github_stdin()) == 0
    assert capsys.readouterr().out == ""
    assert token == []


def test_an_unknown_verb_is_a_silent_no_op(token, capsys):
    assert credential_helper.main(["frobnicate"], stdin=_github_stdin()) == 0
    assert capsys.readouterr().out == ""
    assert token == []


def test_no_verb_at_all_is_a_silent_no_op(token, capsys):
    assert credential_helper.main([], stdin=_github_stdin()) == 0
    assert capsys.readouterr().out == ""
    assert token == []


HELPER_SCRIPT = pathlib.Path(credential_helper.__file__)


def test_helper_script_is_executable():
    assert os.access(HELPER_SCRIPT, os.X_OK), "git must be able to exec the helper directly"


def test_helper_script_starts_with_a_python_shebang():
    assert HELPER_SCRIPT.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")


def test_helper_script_runs_standalone_and_stays_silent_for_other_hosts(tmp_path):
    result = subprocess.run(
        [str(HELPER_SCRIPT), "get"],
        input="protocol=https\nhost=gitlab.com\npath=a/b.git\n\n",
        capture_output=True, text=True,
        env=dict(os.environ, GH_APP_CONFIG=str(tmp_path / "absent.json")),
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
