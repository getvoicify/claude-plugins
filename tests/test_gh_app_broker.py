import base64
import datetime
import http.server
import json
import os
import pathlib
import socket
import stat
import subprocess
import sys
import threading
import urllib.error
from unittest import mock

import pytest

import broker

BROKER_SCRIPT = pathlib.Path(broker.__file__)


@pytest.fixture
def rsa_key(tmp_path):
    """A throwaway RSA keypair; returns (private_key_path, public_key_path)."""
    private = tmp_path / "app-key.pem"
    public = tmp_path / "app-key.pub"
    subprocess.run(
        ["openssl", "genrsa", "-out", str(private), "2048"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["openssl", "rsa", "-in", str(private), "-pubout", "-out", str(public)],
        check=True, capture_output=True,
    )
    return private, public


def _b64url_decode(segment):
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def test_jwt_has_three_unpadded_base64url_segments(rsa_key):
    private, _ = rsa_key

    token = broker.encode_jwt("123456", private)

    segments = token.split(".")
    assert len(segments) == 3
    assert "=" not in token
    assert "+" not in token and "/" not in token


def test_jwt_header_is_rs256(rsa_key):
    private, _ = rsa_key

    header = json.loads(_b64url_decode(broker.encode_jwt("123456", private).split(".")[0]))

    assert header == {"alg": "RS256", "typ": "JWT"}


def test_jwt_claims_carry_issuer_and_bounded_lifetime(rsa_key):
    private, _ = rsa_key

    claims = json.loads(_b64url_decode(broker.encode_jwt("123456", private).split(".")[1]))

    assert claims["iss"] == "123456"
    assert claims["exp"] - claims["iat"] <= 600
    assert claims["iat"] < claims["exp"]


def test_jwt_backdates_iat_for_clock_skew(rsa_key):
    private, _ = rsa_key

    claims = json.loads(_b64url_decode(broker.encode_jwt("123456", private, now=1_000_000).split(".")[1]))

    assert claims["iat"] == 1_000_000 - 60
    assert claims["exp"] == 1_000_000 + 540


def test_jwt_signature_verifies_against_the_public_key(rsa_key, tmp_path):
    private, public = rsa_key
    token = broker.encode_jwt("123456", private)
    signing_input, signature = token.rsplit(".", 1)

    payload = tmp_path / "signing-input"
    payload.write_bytes(signing_input.encode("ascii"))
    sig = tmp_path / "signature.bin"
    sig.write_bytes(_b64url_decode(signature))

    result = subprocess.run(
        ["openssl", "dgst", "-sha256", "-verify", str(public), "-signature", str(sig), str(payload)],
        capture_output=True, text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def _write_config(path, **overrides):
    data = {"app_id": "123456", "private_key_path": "/tmp/key.pem", "app_slug": "my-app"}
    data.update(overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_config_path_defaults_under_claude_home(monkeypatch):
    monkeypatch.delenv("GH_APP_CONFIG", raising=False)

    assert broker.config_path() == pathlib.Path.home() / ".claude" / "github-app" / "config.json"


def test_config_path_honours_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_APP_CONFIG", str(tmp_path / "elsewhere.json"))

    assert broker.config_path() == tmp_path / "elsewhere.json"


def test_load_config_reads_the_required_fields(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_APP_CONFIG", str(_write_config(tmp_path / "config.json")))

    config = broker.load_config()

    assert config["app_id"] == "123456"
    assert config["app_slug"] == "my-app"
    assert config["private_key_path"] == "/tmp/key.pem"


def test_load_config_raises_when_the_file_is_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_APP_CONFIG", str(tmp_path / "absent.json"))

    with pytest.raises(broker.ConfigError, match="absent.json"):
        broker.load_config()


def test_load_config_raises_on_malformed_json(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("GH_APP_CONFIG", str(path))

    with pytest.raises(broker.ConfigError, match="invalid JSON"):
        broker.load_config()


def test_load_config_raises_when_a_required_key_is_absent(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"app_id": "123456"}), encoding="utf-8")
    monkeypatch.setenv("GH_APP_CONFIG", str(path))

    with pytest.raises(broker.ConfigError, match="private_key_path"):
        broker.load_config()


def test_the_bot_login_is_the_slug_with_a_bot_suffix():
    assert broker.bot_name("dependabot") == "dependabot[bot]"


def test_the_bot_email_is_the_user_id_plus_the_bot_login():
    assert broker.bot_email(49699333, "dependabot") == (
        "49699333+dependabot[bot]@users.noreply.github.com"
    )


def test_config_error_is_a_broker_error():
    assert issubclass(broker.ConfigError, broker.BrokerError)


def _response(payload):
    """A stand-in for the context-manager `urlopen` returns."""
    response = mock.MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps(payload).encode("utf-8")
    return response


def _http_error(status):
    return urllib.error.HTTPError("https://api.github.com/x", status, "boom", {}, None)


def test_installation_id_calls_the_repo_installation_endpoint():
    with mock.patch("urllib.request.urlopen", return_value=_response({"id": 42})) as urlopen:
        assert broker.installation_id("getvoicify", "claude-plugins", "jwt-token") == 42

    request = urlopen.call_args[0][0]
    assert request.full_url == "https://api.github.com/repos/getvoicify/claude-plugins/installation"
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == "Bearer jwt-token"


def test_installation_id_raises_not_installed_on_404():
    with mock.patch("urllib.request.urlopen", side_effect=_http_error(404)):
        with pytest.raises(broker.NotInstalledError):
            broker.installation_id("getvoicify", "claude-plugins", "jwt-token")


def test_installation_id_raises_plain_broker_error_on_other_statuses():
    with mock.patch("urllib.request.urlopen", side_effect=_http_error(500)):
        with pytest.raises(broker.BrokerError) as caught:
            broker.installation_id("getvoicify", "claude-plugins", "jwt-token")

    assert not isinstance(caught.value, broker.NotInstalledError)


def test_not_installed_error_is_a_broker_error():
    assert issubclass(broker.NotInstalledError, broker.BrokerError)


def test_mint_token_posts_to_the_access_tokens_endpoint():
    payload = {"token": "ghs_secret", "expires_at": "2026-09-06T12:00:00Z"}
    with mock.patch("urllib.request.urlopen", return_value=_response(payload)) as urlopen:
        assert broker.mint_token(42, "jwt-token") == payload

    request = urlopen.call_args[0][0]
    assert request.full_url == "https://api.github.com/app/installations/42/access_tokens"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer jwt-token"


NOW = 1_770_000_000


def _stamp(offset):
    """An RFC3339 `expires_at` `offset` seconds away from NOW."""
    moment = datetime.datetime.fromtimestamp(NOW + offset, datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def broker_env(monkeypatch, tmp_path, rsa_key):
    """A configured broker whose cache lives under tmp_path."""
    private, _ = rsa_key
    monkeypatch.setenv(
        "GH_APP_CONFIG",
        str(_write_config(tmp_path / "config.json", private_key_path=str(private))),
    )
    monkeypatch.setenv("GH_APP_CACHE_DIR", str(tmp_path / "cache"))
    return tmp_path / "cache"


def test_cache_dir_defaults_under_claude_home(monkeypatch):
    monkeypatch.delenv("GH_APP_CACHE_DIR", raising=False)

    assert broker.cache_dir() == pathlib.Path.home() / ".claude" / "github-app" / "cache"


def test_cache_dir_honours_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_APP_CACHE_DIR", str(tmp_path / "elsewhere"))

    assert broker.cache_dir() == tmp_path / "elsewhere"


def test_parse_expires_at_reads_rfc3339_utc():
    assert broker.parse_expires_at(_stamp(0)) == NOW


def test_write_cache_keeps_the_token_private(broker_env):
    broker.write_cache("getvoicify", "claude-plugins", "ghs_secret", _stamp(3600))

    path = broker.cache_path("getvoicify", "claude-plugins")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(broker_env.stat().st_mode) == 0o700


def test_write_cache_never_leaves_the_token_group_or_world_readable(broker_env):
    broker.write_cache("getvoicify", "claude-plugins", "ghs_secret", _stamp(3600))

    mode = stat.S_IMODE(broker.cache_path("getvoicify", "claude-plugins").stat().st_mode)
    assert not mode & (stat.S_IRWXG | stat.S_IRWXO)


def test_a_symlink_planted_at_the_cache_path_never_receives_the_token(broker_env, tmp_path):
    target = tmp_path / "planted.json"
    target.write_text("", encoding="utf-8")
    broker_env.mkdir(parents=True, exist_ok=True)
    broker.cache_path("getvoicify", "claude-plugins").symlink_to(target)

    broker.write_cache("getvoicify", "claude-plugins", "ghs_LEAKED", _stamp(3600))

    assert "ghs_LEAKED" not in target.read_text(encoding="utf-8"), (
        "a symlink planted at the cache path must not redirect the token"
    )
    assert broker.read_cache("getvoicify", "claude-plugins", NOW) == "ghs_LEAKED"


def test_a_world_readable_cache_file_never_holds_the_token(broker_env):
    path = broker.cache_path("getvoicify", "claude-plugins")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    path.chmod(0o644)

    with path.open("rb") as world_readable:
        broker.write_cache("getvoicify", "claude-plugins", "ghs_LEAKED", _stamp(3600))
        left_behind = world_readable.read().decode("utf-8")

    assert "ghs_LEAKED" not in left_behind, (
        "the token must never land in the file everyone could already read"
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_cached_token_with_thirty_minutes_left_is_reused_without_http(broker_env):
    broker.write_cache("getvoicify", "claude-plugins", "ghs_cached", _stamp(1800))

    with mock.patch("urllib.request.urlopen") as urlopen:
        token = broker.token_for_repo("getvoicify", "claude-plugins", now=NOW)

    assert token == "ghs_cached"
    urlopen.assert_not_called()


def test_cached_token_with_two_minutes_left_is_reminted(broker_env):
    broker.write_cache("getvoicify", "claude-plugins", "ghs_stale", _stamp(120))
    responses = [_response({"id": 42}), _response({"token": "ghs_fresh", "expires_at": _stamp(3600)})]

    with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
        token = broker.token_for_repo("getvoicify", "claude-plugins", now=NOW)

    assert token == "ghs_fresh"
    assert urlopen.call_count == 2


def test_a_freshly_minted_token_is_written_back_to_the_cache(broker_env):
    responses = [_response({"id": 42}), _response({"token": "ghs_fresh", "expires_at": _stamp(3600)})]

    with mock.patch("urllib.request.urlopen", side_effect=responses):
        broker.token_for_repo("getvoicify", "claude-plugins", now=NOW)

    assert broker.read_cache("getvoicify", "claude-plugins", NOW) == "ghs_fresh"


def test_cache_entries_are_keyed_per_repo(broker_env):
    broker.write_cache("getvoicify", "claude-plugins", "ghs_one", _stamp(1800))

    assert broker.read_cache("getvoicify", "other-repo", NOW) is None


def test_read_cache_ignores_a_corrupt_entry(broker_env):
    broker.write_cache("getvoicify", "claude-plugins", "ghs_one", _stamp(1800))
    broker.cache_path("getvoicify", "claude-plugins").write_text("{not json", encoding="utf-8")

    assert broker.read_cache("getvoicify", "claude-plugins", NOW) is None


def test_a_cache_truncated_mid_write_is_a_miss_rather_than_a_crash(broker_env):
    broker.write_cache("getvoicify", "claude-plugins", "ghs_one", _stamp(1800))
    path = broker.cache_path("getvoicify", "claude-plugins")
    whole = path.read_text(encoding="utf-8")
    path.write_text(whole[: len(whole) // 2], encoding="utf-8")

    assert broker.read_cache("getvoicify", "claude-plugins", NOW) is None


def test_a_cache_entry_whose_token_is_not_a_string_is_a_miss(broker_env):
    broker.write_cache("getvoicify", "claude-plugins", {"half": "written"}, _stamp(1800))

    assert broker.read_cache("getvoicify", "claude-plugins", NOW) is None, (
        "anything but a token is a cold cache, not something to hand a git push"
    )


def test_a_corrupt_cache_is_reminted_rather_than_raising(broker_env):
    broker_env.mkdir(parents=True, exist_ok=True)
    broker.cache_path("getvoicify", "claude-plugins").write_text('{"token": "gh',
                                                                 encoding="utf-8")
    responses = [_response({"id": 42}),
                 _response({"token": "ghs_fresh", "expires_at": _stamp(3600)})]

    with mock.patch("urllib.request.urlopen", side_effect=responses):
        token = broker.token_for_repo("getvoicify", "claude-plugins", now=NOW)

    assert token == "ghs_fresh"


CONCURRENT_TOKEN = "ghs_" + "c" * 200_000
CONCURRENT_ROUNDS = 40


def test_a_concurrent_reader_never_sees_a_half_written_cache(broker_env):
    """Parallel sessions share one cache file, so a write must never be visible half done."""
    broker.write_cache("getvoicify", "claude-plugins", CONCURRENT_TOKEN, _stamp(3600))
    path = broker.cache_path("getvoicify", "claude-plugins")
    done = threading.Event()
    damage = []

    def rewrite():
        try:
            for _ in range(CONCURRENT_ROUNDS):
                broker.write_cache("getvoicify", "claude-plugins",
                                   CONCURRENT_TOKEN, _stamp(3600))
        finally:
            done.set()

    def reread():
        while not done.is_set():
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                damage.append(f"unreadable cache: {exc!r}")
                return
            if entry.get("token") != CONCURRENT_TOKEN:
                damage.append("a reader saw a truncated token")
                return

    workers = [threading.Thread(target=rewrite)] + [
        threading.Thread(target=reread) for _ in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)

    assert damage == []


def test_cli_prints_the_token_and_exits_zero(monkeypatch, capsys):
    monkeypatch.setattr(broker, "token_for_repo", lambda owner, repo: "ghs_secret")

    assert broker.main(["getvoicify", "claude-plugins"]) == 0
    assert capsys.readouterr().out == "ghs_secret\n"


def test_cli_passes_owner_and_repo_through(monkeypatch, capsys):
    seen = {}

    def fake(owner, repo):
        seen["args"] = (owner, repo)
        return "ghs_secret"

    monkeypatch.setattr(broker, "token_for_repo", fake)
    broker.main(["getvoicify", "claude-plugins"])

    assert seen["args"] == ("getvoicify", "claude-plugins")


def _raise(error):
    def fake(owner, repo):
        raise error
    return fake


def test_cli_exits_three_when_the_app_is_not_installed(monkeypatch, capsys):
    monkeypatch.setattr(broker, "token_for_repo", _raise(broker.NotInstalledError("nope")))

    assert broker.main(["getvoicify", "claude-plugins"]) == broker.EXIT_NOT_INSTALLED

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "nope" in captured.err


def test_cli_exits_one_on_any_other_broker_failure(monkeypatch, capsys):
    monkeypatch.setattr(broker, "token_for_repo", _raise(broker.ConfigError("no config")))

    assert broker.main(["getvoicify", "claude-plugins"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no config" in captured.err


def test_not_installed_exit_code_is_three():
    assert broker.EXIT_NOT_INSTALLED == 3


class _StubHandler(http.server.BaseHTTPRequestHandler):
    """Answers the two App endpoints; 404 stands for "not installed"."""

    status_for_installation = 404

    def do_GET(self):
        if self.status_for_installation == 404:
            self._reply(404, {"message": "Not Found"})
        else:
            self._reply(200, {"id": 42})

    def do_POST(self):
        self._reply(201, {"token": "ghs_from_stub", "expires_at": "2099-01-01T00:00:00Z"})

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
    """A loopback GitHub API stub; yields (base_url, handler_class)."""
    handler = type("_Handler", (_StubHandler,), {})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", handler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_cli(env_overrides):
    env = dict(os.environ, **env_overrides)
    return subprocess.run(
        [sys.executable, str(BROKER_SCRIPT), "getvoicify", "claude-plugins"],
        capture_output=True, text=True, env=env,
    )


def test_api_root_is_overridable_for_testing(monkeypatch):
    monkeypatch.setenv("GH_APP_API_ROOT", "http://127.0.0.1:9")

    assert broker.api_root() == "http://127.0.0.1:9"


def test_script_exits_three_when_the_app_is_not_installed(tmp_path, rsa_key, stub_api):
    private, _ = rsa_key
    base_url, _handler = stub_api
    config = _write_config(tmp_path / "config.json", private_key_path=str(private))

    result = _run_cli({
        "GH_APP_CONFIG": str(config),
        "GH_APP_CACHE_DIR": str(tmp_path / "cache"),
        "GH_APP_API_ROOT": base_url,
    })

    assert result.returncode == 3, result.stderr
    assert result.stdout == ""


def test_script_prints_the_token_and_exits_zero(tmp_path, rsa_key, stub_api):
    private, _ = rsa_key
    base_url, handler = stub_api
    handler.status_for_installation = 200
    config = _write_config(tmp_path / "config.json", private_key_path=str(private))

    result = _run_cli({
        "GH_APP_CONFIG": str(config),
        "GH_APP_CACHE_DIR": str(tmp_path / "cache"),
        "GH_APP_API_ROOT": base_url,
    })

    assert result.returncode == 0, result.stderr
    assert result.stdout == "ghs_from_stub\n"


def test_script_exits_one_when_the_config_is_missing(tmp_path):
    result = _run_cli({
        "GH_APP_CONFIG": str(tmp_path / "absent.json"),
        "GH_APP_CACHE_DIR": str(tmp_path / "cache"),
    })

    assert result.returncode == 1
    assert result.stdout == ""
    assert "absent.json" in result.stderr


def test_api_raises_broker_error_on_a_non_json_body():
    response = mock.MagicMock()
    response.__enter__.return_value.read.return_value = b"<html>nope</html>"

    with mock.patch("urllib.request.urlopen", return_value=response):
        with pytest.raises(broker.BrokerError, match="unreadable response"):
            broker.installation_id("getvoicify", "claude-plugins", "jwt-token")


def test_installation_id_raises_broker_error_when_the_id_is_absent():
    with mock.patch("urllib.request.urlopen", return_value=_response({"message": "hm"})):
        with pytest.raises(broker.BrokerError, match="no installation id"):
            broker.installation_id("getvoicify", "claude-plugins", "jwt-token")


def test_token_for_repo_raises_broker_error_when_the_mint_response_is_incomplete(broker_env):
    responses = [_response({"id": 42}), _response({"expires_at": _stamp(3600)})]

    with mock.patch("urllib.request.urlopen", side_effect=responses):
        with pytest.raises(broker.BrokerError, match="no token"):
            broker.token_for_repo("getvoicify", "claude-plugins", now=NOW)


def test_a_network_failure_surfaces_as_a_broker_error():
    with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
        with pytest.raises(broker.BrokerError, match="offline"):
            broker.installation_id("getvoicify", "claude-plugins", "jwt-token")


def test_load_config_expands_a_tilde_in_the_private_key_path(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "GH_APP_CONFIG",
        str(_write_config(tmp_path / "config.json", private_key_path="~/keys/app.pem")),
    )

    expanded = broker.load_config()["private_key_path"]

    assert "~" not in expanded
    assert expanded == str(pathlib.Path.home() / "keys" / "app.pem")


def test_every_api_call_is_bounded_by_a_timeout():
    with mock.patch("urllib.request.urlopen", return_value=_response({"id": 42})) as urlopen:
        broker.installation_id("getvoicify", "claude-plugins", "jwt-token")

    assert urlopen.call_args.kwargs.get("timeout") == broker.DEFAULT_API_TIMEOUT_SECONDS


def test_the_default_timeout_is_short_enough_that_git_never_looks_hung():
    assert 0 < broker.DEFAULT_API_TIMEOUT_SECONDS <= 30


def test_the_api_timeout_is_overridable_for_testing(monkeypatch):
    monkeypatch.setenv("GH_APP_API_TIMEOUT", "0.25")

    assert broker.api_timeout() == 0.25


def test_a_nonsense_timeout_override_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("GH_APP_API_TIMEOUT", "soon")

    assert broker.api_timeout() == broker.DEFAULT_API_TIMEOUT_SECONDS


def test_a_socket_timeout_surfaces_as_a_broker_error_not_a_traceback():
    with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
        with pytest.raises(broker.BrokerError, match="timed out"):
            broker.installation_id("getvoicify", "claude-plugins", "jwt-token")


@pytest.fixture
def black_hole():
    """A listener that completes the TCP handshake and then answers nothing.

    This is what a captive portal or a dropped VPN looks like to the broker:
    `connect` succeeds, so nothing short of a timeout ever ends the call.
    """
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    held = []

    def swallow():
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        held.append(connection)

    thread = threading.Thread(target=swallow, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        listener.close()
        for connection in held:
            connection.close()
        thread.join(timeout=5)


def test_a_blackholed_api_ends_in_a_broker_error_rather_than_hanging(tmp_path, rsa_key, black_hole):
    private, _ = rsa_key
    config = _write_config(tmp_path / "config.json", private_key_path=str(private))

    result = subprocess.run(
        [sys.executable, str(BROKER_SCRIPT), "getvoicify", "claude-plugins"],
        capture_output=True, text=True, timeout=30,
        env=dict(os.environ, GH_APP_CONFIG=str(config),
                 GH_APP_CACHE_DIR=str(tmp_path / "cache"),
                 GH_APP_API_ROOT=black_hole, GH_APP_API_TIMEOUT="1"),
    )

    assert result.returncode == 1, result.stderr
    assert result.stdout == ""
    assert "Traceback" not in result.stderr
    assert "timed out" in result.stderr


def test_api_omits_the_authorization_header_when_no_jwt_is_given():
    with mock.patch("urllib.request.urlopen", return_value=_response({"id": 7})) as urlopen:
        assert broker.api("https://api.github.com/users/x", method="GET") == {"id": 7}

    request = urlopen.call_args[0][0]
    assert request.get_header("Authorization") is None
    assert request.get_header("User-agent") == broker.USER_AGENT
