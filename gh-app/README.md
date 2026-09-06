# gh-app — Claude's git and gh work, signed as a GitHub App

Claude Code performs git and `gh` operations with the human operator's personal
credentials, so every commit, push, PR and issue it creates is indistinguishable
from one the operator made by hand. This plugin puts that work on a named GitHub
App instead — **Voicify Adamu** (`voicify-adamu`, owned by `getvoicify`) — using
short-lived, per-installation tokens.

The central design choice is **not to have a hook inject credentials**. Git
already has a credential-helper chain built for exactly this, and it runs on
every HTTPS operation without anything having to parse a command line. So the
chain does the work, and the hook is spent only on what configuration cannot
reach — chiefly that **`gh` resets git's credential chain on the command line**
(`-c credential.helper=` plus its own helper, and command-line config outranks
every config file), so the only thing that reaches a gh-driven git operation is
`GH_TOKEN`.

The full rationale, including the adversarial review that shaped it, is in
[`docs/superpowers/specs/2026-09-06-github-app-git-auth-design.md`](../docs/superpowers/specs/2026-09-06-github-app-git-auth-design.md).

## How the pieces fit

| Piece | File | Invoked from |
|---|---|---|
| **Token broker** | `scripts/broker.py` | the credential helper (imported), and the hook (as a subprocess, inside the `GH_TOKEN` command substitution) |
| **Credential helper** | `scripts/credential_helper.py` | **git**, on every HTTPS `github.com` operation, via `credential.https://github.com.helper` |
| **Claude-scoped gitconfig** | rendered by `scripts/gitconfig.py` to `~/.claude/github-app/gitconfig` | **git**, because `settings.json`'s `env` points `GIT_CONFIG_GLOBAL` at it |
| **PreToolUse hook** | `scripts/hook.py` | **Claude Code**, before every `Bash` tool call |
| **Provisioning** | `scripts/provision.py` | the operator, once |
| **Installer** | `scripts/install.py` | the operator, once (and after every update) |

- The **broker** mints an RS256 JWT (signed by shelling out to `openssl`, so the
  repo stays stdlib-only), resolves the installation with
  `GET /repos/{owner}/{repo}/installation`, and mints an installation token.
  Tokens are cached under `~/.claude/github-app/cache/` (dir `0700`, files
  `0600`) and reused while more than five minutes remain. Its CLI contract is
  `broker.py <owner> <repo>` → token on stdout; **exit 3 means "App not
  installed here"**, exit 1 is anything else. Downstream fallback keys on that
  exit code.
- The **credential helper** answers git's `get` with
  `username=x-access-token` / `password=<installation token>`. Every failure
  path prints nothing and exits 0 — see [Fallback](#fallback-semantics).
- The **gitconfig** includes `~/.gitconfig` first (because `GIT_CONFIG_GLOBAL`
  *replaces* the global config rather than layering on it), then resets the
  helper chain with an empty `helper =`, installs our helper, and keeps
  `gh auth git-credential` last as the fallback. It also sets
  `useHttpPath = true` (without it git omits `path=` and the broker cannot tell
  which repo to scope to), rewrites `git@github.com:` and `ssh://git@github.com/`
  to HTTPS via `insteadOf` (**a GitHub App has no SSH identity at all**), and
  sets `[user]` to the bot's name and noreply email.
- The **hook** rewrites Bash commands via `updatedInput` to `export GH_TOKEN=…`
  before the original command, re-injects `GIT_CONFIG_GLOBAL` when the
  environment lost it (subagents, alternate entry points), blocks the bypasses
  listed [below](#what-the-hook-blocks), and appends every decision to
  `~/.claude/github-app/audit.log` (`0600`, tokens redacted).

## Requirements

- **Python 3** — stdlib only, no third-party packages.
- **`openssl`** on `PATH` — the broker shells out to `openssl dgst -sha256 -sign`
  to sign the App JWT.
- **`gh`** — not required, but without it the rendered gitconfig has no fallback
  helper, so repos the App is not installed on stop resolving credentials
  entirely. Both `gitconfig.py` and `install.py` warn on stderr when `gh` is
  missing.

## Setup

### 1. Register the App

```sh
python3 gh-app/scripts/provision.py            # --org defaults to getvoicify
```

This uses GitHub's **App Manifest flow**, so registration is one click rather
than a long settings form: it serves a one-shot loopback page that POSTs the
manifest to `https://github.com/organizations/<org>/settings/apps/new`, catches
the redirect on `127.0.0.1`, verifies `state`, and exchanges the code. It then
writes `~/.claude/github-app/<slug>.private-key.pem` and `config.json` (both
`0600`) and prints where to install the App. The webhook secret and OAuth client
secret GitHub hands back are deliberately discarded — the App has no webhook and
does no user-to-server OAuth, so keeping them would be liability without use.

Pass `--no-browser` to print the loopback URL instead of opening a browser, and
`--timeout` to change how long it waits for GitHub's redirect (default 600s;
GitHub's own manifest handshake must complete within an hour).

### 2. Install the App on the repos it should act on

```
https://github.com/apps/<slug>/installations/new
```

`provision.py` prints this URL. **Repos are not auto-enrolled** — the App is
installed per repo, and anything else falls back by design.

### 3. Install the scripts and render the gitconfig

```sh
python3 gh-app/scripts/install.py              # --force to overwrite changed copies
```

This copies the scripts to **`~/.claude/github-app/scripts`**, records where they
came from in `INSTALLED.json`, and renders `~/.claude/github-app/gitconfig`
pointing at *those installed copies*. That indirection is the point: the
gitconfig is long-lived and git reads it outside Claude Code entirely, so a path
into a worktree, a branch checkout, or a plugin cache directory would eventually
stop resolving — and the moment it does, git skips the helper and quietly signs
everything as the operator again. The installed set is derived from the import
graph of `credential_helper.py` and `hook.py` rather than hand-listed.

`install.py` never writes `~/.claude/settings.json`, and never touches the
private key, `config.json` or the token cache. It prints the settings JSON and
stops; enabling is the operator's deliberate step.

### 4. Switch it on in `settings.json`

Three keys, roughly six lines — the one risky diff, trivially revertible:

```json
{
  "env": {
    "GIT_CONFIG_GLOBAL": "/Users/<you>/.claude/github-app/gitconfig"
  },
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /Users/<you>/.claude/github-app/scripts/hook.py"
          }
        ]
      }
    ]
  },
  "attribution": { "commit": "", "pr": "" }
}
```

`install.py` prints this snippet with the real paths already filled in.

`attribution.commit` / `attribution.pr` set to `""` remove the AI-attribution
trailer and the PR footer structurally, rather than leaving an instruction in
`CLAUDE.md` to compete with a harness system-reminder that actively asks for
them. It belongs in the same change as the switch-on because it is the same kind
of change: replacing "the agent is asked to comply" with "the agent cannot do
otherwise".

> **Hooks are cached at session start.** `env` applies immediately, but the hook
> does **not** — a running session keeps the hook set it captured when it
> started. After editing `settings.json` you must **open `/hooks`** (which
> re-reads them) or **restart Claude Code** before the hook takes effect. Until
> then git will be on the App gitconfig while every `gh` call still runs as the
> operator, which looks exactly like a broken installation. This one surprised
> us in practice.

Installing the plugin from the marketplace registers the hook for you via
`hooks/hooks.json` (which resolves `${CLAUDE_PLUGIN_ROOT}`), but you still need
`install.py` for the gitconfig, for the reason in step 3 — and the same
session-start caching applies to a plugin-registered hook.

## Fallback semantics

**Be precise about this — the two halves behave differently.**

- **Repo the App is not installed on → soft fallback.** The broker raises
  `NotInstalledError` (from the `404` on
  `GET /repos/{owner}/{repo}/installation`), the credential helper **prints
  nothing and exits 0**, and git therefore falls through to the next helper in
  the chain — the operator's own `gh auth git-credential`. The same is true for
  *any* broker failure: a missing config, an unreadable key, a network error.
  That single property means a broken broker degrades to "works as before"
  rather than bricking every git operation on the machine. The reason is written
  to stderr so the degradation is diagnosable rather than silent.

- **Repo the App *is* installed on that returns `403` → hard failure, no
  fallback.** Fall-through happens only when a helper produces *empty* output.
  Once our helper has returned a token, a subsequent permission failure — a
  `.github/workflows/` change without the Workflows permission, an SSO-gated
  org — is terminal. The credential protocol offers no retry hook, so there is
  no second chance to try the operator's credentials. "Falls back to personal
  credentials" is true for *App not installed* and **false** for *App installed
  but not permitted*.

## What the hook blocks

A blocked command exits **2** with the reason on stderr and never runs. Each
route below is a way to defeat the credential chain that configuration cannot
defend against. The checks run over the whole command **and then line by line**,
because a newline-separated bypass (`cd sub` ⏎ `git config --global
credential.helper …`) is invisible to a single whole-command tokenization —
`shlex` reads the newline as plain whitespace and every rule keyed on the
program a segment runs looks straight past it. Quoted bodies and heredoc text
are skipped by the per-line pass, so a commit message *about* a bypass still
reads as the prose it is.

| Blocked | Why it matters |
|---|---|
| `git -c credential.helper=…` | Command-line config outranks every config file, so a `-c` reset wipes the entire chain before it is consulted. This is exactly what `gh` itself does. |
| `GIT_CONFIG_COUNT=` (with `GIT_CONFIG_KEY_*` / `GIT_CONFIG_VALUE_*`) | The same defeat as `-c credential.helper=`, spelled as an environment variable. |
| `GIT_CONFIG_SYSTEM=` | Repoints git at a system config the caller controls, which can reintroduce a personal helper underneath the Claude gitconfig. |
| `GIT_ASKPASS=` | Feeds git a password of its own, authenticating as whoever owns that secret rather than as the App. |
| `GIT_SSH_COMMAND=` | Pushes git onto SSH, where the App has **no identity at all** and no credential helper can answer. |
| `GIT_CONFIG_GLOBAL=` pointing anywhere but the Claude gitconfig | Points git away from the file carrying the App's credential chain and commit identity. |
| `git config … credential.helper …` (a write) | Writes a helper into a config file, which then wins over the rendered chain. Reads (`--get`, `--get-all`, `--list`, …) are allowed through. |
| `https://<credentials>@github.com/…` inline in a URL | Authenticates as whoever owns that inline secret, bypassing the helper entirely. |
| `git remote set-url` to `git@github.com:` / `ssh://git@github.com/` | Undoes the `insteadOf` rewrite and puts the remote back on SSH, where the App cannot authenticate. |

What the hook **rewrites** rather than blocks: a command that runs `gh` gets
`export GH_TOKEN="$(…broker…)"; ` prepended. `export`, not a bare
`GH_TOKEN=… gh …` prefix — a bare assignment binds only to the *first* command
of a chain, so `cd sub && gh pr create` would run `gh` with no token at all. The
token arrives by command substitution so it never reaches the transcript or the
audit log, the broker call is bounded by a portable shell watchdog (a blackholed
`api.github.com` would otherwise hang the operator's whole command silently),
and if the broker produces nothing the hook `unset`s `GH_TOKEN` so the soft
fallback still applies.

## Verifying it works

A green test suite proves nothing here — the dominant failure mode is the App
being configured perfectly and never used. These three commands are what
actually prove it, in increasing order of decisiveness.

**1. The chain resolves to an App token.** With `GIT_CONFIG_GLOBAL` set:

```sh
printf 'protocol=https\nhost=github.com\npath=getvoicify/claude-plugins.git\n\n' \
  | git credential fill
```

Expect `username=x-access-token`. Anything else (or your own login) means the
helper never ran — a quoting problem in the rendered path, or a chain the
personal helper won.

**2. Commits will carry the bot identity.**

```sh
git config --get user.email
```

Expect `<bot_user_id>+voicify-adamu[bot]@users.noreply.github.com`.

**3. GitHub actually links the commit to the bot.** This is the decisive one —
step 2 passing does *not* imply it, because a wrong id pushes successfully and
simply links to nobody:

```sh
gh api /repos/{owner}/{repo}/commits/{sha} --jq .author.login
```

Expect `voicify-adamu[bot]`. An empty result means GitHub matched the commit to
no account at all. Verification must include a real end-to-end push whose
authorship is confirmed *on GitHub*, not merely a passing test run.

## Troubleshooting

**Commits show up attributed to no account.** `.author.login` from check 3 above
is empty. The `[user] email` in the rendered gitconfig carries the wrong number
— almost certainly the **app id** instead of the **bot user id** (see
[Traps](#traps)). Fix `bot_user_id` in `~/.claude/github-app/config.json` by
re-running `provision.py`, then re-run `install.py` to re-render the gitconfig.
Commits already pushed keep the wrong authorship: it is baked into the commit
object and only a history rewrite changes it.

**The App is configured but never used.** Everything looks right and every
operation still goes out as you. Two causes, in order of likelihood:

- **An SSH remote that escaped `insteadOf`.** Check `git remote -v`. The rewrite
  covers `git@github.com:` and `ssh://git@github.com/`; anything else (a host
  alias from `~/.ssh/config`, say) is not rewritten, stays on SSH, and the App
  has no SSH identity, so it silently uses your key.
- **A `gh` path the hook did not cover.** `gh` erases git's credential chain on
  every git operation it drives, so `gh repo clone`, `gh pr checkout`,
  `gh repo sync`, `gh pr merge` and `gh release create` authenticate as you
  unless `GH_TOKEN` is set. If the hook is not active — see the session-start
  caching note in [step 4](#4-switch-it-on-in-settingsjson) — this is exactly
  what you get. `~/.claude/github-app/audit.log` records the decision for every
  git/gh command: a `pass` where you expected a `rewrite` names the problem.

**`installations_count: 0`.** The App is registered but installed on no
repository, so *every* repo takes the soft fallback and nothing ever runs as the
bot. Install it at `https://github.com/apps/<slug>/installations/new`. To check
a single repo directly:

```sh
python3 ~/.claude/github-app/scripts/broker.py <owner> <repo>; echo "exit $?"
```

Exit **3** is "not installed on this repo" — expected for repos you have not
enrolled, and the signal to enroll the one you care about.

## Traps

Two mistakes that cost real time here, both of which look like success:

- **The bot commit email uses the bot *user* id, not the app id.** They are
  different numbers. The derivation is `GET /users/<slug>[bot]` → `.id`, which
  only exists *after* the App is registered — which is why `provision.py` fetches
  it as a final step and persists it as `bot_user_id`. For this App the bot user
  id is **325541783** and the app id is **4847993**; the same distinction is
  visible in the wild, where `dependabot[bot]` commits as
  `49699333+dependabot[bot]@users.noreply.github.com` while its app id is an
  unrelated value. Using the app id is a **silent, permanent** failure: the
  commits push fine and link to no account, forever. `gitconfig.py` therefore
  refuses to render a `[user] email` at all when `bot_user_id` is absent, rather
  than falling back to the app id.

- **A manifest carrying `hook_attributes` without a `url` is rejected with
  `Error "url" wasn't supplied`** — which reads as though the manifest's
  *top-level* `url` is missing, sending you to fix a field that was already
  correct. The message is about `hook_attributes.url`. This App registers no
  webhook, so `provision.py`'s manifest omits `hook_attributes` entirely.

## Installing

Add this repo as a plugin marketplace, then install the plugin:

```sh
claude plugin marketplace add getvoicify/claude-plugins   # or /path/to/checkout
claude plugin install gh-app@epic-plugins
```

That registers the `Bash` PreToolUse hook. The App itself still has to be
provisioned and installed, and the gitconfig rendered — follow
[Setup](#setup) from step 1; the plugin ships the scripts, not a configured App.

## Tests

Every test is hermetic: no network, no real GitHub. `urllib.request.urlopen` is
patched, and a throwaway RSA key is generated per test with `openssl genrsa`
whose produced JWT is verified with `openssl dgst -verify`, so signing is
genuinely exercised rather than mocked away.

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest tests/ -q
```

The cases that matter most are the ones where a bug would be invisible: cache
reuse versus re-mint at the five-minute boundary, cache file permissions, and
above all that **every** broker failure mode produces empty output and exit 0
from the credential helper. A regression there either bricks git everywhere or,
worse, silently falls back to personal credentials while appearing to work.
