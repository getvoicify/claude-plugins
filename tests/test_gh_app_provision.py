import html.parser
import http.server
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import broker
import provision

PROVISION_SCRIPT = pathlib.Path(provision.__file__)

APP_ID = 111111
BOT_USER_ID = 987654
APP_SLUG = "voicify-adamu"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nc3R1Yi1rZXktbm90LXJlYWw=\n-----END RSA PRIVATE KEY-----\n"
WEBHOOK_SECRET = "stub-webhook-secret-not-real"
CLIENT_ID = "Iv1.stubclientid"
CLIENT_SECRET = "stub-client-secret-not-real"


class _StubHandler(http.server.BaseHTTPRequestHandler):
    """Stands in for the GitHub REST API: manifest conversion plus the bot user."""

    conversion_status = 201
    conversion_body = None
    bot_body = None
    calls = None

    def do_POST(self):
        self.calls.append(("POST", urllib.parse.unquote(self.path)))
        if self.conversion_status != 201:
            self._reply(self.conversion_status, {"message": "nope"})
            return
        self._reply(201, self.conversion_body or {
            "id": APP_ID,
            "slug": APP_SLUG,
            "pem": PEM,
            "webhook_secret": WEBHOOK_SECRET,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        })

    def do_GET(self):
        self.calls.append(("GET", urllib.parse.unquote(self.path)))
        self._reply(200, self.bot_body or {"id": BOT_USER_ID, "login": f"{APP_SLUG}[bot]"})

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
    """A loopback GitHub API stub; yields (base_url, handler_class, calls)."""
    calls = []
    handler = type("_Handler", (_StubHandler,), {"calls": calls})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", handler, calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class _FormParser(html.parser.HTMLParser):
    """Pulls the form action and its field values out of the landing page."""

    def __init__(self):
        super().__init__()
        self.action = None
        self.method = None
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            self.action = attributes.get("action")
            self.method = attributes.get("method")
        elif tag == "input" and attributes.get("name"):
            self.fields[attributes["name"]] = attributes.get("value")


def parse_form(page):
    """The parsed `<form>` of a landing page."""
    parser = _FormParser()
    parser.feed(page)
    return parser


def fetch(url):
    """GET `url` and return `(status, body)`, treating an HTTP error as a reply."""
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def state_of(action):
    """The `state` nonce carried by a form action URL."""
    return urllib.parse.parse_qs(urllib.parse.urlparse(action).query)["state"][0]


@pytest.fixture
def provision_env(tmp_path, stub_api):
    """Environment pointing provision.py at the stub API and a throwaway home."""
    base_url, handler, calls = stub_api
    config = tmp_path / "github-app" / "config.json"
    env = dict(os.environ, GH_APP_CONFIG=str(config), GH_APP_API_ROOT=base_url)
    return env, config, handler, calls


def spawn(env, extra_args=()):
    """Start provision.py and return `(process, local_url)` once it is listening."""
    process = subprocess.Popen(
        [sys.executable, str(PROVISION_SCRIPT), "--no-browser", *extra_args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    return process, await_local_url(process)


def await_local_url(process, timeout=20):
    """The loopback URL provision.py advertises on stderr before it waits."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        line = process.stderr.readline()
        if not line:
            break
        found = re.search(r"http://127\.0\.0\.1:\d+/", line)
        if found:
            return found.group(0)
    process.kill()
    raise AssertionError("provision.py never advertised a loopback URL")


def finish(process, timeout=20):
    """Wait for provision.py and return `(returncode, stdout, stderr)`."""
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        raise
    return process.returncode, stdout, stderr


def drive_browser(local_url, code="mf_stub_code"):
    """Do what the browser does: read the form, then follow GitHub's redirect."""
    _, page = fetch(local_url)
    form = parse_form(page)
    fetch(f"{local_url}callback?code={code}&state={state_of(form.action)}")
    return form


def test_the_flow_registers_the_app_and_writes_a_readable_config(provision_env):
    env, config, _handler, _calls = provision_env
    process, local_url = spawn(env)

    drive_browser(local_url)
    returncode, stdout, stderr = finish(process)

    assert returncode == 0, stdout
    written = json.loads(config.read_text(encoding="utf-8"))
    assert written["app_id"] == APP_ID
    assert written["app_slug"] == APP_SLUG
    assert written["org"] == "getvoicify"
    assert written["created_at"]
    assert pathlib.Path(written["private_key_path"]).read_text(encoding="utf-8") == PEM


def test_the_manifest_is_well_formed_json_with_the_seven_permissions():
    payload = json.loads(json.dumps(provision.manifest(41234)))

    assert payload["default_permissions"] == {
        "contents": "write",
        "pull_requests": "write",
        "issues": "write",
        "metadata": "read",
        "actions": "write",
        "workflows": "write",
        "organization_projects": "write",
    }


def test_the_manifest_keeps_the_app_private_and_silent():
    payload = provision.manifest(41234)

    assert payload["public"] is False
    assert payload["default_events"] == []
    assert "hook_attributes" not in payload
    assert payload["name"] == "Voicify Adamu"


def test_the_manifest_omits_hook_attributes_so_github_accepts_it():
    # A hook_attributes object carrying no url of its own makes GitHub reject the
    # whole manifest with `Error "url" wasn't supplied` — a message that names the
    # nested key bare, so it reads as though the top-level url were missing. The
    # App has no webhook, so the object should not be there at all.
    assert "hook_attributes" not in provision.manifest(41234)


def test_the_manifest_carries_the_top_level_url_github_requires():
    assert provision.manifest(41234)["url"] == "https://github.com/getvoicify/claude-plugins"


def test_no_manifest_sub_object_is_present_without_the_keys_github_requires():
    """Sub-objects GitHub validates must either carry their own keys or be absent."""
    required_keys = {"hook_attributes": ("url",)}
    payload = provision.manifest(41234)

    for name, keys in required_keys.items():
        sub_object = payload.get(name)
        if sub_object is None:
            continue
        assert all(sub_object.get(key) for key in keys), f"{name} is missing one of {keys}"


def test_the_manifest_redirects_back_to_the_port_we_bound():
    assert provision.manifest(41234)["redirect_url"] == "http://127.0.0.1:41234/callback"


def test_the_form_targets_the_organization_endpoint_with_the_state_nonce():
    action = provision.form_action("getvoicify", "nonce-123")

    assert action.startswith("https://github.com/organizations/getvoicify/settings/apps/new?")
    assert state_of(action) == "nonce-123"


def test_the_landing_page_posts_the_manifest_for_the_bound_port():
    form = parse_form(provision.landing_page("getvoicify", "nonce-123", 41234))

    assert form.method == "post"
    assert form.action == provision.form_action("getvoicify", "nonce-123")
    assert json.loads(form.fields["manifest"]) == provision.manifest(41234)


def test_the_state_nonce_is_random_per_flow():
    with provision.ManifestFlow("getvoicify") as first, provision.ManifestFlow("getvoicify") as second:
        assert first.state != second.state
        assert len(first.state) >= 32


def test_the_flow_binds_an_ephemeral_port_the_kernel_chose():
    with provision.ManifestFlow("getvoicify") as first, provision.ManifestFlow("getvoicify") as second:
        assert first.port != second.port
        assert first.port > 0 and second.port > 0


def test_a_callback_with_a_foreign_state_is_refused(provision_env):
    env, config, _handler, calls = provision_env
    process, local_url = spawn(env, ["--timeout", "3"])

    status, _ = fetch(f"{local_url}callback?code=attacker_code&state=not-our-nonce")
    returncode, stdout, stderr = finish(process)

    assert status == 400
    assert returncode != 0
    assert calls == [], "a refused callback must never be exchanged"
    assert not config.exists()
    assert not config.parent.exists()
    assert stdout == ""


def test_a_refused_callback_leaves_the_flow_waiting_for_the_real_one(provision_env):
    env, config, _handler, _calls = provision_env
    process, local_url = spawn(env)

    fetch(f"{local_url}callback?code=attacker_code&state=not-our-nonce")
    drive_browser(local_url)
    returncode, stdout, stderr = finish(process)

    assert returncode == 0, stdout
    assert json.loads(config.read_text(encoding="utf-8"))["app_slug"] == APP_SLUG


@pytest.fixture
def registered(provision_env):
    """The world after one successful registration; yields (config, stdout, calls)."""
    env, config, _handler, calls = provision_env
    process, local_url = spawn(env)
    drive_browser(local_url)
    returncode, stdout, stderr = finish(process)
    assert returncode == 0, stdout
    return config, stdout, calls


def mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_a_symlink_planted_at_the_private_key_path_never_receives_the_key(tmp_path):
    target = tmp_path / "planted.pem"
    target.write_text("", encoding="utf-8")
    home = tmp_path / "app-home"
    home.mkdir()
    path = home / f"{APP_SLUG}.private-key.pem"
    path.symlink_to(target)

    provision.write_private(path, PEM)

    assert PEM not in target.read_text(encoding="utf-8"), (
        "a symlink planted at the key path must not redirect the private key"
    )
    assert path.read_text(encoding="utf-8") == PEM
    assert mode_of(path) == 0o600


def test_a_world_readable_config_never_holds_the_secret(tmp_path):
    home = tmp_path / "app-home"
    home.mkdir()
    path = home / "config.json"
    path.write_text("{}\n", encoding="utf-8")
    path.chmod(0o644)

    with path.open("rb") as world_readable:
        provision.write_private(path, PEM)
        left_behind = world_readable.read().decode("utf-8")

    assert PEM not in left_behind, (
        "the secret must never land in the file everyone could already read"
    )
    assert mode_of(path) == 0o600


def test_the_config_and_private_key_are_readable_only_by_their_owner(registered):
    config, _stdout, _calls = registered
    key = pathlib.Path(json.loads(config.read_text(encoding="utf-8"))["private_key_path"])

    assert mode_of(config) == 0o600
    assert mode_of(key) == 0o600
    assert mode_of(config.parent) == 0o700
    assert not mode_of(key) & (stat.S_IRWXG | stat.S_IRWXO)


def test_the_bot_user_id_comes_from_the_user_lookup_not_the_app_id(registered):
    config, _stdout, calls = registered
    written = json.loads(config.read_text(encoding="utf-8"))

    assert ("GET", f"/users/{APP_SLUG}[bot]") in calls
    assert written["bot_user_id"] == BOT_USER_ID
    assert written["bot_user_id"] != written["app_id"]
    assert written["bot_name"] == f"{APP_SLUG}[bot]"


def test_the_bot_email_is_the_user_id_plus_the_bot_login():
    assert provision.bot_email(49699333, "dependabot") == (
        "49699333+dependabot[bot]@users.noreply.github.com"
    )


def test_the_printed_bot_email_carries_the_bot_user_id_not_the_app_id(registered):
    _config, stdout, _calls = registered

    assert f"{BOT_USER_ID}+{APP_SLUG}[bot]@users.noreply.github.com" in stdout
    assert f"{APP_ID}+" not in stdout


def test_no_secret_is_ever_printed(registered):
    _config, stdout, _calls = registered

    assert WEBHOOK_SECRET not in stdout
    assert CLIENT_SECRET not in stdout
    assert "PRIVATE KEY" not in stdout
    assert "c3R1Yi1rZXktbm90LXJlYWw=" not in stdout


def test_the_webhook_secret_is_never_persisted_or_printed(registered):
    """No webhook means the secret GitHub returns has no business reaching disk."""
    config, stdout, _calls = registered
    on_disk = "".join(path.read_text(encoding="utf-8")
                      for path in config.parent.rglob("*") if path.is_file())

    assert WEBHOOK_SECRET not in stdout
    assert WEBHOOK_SECRET not in on_disk


def test_no_secret_beyond_the_private_key_is_kept_on_disk(registered):
    config, _stdout, _calls = registered
    raw = config.read_text(encoding="utf-8")

    assert WEBHOOK_SECRET not in raw
    assert CLIENT_SECRET not in raw
    assert "PRIVATE KEY" not in raw


def test_the_summary_says_where_to_install_the_app(registered):
    _config, stdout, _calls = registered

    assert f"https://github.com/apps/{APP_SLUG}/installations/new" in stdout
    assert str(APP_ID) in stdout


def test_the_broker_can_read_the_config_provisioning_wrote(registered, monkeypatch):
    config, _stdout, _calls = registered
    monkeypatch.setenv("GH_APP_CONFIG", str(config))

    loaded = broker.load_config()

    assert loaded["app_id"] == APP_ID
    assert pathlib.Path(loaded["private_key_path"]).exists()


def test_everything_written_stays_under_the_configured_home(registered, tmp_path):
    config, _stdout, _calls = registered
    written = json.loads(config.read_text(encoding="utf-8"))

    assert str(config).startswith(str(tmp_path))
    assert written["private_key_path"].startswith(str(tmp_path))


def test_the_private_key_lives_beside_the_configured_config(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_APP_CONFIG", str(tmp_path / "elsewhere" / "config.json"))

    assert provision.private_key_path("my-app") == tmp_path / "elsewhere" / "my-app.private-key.pem"


def test_the_code_is_exchanged_at_the_manifest_conversion_endpoint(registered):
    _config, _stdout, calls = registered

    assert ("POST", "/app-manifests/mf_stub_code/conversions") in calls


def test_no_browser_is_launched_when_the_flag_says_so(monkeypatch):
    opened = []
    monkeypatch.setattr(provision.webbrowser, "open", lambda url: opened.append(url))

    with pytest.raises(provision.ProvisionError):
        provision.collect_code("getvoicify", open_browser=False, timeout=0)

    assert opened == []


def test_a_failed_exchange_exits_non_zero_without_writing_anything(provision_env):
    env, config, handler, _calls = provision_env
    handler.conversion_status = 422
    process, local_url = spawn(env)

    drive_browser(local_url)
    returncode, stdout, stderr = finish(process)

    assert returncode == 1
    assert stdout == ""
    assert "422" in stderr
    assert "Traceback" not in stderr
    assert not config.exists()
    assert not config.parent.exists()


def test_a_conversion_without_a_private_key_is_refused(provision_env):
    env, config, handler, _calls = provision_env
    handler.conversion_body = {"id": APP_ID, "slug": APP_SLUG}
    process, local_url = spawn(env)

    drive_browser(local_url)
    returncode, stdout, stderr = finish(process)

    assert returncode == 1
    assert stdout == ""
    assert "pem" in stderr
    assert "Traceback" not in stderr
    assert not config.exists()


def test_a_bot_lookup_without_a_user_id_is_refused(provision_env):
    env, config, handler, _calls = provision_env
    handler.bot_body = {"login": f"{APP_SLUG}[bot]"}
    process, local_url = spawn(env)

    drive_browser(local_url)
    returncode, stdout, stderr = finish(process)

    assert returncode == 1
    assert stdout == ""
    assert "Traceback" not in stderr
    assert not config.exists()


def test_the_org_defaults_to_getvoicify():
    with provision.ManifestFlow(provision.DEFAULT_ORG) as flow:
        _, page = fetch(flow.url)

    assert parse_form(page).action.startswith(
        "https://github.com/organizations/getvoicify/settings/apps/new?"
    )


def test_the_org_is_overridable_from_the_command_line(provision_env):
    env, config, _handler, _calls = provision_env
    process, local_url = spawn(env, ["--org", "acme-inc"])

    form = drive_browser(local_url)
    returncode, stdout, stderr = finish(process)

    assert returncode == 0, stderr
    assert form.action.startswith("https://github.com/organizations/acme-inc/settings/apps/new?")
    assert json.loads(config.read_text(encoding="utf-8"))["org"] == "acme-inc"


def test_the_manifest_conversion_is_bounded_by_the_brokers_timeout(monkeypatch):
    """provision.py owns no urlopen of its own; it must inherit the bound."""
    seen = {}

    def fake_urlopen(request, *args, **kwargs):
        seen["timeout"] = kwargs.get("timeout", args[0] if args else None)
        return urllib.request.addinfourl(
            io.BytesIO(b'{"id": 1, "slug": "s", "pem": "p"}'), {}, request.full_url, 200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provision.exchange_code("mf_code")

    assert seen["timeout"] == broker.DEFAULT_API_TIMEOUT_SECONDS


def test_the_bot_user_lookup_is_bounded_too(monkeypatch):
    seen = {}

    def fake_urlopen(request, *args, **kwargs):
        seen["timeout"] = kwargs.get("timeout", args[0] if args else None)
        return urllib.request.addinfourl(
            io.BytesIO(b'{"id": 42}'), {}, request.full_url, 200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provision.fetch_bot_user_id("voicify-adamu")

    assert seen["timeout"] == broker.DEFAULT_API_TIMEOUT_SECONDS
