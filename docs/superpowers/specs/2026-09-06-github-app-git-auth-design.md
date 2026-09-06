# Design: GitHub App identity for Claude's git operations

Date: 2026-09-06
Status: approved (scoping answers + goal directive)

## Problem

Claude Code performs git and `gh` operations using the human operator's
personal credentials. On this machine that means:

- `credential.https://github.com.helper = !gh auth git-credential`, which
  serves the operator's personal OAuth token (`gho_…`, scopes `gist`,
  `project`, `read:org`, `repo`).
- `gh config git_protocol = ssh`, so every repo in `~/workspace` carries a
  `git@github.com:` remote and authenticates with the operator's personal
  SSH key `~/.ssh/id_rsa`.

Every commit, push, PR and issue Claude creates is therefore
indistinguishable from one the operator made by hand. There is no audit
boundary between human and agent activity, and the agent inherits the full
blast radius of a personal token that is scoped to all nine organizations
the operator belongs to.

We want Claude to act as a named GitHub App — **Voicify Adamu**, owned by the
`getvoicify` organization — with short-lived, narrowly-scoped installation
tokens, and we want that switch enforced globally rather than relying on
Claude remembering to do the right thing.

## Decisions taken

| Question | Decision |
|---|---|
| App | Create new, named **Voicify Adamu** (`voicify-adamu`, slug verified available) |
| Owner | `getvoicify` organization |
| Commit identity | Bot: `Voicify Adamu <APP_ID+voicify-adamu[bot]@users.noreply.github.com>` |
| Permissions | Contents RW, Pull requests RW, Issues RW, Actions RW, Workflows RW, Metadata R, Organization projects RW |
| Repos outside the installation | Soft fallback to the operator's existing credentials, loudly logged |

## Architecture

The central design choice is **not to have the hook inject credentials**.
Git already has a credential-helper chain built for exactly this, and it is
invoked on every HTTPS operation without anything having to parse a command
line. The hook is spent instead on the three things the chain genuinely
cannot reach.

### 1. Token broker — `gh-app/scripts/broker.py`

Mints and caches GitHub App installation tokens.

- Loads `~/.claude/github-app/config.json` (`app_id`, `private_key_path`,
  `app_slug`); overridable via `GH_APP_CONFIG`.
- Mints an RS256 JWT — `iat` = now−60s (clock skew), `exp` = now+540s (under
  GitHub's 10-minute ceiling), `iss` = app id — signing via `openssl dgst
  -sha256 -sign`. Signing is shelled out rather than pulling in a crypto
  dependency, matching how `epic/scripts/gh.py` shells out to `gh`; the repo
  stays stdlib-only.
- Resolves the installation with `GET /repos/{owner}/{repo}/installation`.
  A 404 means "App not installed here" and is raised as a distinct
  `NotInstalledError` — downstream fallback depends on telling this apart
  from a genuine failure.
- Mints the installation token with
  `POST /app/installations/{id}/access_tokens`.
- Caches tokens under `~/.claude/github-app/cache/`, keyed by `owner/repo`,
  file mode 0600 and directory mode 0700, reused while more than five
  minutes remain before `expires_at`.
- CLI contract: `broker.py <owner> <repo>` prints the token; exit 0 success,
  **exit 3 = not installed**, exit 1 = anything else.

### 2. Credential helper — `gh-app/scripts/credential_helper.py`

A standard git credential helper. Git invokes it with `get` and feeds
`protocol` / `host` / `path` on stdin.

On success it prints:

```
username=x-access-token
password=<installation token>
```

The important behaviour is the failure path. When the broker reports
`NotInstalledError` — **or fails for any other reason** — the helper prints
nothing and exits 0. Git then falls through to the next helper in the chain,
which is the operator's existing `gh auth git-credential`. That single
property delivers the chosen soft-fallback semantics with no branching, and
guarantees a broken broker degrades to "works as before" rather than
bricking every git operation on the machine. Reasons are written to stderr
so the degradation is diagnosable rather than silent.

`store` and `erase` are accepted as no-ops.

### 3. Claude-scoped gitconfig — `~/.claude/github-app/gitconfig`

Rendered by `gh-app/scripts/gitconfig.py`, activated by pointing
`GIT_CONFIG_GLOBAL` at it from `settings.json`'s `env` block.

```
[include]
    path = ~/.gitconfig

[credential "https://github.com"]
    helper =
    helper = !python3 …/credential_helper.py
    helper = !/opt/homebrew/bin/gh auth git-credential
    useHttpPath = true

[url "https://github.com/"]
    insteadOf = git@github.com:
    insteadOf = ssh://git@github.com/

[user]
    name = Voicify Adamu
    email = <BOT_USER_ID>+voicify-adamu[bot]@users.noreply.github.com
```

**`BOT_USER_ID` is not the App ID.** They are different numbers and using the
wrong one is a silent failure: the commits push successfully and simply never
link to the bot account on GitHub. Verified against real bots —
`dependabot[bot]` has user id `49699333` and commits as
`49699333+dependabot[bot]@users.noreply.github.com`, while its App ID is an
unrelated value. The correct derivation is `GET /users/<slug>[bot]` → `.id`,
which is only available *after* the App has been registered. Provisioning
must therefore fetch it as a final step and persist it to `config.json` as
`bot_user_id`; the gitconfig generator reads it from there and must refuse to
render a `[user] email` if it is absent rather than falling back to the App
ID.

Three things earn their place here:

- `[include] path = ~/.gitconfig` — `GIT_CONFIG_GLOBAL` *replaces* the global
  config rather than layering on it, so without this line every unrelated
  setting the operator has (editor, autocrlf, postBuffer) silently vanishes
  inside Claude's sessions.
- **`insteadOf` is load-bearing.** GitHub Apps have no SSH identity, and
  every existing remote in `~/workspace` is `git@github.com:`. Without this
  rewrite the App is configured perfectly and never used — the failure is
  silent and would look like success.
- `useHttpPath = true` — without it git omits `path=` from the credential
  query and the broker cannot tell which repo to scope the token to.

Because activation is an environment variable that only Claude Code sets,
the operator's own shell is completely unaffected. This is what makes the
change reversible and low-risk: unset one variable and everything is as it
was.

### 4. PreToolUse hook — `gh-app/scripts/hook.py`

Registered against `Bash`. Covers the three gaps the credential chain cannot:

- **`gh` does not read gitconfig at all.** Every `gh pr create`, `gh issue`,
  `gh api` call — including all of the epic plugin's ProjectV2 traffic —
  would keep using the personal token. The hook rewrites these via
  `updatedInput` to carry `GH_TOKEN=<installation token>`. This is the single
  biggest reason the feature needs a hook rather than just configuration.
- **Bypass attempts** — `-c credential.helper=…`, inline
  `https://<token>@github.com/…`, `GIT_SSH_COMMAND=…`, and
  `git remote set-url` back to an SSH URL.
- **Self-healing and audit** — if `GIT_CONFIG_GLOBAL` is missing from the
  environment (subagent, alternate entry point) the hook re-injects it rather
  than failing open, and every decision plus the identity actually used is
  appended to `~/.claude/github-app/audit.log`, so "did that push go out as
  me or as the bot?" has an answer.

`updatedInput` support was verified present in the installed Claude Code
2.1.263 binary before committing to this approach. Its exact contract, from
the hooks reference: it sits under `hookSpecificOutput` alongside
`hookEventName: "PreToolUse"`, and it **replaces the entire input object**
rather than merging into it. The hook must therefore echo back every field
of the Bash input it did not change — `description`, `timeout`,
`run_in_background` — or those are silently dropped. Pair it with
`permissionDecision: "allow"`.

### 6. Attribution suppression (settings, not instruction)

The operator's standing rule is that no commit message or PR body may carry
an AI-attribution annotation. Today that is enforced only by an instruction
in `CLAUDE.md`, competing against a harness system-reminder that actively
tells the agent to append `Co-Authored-By:` and a "Generated with Claude
Code" footer — an instruction-following contest that the rule will
eventually lose.

Claude Code exposes settings that remove the behaviour structurally:

```json
"attribution": { "commit": "", "pr": "" }
```

`attribution.commit` set to an empty string hides the commit trailer
entirely; the PR key does the same for the pull-request footer. This belongs
in the same PR as the switch-on, because it is the same kind of change:
replacing "the agent is asked to comply" with "the agent cannot do
otherwise", which is the entire point of this piece of work.

### 5. Provisioning — `gh-app/scripts/provision.py`

Uses the GitHub App Manifest flow so registration is one click rather than a
long settings form the operator has to fill in correctly:

1. Serve a local page that POSTs a manifest to
   `https://github.com/organizations/getvoicify/settings/apps/new?state=<nonce>`.
2. GitHub redirects back to `http://localhost:<port>/callback?code=…`.
3. Exchange with `POST /app-manifests/{code}/conversions`, which returns
   `id`, `slug`, `pem` and `webhook_secret`.
4. Write the key to `~/.claude/github-app/voicify-adamu.private-key.pem`
   (0600) and `config.json` (0600).

The whole handshake must complete within one hour, and `state` is verified on
callback to prevent a crafted response injecting a foreign app's credentials.

## Adversarial review findings (2026-09-06)

Reviewed on Opus after Fable returned HTTP 429 (out of credits). Findings
below were reproduced locally against git 2.50.1 / gh 2.65.0 unless marked
otherwise.

### Confirmed, and they change the design

**`gh` erases the credential chain on every git operation it drives.**
`gh`'s `AuthenticatedCommand` shells out to git with `-c credential.helper=`
followed by `-c credential.<host>.helper=!"gh" auth git-credential`.
Command-line config outranks every file, so the empty reset wipes our entire
chain before it is consulted. Reproduced end to end: baseline resolves to the
App token; with gh's two `-c` flags it resolves to the personal token. That
means `gh repo clone`, `gh pr checkout`, `gh repo sync`, `gh pr merge` and
`gh release create` would all authenticate as the operator, silently — the
precise "configured perfectly, never used" failure this design names as its
dominant risk.

This is not a flaw in the credential chain; it is proof the hook is
load-bearing rather than belt-and-braces. Setting `GH_TOKEN` fixes both
halves at once: `gh`'s own API calls use it, and `gh auth git-credential`
then serves *that* token to the git operations gh drives. Verification must
include a real `gh pr checkout` followed by a push.

**A bare `GH_TOKEN=…` prefix does not survive compound commands.**
Reproduced: `GH_TOKEN=X cd /tmp && sh -c 'echo $GH_TOKEN'` prints nothing —
the assignment binds only to `cd`. Since `cd <dir> && gh pr create` is an
extremely common shape, the naive rewrite would run `gh` with the personal
token *and log a success*. The hook must emit `export GH_TOKEN=…; <original>`
rather than prefixing.

**Soft fallback does not cover permission failures.** Fall-through happens
only when a helper produces empty output. Once our helper returns a token,
a subsequent 403 — pushing a `.github/workflows/` change without the
Workflows permission, or an SSO-gated org — is a hard failure with no second
chance. "Falls back to personal credentials" is therefore true for *App not
installed* and false for *App installed but not permitted*. Stated here
rather than fixed: recovering would mean re-running the operation, which the
credential protocol gives us no hook for.

### Confirmed, and the design was already right

- The empty `helper =` reset genuinely works and is load-bearing: remove that
  one line and the personal helper runs first and wins.
- The feared `[include]` ordering trap is **not** real. Include-first yields
  `[personal, "", app, personal]`, and the reset clears the personal entry.
  Even include-*last* only appends the personal helper after ours, so it never
  preempts. `core.autocrlf` / `core.editor` are correctly restored and the
  Claude-scoped `[user]` correctly overrides the included one.
- `insteadOf` **does** apply to `git push`, confirmed via `GIT_TRACE`.
  `pushInsteadOf` is not needed.
- `path=` arrives with a `.git` suffix — already handled in PR 1.
- Helper output is already all-or-nothing, which matters: a helper emitting
  only `username` caused git to take *both* fields from the next helper.

### Accepted smaller fixes

- Add a generic `[credential] helper =` reset alongside the URL-scoped one, in
  case an unscoped helper is ever added to `~/.gitconfig`.
- `gist.github.com` keeps the personal helper. Intended, now stated.
- Request `repositories: [repo]` when minting, narrowing a token from
  whole-installation to the single repo. Ships as its own small slice.
- The audit log must redact tokens and be created 0600 — logging a rewritten
  command line would otherwise write `GH_TOKEN=…` straight to disk.

## PR sequence

Mechanism lands before behaviour; the diff that actually changes what
credentials are used is last and tiny.

1. **Broker + credential helper** — inert, wired to nothing.
2. **Provisioning** — creates the App; still changes no git behaviour.
3. **Gitconfig generator** — writes the file; nothing references it yet.
4. **The hook** — logic plus `hooks.json`; not yet enabled.
5. **Switch it on** — `settings.json` `env` + hook registration. The one
   risky diff, roughly six lines, trivially revertible.
6. **Docs + marketplace entry.**

## Testing

Every test is hermetic: no network, no real GitHub. `urllib.request.urlopen`
is patched; a throwaway RSA key is generated per-test with `openssl genrsa`
and the produced JWT is verified with `openssl dgst -verify`, so signing is
genuinely exercised rather than mocked away.

The cases that matter most are the ones where a bug would be invisible:
cache reuse versus re-mint at the five-minute boundary, cache file
permissions, and above all that **every** broker failure mode produces empty
output and exit 0 from the credential helper. A regression there either
bricks git everywhere or, worse, silently falls back to personal credentials
while appearing to work.

## Risks

- **Silent non-use.** The dominant failure mode is the App being correctly
  configured but bypassed — an SSH remote that escaped rewriting, or a `gh`
  invocation the hook did not match. The audit log exists specifically so
  this is detectable; verification must include an end-to-end push whose
  authorship is confirmed on GitHub, not merely a green test suite.
- **Fallback masks breakage.** Soft fallback means a broken broker looks like
  normal operation. Mitigated by stderr diagnostics and the audit log
  recording which identity served each request.
- **Org installation scope.** The App is installed per-repo in `getvoicify`;
  anything else falls back by design. Repos are not auto-enrolled.
