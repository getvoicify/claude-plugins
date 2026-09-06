#!/usr/bin/env python3
"""Register the GitHub App through GitHub's App Manifest flow.

The manifest flow spares the human a long settings form: this script serves a
one-shot page that POSTs the App Manifest to GitHub, catches the redirect on a
loopback port, and trades the returned code for the App's id, slug, and private
key.

Of the credentials GitHub hands back, only the private key is kept. The webhook
secret and the OAuth client secret are deliberately discarded: the App's webhook
is created inactive and nothing here performs the user-to-server OAuth dance, so
storing either would be liability without use. Both can be regenerated from the
App's settings page if a later slice ever needs them.
"""
import argparse
import datetime
import http.server
import json
import os
import secrets
import sys
import threading
import urllib.parse
import webbrowser

import broker


DEFAULT_ORG = "getvoicify"
APP_NAME = "Voicify Adamu"
APP_URL = "https://github.com/getvoicify/claude-plugins"

LOOPBACK_HOST = "127.0.0.1"
CALLBACK_PATH = "/callback"

CONVERSION_KEYS = ("id", "slug", "pem")

CALLBACK_TIMEOUT_SECONDS = 600

SECRET_DIR_MODE = 0o700
SECRET_FILE_MODE = 0o600


class ProvisionError(broker.BrokerError):
    """Any failure that stops the App from being registered."""


def manifest(port):
    """The App Manifest GitHub renders into a new App."""
    return {
        "name": APP_NAME,
        "url": APP_URL,
        "public": False,
        "default_events": [],
        "hook_attributes": {"active": False},
        "redirect_url": f"http://{LOOPBACK_HOST}:{port}{CALLBACK_PATH}",
        "default_permissions": {
            "contents": "write",
            "pull_requests": "write",
            "issues": "write",
            "metadata": "read",
            "actions": "write",
            "workflows": "write",
            "organization_projects": "write",
        },
    }


def form_action(org, state):
    """Where the landing page POSTs the manifest: the org's new-App endpoint."""
    query = urllib.parse.urlencode({"state": state})
    return f"https://github.com/organizations/{org}/settings/apps/new?{query}"


def landing_page(org, state, port):
    """A page whose only job is to POST the manifest to GitHub straight away."""
    action = html_escape(form_action(org, state))
    payload = html_escape(json.dumps(manifest(port)))
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        '<head><meta charset="utf-8"><title>Registering the GitHub App</title></head>\n'
        "<body>\n"
        "<p>Sending you to GitHub to create the App&hellip;</p>\n"
        f'<form id="manifest" method="post" action="{action}">\n'
        f'<input type="hidden" name="manifest" value="{payload}">\n'
        '<noscript><button type="submit">Continue to GitHub</button></noscript>\n'
        "</form>\n"
        '<script>document.getElementById("manifest").submit();</script>\n'
        "</body>\n"
        "</html>\n"
    )


def html_escape(text):
    """Escape `text` for use inside a double-quoted HTML attribute."""
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


class ManifestFlow:
    """The loopback half of the App Manifest flow.

    Serves the auto-submitting form at `/` and catches GitHub's redirect at
    `/callback`.
    """

    def __init__(self, org, state=None):
        self.org = org
        self.state = state or secrets.token_urlsafe(32)
        self.code = None
        self._done = threading.Event()
        self._server = http.server.HTTPServer((LOOPBACK_HOST, 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self):
        """The ephemeral port the kernel handed us."""
        return self._server.server_port

    @property
    def url(self):
        """Where the human starts the flow."""
        return f"http://{LOOPBACK_HOST}:{self.port}/"

    def _handler(self):
        flow = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != CALLBACK_PATH:
                    self._reply(200, "text/html", landing_page(flow.org, flow.state, flow.port))
                    return
                query = urllib.parse.parse_qs(parsed.query)
                if (query.get("state") or [None])[0] != flow.state:
                    self._reply(400, "text/plain", "Refused: that callback is not ours.\n")
                    return
                flow.code = (query.get("code") or [None])[0]
                self._reply(200, "text/plain", "GitHub App created. You can close this tab.\n")
                flow._done.set()

            def _reply(self, status, content_type, body):
                encoded = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", f"{content_type}; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *args):
                pass

        return _Handler

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def wait(self, timeout):
        """The one-time code GitHub redirected back with."""
        self._done.wait(timeout)
        return self.code


def collect_code(org, open_browser=True, timeout=CALLBACK_TIMEOUT_SECONDS):
    """Run the manifest flow in the human's browser and return the code."""
    with ManifestFlow(org) as flow:
        sys.stderr.write(f"Open {flow.url} to create the App.\n")
        sys.stderr.flush()
        if open_browser:
            webbrowser.open(flow.url)
        code = flow.wait(timeout)
    if not code:
        raise ProvisionError(f"no manifest code arrived within {timeout:.0f}s")
    return code


def exchange_code(code):
    """Trade the one-time manifest code for the App's id, slug, and private key."""
    url = f"{broker.api_root()}/app-manifests/{code}/conversions"
    payload = broker.api(url, method="POST")
    missing = [key for key in CONVERSION_KEYS if not payload.get(key)]
    if missing:
        raise ProvisionError(f"the manifest conversion returned no {', '.join(missing)}")
    return payload


def bot_name(slug):
    """The login GitHub gives the App's bot account."""
    return f"{slug}[bot]"


def fetch_bot_user_id(slug):
    """The bot account's *user* id, which is not the App id."""
    path = urllib.parse.quote(bot_name(slug), safe="")
    payload = broker.api(f"{broker.api_root()}/users/{path}")
    if not payload.get("id"):
        raise ProvisionError(f"no user id for {bot_name(slug)}")
    return payload["id"]


def bot_email(user_id, slug):
    """The noreply address that links a commit to the bot account."""
    return f"{user_id}+{bot_name(slug)}@users.noreply.github.com"


def private_key_path(slug):
    """Where the App's PEM lives, alongside the config."""
    return broker.config_path().parent / f"{slug}.private-key.pem"


def write_private(path, text):
    """Write `text` to `path`, readable only by the owning user."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, SECRET_DIR_MODE)
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, SECRET_FILE_MODE)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(text)
    os.chmod(path, SECRET_FILE_MODE)
    return path


def provision(code, org):
    """Convert `code` into a registered App and persist what the broker needs."""
    payload = exchange_code(code)
    slug = payload["slug"]
    bot_user_id = fetch_bot_user_id(slug)
    key_path = write_private(private_key_path(slug), payload["pem"])
    config = {
        "app_id": payload["id"],
        "app_slug": slug,
        "private_key_path": str(key_path),
        "bot_user_id": bot_user_id,
        "bot_name": bot_name(slug),
        "org": org,
        "created_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    write_private(broker.config_path(), json.dumps(config, indent=2) + "\n")
    return config


def summary(config):
    """The lines printed once the App exists — never any secret."""
    slug = config["app_slug"]
    return [
        "GitHub App registered.",
        f"  app id:      {config['app_id']}",
        f"  slug:        {slug}",
        f"  bot email:   {bot_email(config['bot_user_id'], slug)}",
        f"  config:      {broker.config_path()}",
        f"  install it:  https://github.com/apps/{slug}/installations/new",
    ]


def main(argv=None):
    """Register the App and print where to install it."""
    parser = argparse.ArgumentParser(description="Register the GitHub App.")
    parser.add_argument("--org", default=DEFAULT_ORG,
                        help=f"the organization the App belongs to (default: {DEFAULT_ORG})")
    parser.add_argument("--no-browser", action="store_true",
                        help="print the loopback URL instead of opening a browser")
    parser.add_argument("--timeout", type=float, default=CALLBACK_TIMEOUT_SECONDS,
                        help="how long to wait for GitHub's redirect, in seconds")
    args = parser.parse_args(argv)

    try:
        code = collect_code(args.org, open_browser=not args.no_browser, timeout=args.timeout)
        config = provision(code, args.org)
    except broker.BrokerError as err:
        sys.stderr.write(f"{err}\n")
        return 1
    for line in summary(config):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
