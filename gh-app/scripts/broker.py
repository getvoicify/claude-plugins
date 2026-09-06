#!/usr/bin/env python3
"""GitHub App installation-token broker.

The only module under `gh-app/scripts` that performs I/O: it shells out to
`openssl` to sign the App JWT, talks to the GitHub REST API over
`urllib.request`, and caches minted installation tokens on disk.
"""
import argparse
import base64
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request


DEFAULT_API_ROOT = "https://api.github.com"
USER_AGENT = "gh-app-broker"

DEFAULT_API_TIMEOUT_SECONDS = 10.0

DEFAULT_CONFIG_PATH = "~/.claude/github-app/config.json"
REQUIRED_CONFIG_KEYS = ("app_id", "private_key_path", "app_slug")

DEFAULT_CACHE_DIR = "~/.claude/github-app/cache"
CACHE_DIR_MODE = 0o700
CACHE_FILE_MODE = 0o600
CACHE_MIN_REMAINING_SECONDS = 300

SECRET_DIR_MODE = 0o700
SECRET_FILE_MODE = 0o600

EXIT_NOT_INSTALLED = 3

JWT_SKEW_SECONDS = 60
JWT_TTL_SECONDS = 540


class BrokerError(RuntimeError):
    """Any failure the broker cannot recover from."""


class ConfigError(BrokerError):
    """The broker config is missing, unreadable, or incomplete."""


class NotInstalledError(BrokerError):
    """The App is not installed on the repo — callers fall back rather than fail."""


def config_path():
    """Where the App config lives: `$GH_APP_CONFIG`, else the default path."""
    return pathlib.Path(os.environ.get("GH_APP_CONFIG") or DEFAULT_CONFIG_PATH).expanduser()


def load_config(path=None):
    """The parsed App config, with every required key present."""
    path = config_path() if path is None else pathlib.Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read GitHub App config at {path}: {exc.strerror}") from exc
    try:
        config = json.loads(raw)
    except ValueError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(config, dict):
        raise ConfigError(f"{path}: expected a JSON object")
    missing = [key for key in REQUIRED_CONFIG_KEYS if not config.get(key)]
    if missing:
        raise ConfigError(f"{path}: missing required key(s): {', '.join(missing)}")
    config["private_key_path"] = str(pathlib.Path(config["private_key_path"]).expanduser())
    return config


def bot_name(slug):
    """The login GitHub gives the App's bot account."""
    return f"{slug}[bot]"


def bot_email(user_id, slug):
    """The noreply address that links a commit to the bot account."""
    return f"{user_id}+{bot_name(slug)}@users.noreply.github.com"


def b64url(raw):
    """Base64url-encode bytes without the `=` padding a JWT forbids."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def jwt_segments(app_id, now):
    """The `header.claims` signing input for an App JWT issued at `now`."""
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iat": int(now) - JWT_SKEW_SECONDS,
        "exp": int(now) + JWT_TTL_SECONDS,
        "iss": str(app_id),
    }
    return ".".join(
        b64url(json.dumps(part, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        for part in (header, claims)
    )


def sign_rs256(signing_input, private_key_path):
    """RSA-SHA256 signature over `signing_input`, produced by `openssl`."""
    try:
        return subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(private_key_path)],
            input=signing_input.encode("ascii"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise BrokerError(f"cannot sign JWT with {private_key_path}: "
                          f"{exc.stderr.decode('utf-8', 'replace').strip()}") from exc


def encode_jwt(app_id, private_key_path, now=None):
    """A signed RS256 App JWT for `app_id`."""
    signing_input = jwt_segments(app_id, time.time() if now is None else now)
    return f"{signing_input}.{b64url(sign_rs256(signing_input, private_key_path))}"


def api_root():
    """The REST API base URL; `$GH_APP_API_ROOT` exists so tests can point at a stub."""
    return os.environ.get("GH_APP_API_ROOT") or DEFAULT_API_ROOT


def api_timeout():
    """How long one API call may block: `$GH_APP_API_TIMEOUT`, else the default."""
    raw = os.environ.get("GH_APP_API_TIMEOUT")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return DEFAULT_API_TIMEOUT_SECONDS


def api(url, jwt=None, method="GET"):
    """Call the GitHub REST API and return the decoded JSON body.

    `jwt` is optional because a few App endpoints — the manifest conversion
    among them — are authenticated by the one-time code in the URL instead.

    The timeout is not optional. A blackholed `api.github.com` — a captive
    portal, a dropped VPN — completes the TCP handshake and then says nothing,
    so an unbounded call leaves `git push` hanging with no output forever.
    Bounding it turns that into a `BrokerError`, which the credential helper
    already knows how to answer with silence.
    """
    request = urllib.request.Request(url, method=method)
    if jwt:
        request.add_header("Authorization", f"Bearer {jwt}")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    request.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(request, timeout=api_timeout()) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise BrokerError(f"{method} {url} failed: HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise BrokerError(f"{method} {url} failed: {exc.reason}") from exc
    except OSError as exc:
        raise BrokerError(f"{method} {url} failed: {exc}") from exc
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BrokerError(f"{method} {url}: unreadable response body") from exc


def installation_id(owner, repo, jwt):
    """The App's installation id on `owner/repo`.

    A 404 means the App simply is not installed there, which callers must be
    able to tell apart from a genuine failure — hence `NotInstalledError`.
    """
    url = f"{api_root()}/repos/{owner}/{repo}/installation"
    try:
        payload = api(url, jwt)
    except BrokerError as exc:
        cause = exc.__cause__
        if isinstance(cause, urllib.error.HTTPError) and cause.code == 404:
            raise NotInstalledError(f"GitHub App is not installed on {owner}/{repo}") from cause
        raise
    if not payload.get("id"):
        raise BrokerError(f"{url}: no installation id in response")
    return payload["id"]


def mint_token(installation, jwt):
    """Mint an installation access token: `{"token": ..., "expires_at": ...}`."""
    url = f"{api_root()}/app/installations/{installation}/access_tokens"
    return api(url, jwt, method="POST")


_UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def cache_dir():
    """Where minted tokens are cached: `$GH_APP_CACHE_DIR`, else the default."""
    return pathlib.Path(os.environ.get("GH_APP_CACHE_DIR") or DEFAULT_CACHE_DIR).expanduser()


def cache_path(owner, repo, directory=None):
    """The cache file for `owner/repo`, one flat file per repo."""
    key = _UNSAFE_KEY_CHARS.sub("_", f"{owner}__{repo}")
    return (cache_dir() if directory is None else pathlib.Path(directory)) / f"{key}.json"


def parse_expires_at(text):
    """Epoch seconds for a GitHub RFC3339 UTC timestamp such as `2026-01-02T03:04:05Z`."""
    moment = datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    return int(moment.replace(tzinfo=datetime.timezone.utc).timestamp())


def write_secret(path, text, file_mode, dir_mode):
    """Write `text` to `path` so nothing but the owning user ever sees it.

    Three things have to hold at once, and the obvious spelling — open the
    destination, write, `chmod` afterwards — holds none of them.

    `O_NOFOLLOW` on a fresh temp file, plus `os.replace` rather than a write
    through the destination, means a symlink planted where the secret lands
    cannot redirect it into a file somebody else can read. `os.fchmod` before
    the first byte means a destination that already existed world-readable
    never holds the secret, not even for the length of the write. And the
    rename is atomic, so a concurrent reader — parallel sessions share this
    cache — sees either the whole old file or the whole new one, never a
    half-written one.
    """
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, dir_mode)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, file_mode)
    try:
        os.fchmod(handle, file_mode)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return path


def write_private(path, text):
    """Write `text` to `path`, readable only by the owning user."""
    return write_secret(path, text, SECRET_FILE_MODE, SECRET_DIR_MODE)


def write_cache(owner, repo, token, expires_at):
    """Cache `token` for `owner/repo`, readable only by the owning user."""
    return write_secret(cache_path(owner, repo),
                        json.dumps({"token": token, "expires_at": expires_at}),
                        CACHE_FILE_MODE, CACHE_DIR_MODE)


def read_cache(owner, repo, now):
    """The cached token for `owner/repo` if it outlives the freshness margin.

    Every way the file can disappoint — missing, unreadable, unparseable,
    half-written by a session running in parallel, or parseable but not shaped
    like an entry — is a cold cache and nothing worse. Raising here would turn
    a stale byte on disk into a failed `git push`, and returning whatever the
    file happened to hold would hand that byte to a credential helper.
    """
    try:
        entry = json.loads(cache_path(owner, repo).read_text(encoding="utf-8"))
        expires_at = parse_expires_at(entry["expires_at"])
        token = entry["token"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(token, str) or not token:
        return None
    if expires_at - int(now) <= CACHE_MIN_REMAINING_SECONDS:
        return None
    return token


def token_for_repo(owner, repo, now=None):
    """An installation token for `owner/repo`, minted only when the cache is cold."""
    now = time.time() if now is None else now
    cached = read_cache(owner, repo, now)
    if cached:
        return cached
    config = load_config()
    jwt = encode_jwt(config["app_id"], config["private_key_path"], now=now)
    payload = mint_token(installation_id(owner, repo, jwt), jwt)
    if not payload.get("token") or not payload.get("expires_at"):
        raise BrokerError(f"no token in the access-token response for {owner}/{repo}")
    write_cache(owner, repo, payload["token"], payload["expires_at"])
    return payload["token"]


def main(argv=None):
    """Print an installation token for `<owner> <repo>`.

    Exit 3 — and only 3 — when the App is not installed on the repo: the git
    credential helper keys its fall-through on that code.
    """
    parser = argparse.ArgumentParser(description="Mint a GitHub App installation token.")
    parser.add_argument("owner")
    parser.add_argument("repo")
    args = parser.parse_args(argv)

    try:
        print(token_for_repo(args.owner, args.repo))
    except NotInstalledError as err:
        sys.stderr.write(f"{err}\n")
        return EXIT_NOT_INSTALLED
    except BrokerError as err:
        sys.stderr.write(f"{err}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
