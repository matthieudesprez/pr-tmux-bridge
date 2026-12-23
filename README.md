# pr-tmux-bridge

Jump from a GitHub PR (in the browser) to its tmux session. If no session
exists for the PR's branch, the same click spawns a worktree + tmux session via
a provisioning command you configure, and shows its progress in tmux meanwhile.

![The tmux button on a GitHub PR header, dot green because a session exists](docs/button.png)

The injected `● tmux` button sits in the PR header. The dot shows status at a
glance: green = a session exists for the branch (click to jump), grey = none
(click to spawn one).

## Pieces

- `daemon/pr_tmux_bridge.py` — localhost HTTP daemon (Python 3, stdlib only)
- `userscript/pr-tmux-bridge.user.js` — Tampermonkey/Violentmonkey userscript
  that injects a `→ tmux` button on GitHub PR pages
- `launchd/be.lizy.pr-tmux-bridge.plist` — launchd template (substituted by
  `install.sh`)
- `install.sh` — installs the launchd agent
- `scripts/create-worktree.sh` — reference provisioning command (see below)

## Install (macOS)

```bash
./install.sh
```

Then install the userscript by opening the daemon's self-hosted copy (which
bakes in the auth token):

```bash
open 'http://127.0.0.1:47811/userscript.js'
```

Tampermonkey will prompt to confirm the install. Open any GitHub PR and the
`● tmux` button should appear next to the PR title.

Do **not** hand-paste `userscript/pr-tmux-bridge.user.js`: its token is a
`__TOKEN__` placeholder and the daemon will reject it with 401. Always install
from the daemon URL. Tampermonkey auto-updates from the same URL (`@updateURL`),
so future versions land with one "Check for userscript updates" click.

## Uninstall

```bash
./install.sh --uninstall
```

## How it works

1. Userscript injects a button on `github.com/*/*/pull/*` pages and queries
   `/status` to color the dot.
   While a spawn is running it polls, so the dot turns green once the session
   is ready. A red dot means the last spawn failed, its tooltip says why.
2. Click → `GET /open-pr/<owner>/<repo>/<num>`. That single request does
   everything, there is no confirmation step.
3. Daemon takes the PR's head branch from its cache. `/status` fills it on page
   load through `gh pr view`; entries expire after an hour, and a miss asks `gh`.
4. Daemon looks up a matching session by scanning `tmux list-sessions` and
   reading the git `HEAD` of each session's checkout. This finds the session
   whatever its name is and however it was made.
5. If found: `tmux switch-client` to it + activate the terminal app.
   If no client is attached: open a new terminal window running `tmux attach`.
6. If not found: the same, with a placeholder session (next section). The
   request ends there and the daemon provisions in the background: it
   fast-forwards the local branch to `origin/<branch>`, then runs the configured
   create command.

### Placeholder session

`opening <branch>` is a small tmux session that shows the current step and the
live output of the create command.

- When the real session is ready, every client still on the placeholder moves to
  it and the placeholder goes away. A client you moved elsewhere in the meantime
  stays where it is.
- When something fails, the error stays in the placeholder until you close it
  with `Ctrl-C`. Clicking the button again retries in the same place.
- Clicking again while the branch is being provisioned goes back to the
  placeholder.
- Closing the placeholder does not stop the provisioning.
- A create command that runs for more than 10 minutes is stopped.
- A branch name that starts with `-` or contains `#(` or `#{` is refused, because
  git, tmux or the create command could run it as a flag or a command.

## Slack threads

On `app.slack.com`, two places open a thread's session:

- the hover toolbar of a message gets a terminal icon left of `⋮`, green when
  the thread already has a session
- the message menu (the `⋮` button or a right click) gets a `● tmux` entry
  under "Copy link", with the same status dot

Clicking either jumps to that session, or spawns one behind a placeholder:

- the session opens in the clone of `SLACK_REPO`, on a new branch named
  `slack/<first words of the message>-<thread microseconds>`
- `SLACK_CREATE_COMMAND` provisions it; `{prompt}` is replaced by
  `SLACK_PROMPT`, which hands Claude the thread permalink, channel id and
  `thread_ts` (`\n` in the config file is a newline)
- the daemon tags the session with the tmux user option `@slack_thread`, so
  later clicks find it again; the tag lives as long as the tmux server

Example:

```
SLACK_REPO=lizy-lab/lizy-backend
SLACK_CREATE_COMMAND=sarj create {branch} --no-attach --args {prompt}
```

Both are built by cloning Slack's own "Copy link" item and `⋮` button, so a
Slack markup change can hide them; the thread id itself comes from the message's timestamp
link.

## Provisioning command

`CREATE_COMMAND` (in the config file) is what spawns the worktree + tmux
session — there's no built-in default. It runs with cwd set to the repo root;
the tokens `{branch}` and `{repo_root}` are substituted as whole argv elements
after `shlex.split` (no shell, so a branch name can't be interpreted as a
command). The other settings are exported to it as `PR_TMUX_BRIDGE_*` env vars.

`install.sh` seeds it with the bundled reference script, which does
`git worktree add` + `tmux new-session`:

```
CREATE_COMMAND=/abs/path/scripts/create-worktree.sh {branch}
```

Swap it for any worktree manager — anything that provisions a checkout on
`{branch}` and starts a tmux session in it works; the daemon just polls until a
session for the branch appears.

## Repo resolution

`/spawn` needs the PR's local clone. It's resolved in order:

1. the `REPOS` override map
2. `<root>/<repo>` by convention (for each `WORKSPACE` search root)
3. a scan of each search root matching the clone's `origin` remote URL against
   `owner/repo` — so it works even when the local folder name differs from the
   GitHub repo name

## Security

The daemon binds to `127.0.0.1` only. All endpoints except `/health` and
`/userscript.js` require an `X-PR-Tmux-Token` header matching the secret in
`~/.config/pr-tmux-bridge/token` (generated on first run, mode 0600). The
daemon injects that token into the userscript when serving `/userscript.js`.
Requests with a non-loopback `Host` header are rejected (DNS-rebinding
defense), and CORS preflights are denied (the userscript uses
`GM.xmlHttpRequest`, which bypasses CORS, so a preflight only ever comes from a
cross-site `fetch` probe).

## Configuration

All settings live in `~/.config/pr-tmux-bridge/config` as `KEY=value` lines
(`#` starts a comment), each overridable by an env var `PR_TMUX_BRIDGE_<KEY>`.
The file is read live, so edits take effect without restarting the daemon — no
launchd plist editing. `install.sh` seeds it on first install.

| Key | Default | Purpose |
|---|---|---|
| `CREATE_COMMAND` | (none) | command that provisions a worktree + tmux session (see above) |
| `TERMINAL_APP` | `Ghostty` | terminal app to focus / spawn |
| `WORKSPACE` | `~/workspace` | search root(s) for clones (`os.pathsep`-separated) |
| `WORKTREE_BASE` | `~/wt` | worktree location for `scripts/create-worktree.sh` |
| `REPOS` | `{}` | JSON map `{"owner/repo": "/path/to/clone"}` for clones not found otherwise |
| `SLACK_REPO` | (none) | `owner/repo` a Slack thread session opens in |
| `SLACK_CREATE_COMMAND` | `CREATE_COMMAND` | provisions a Slack thread session; may use `{prompt}` |
| `SLACK_PROMPT` | (built in) | first message for Claude; `{permalink}`, `{channel}`, `{thread_ts}`, `{name}` |

## Endpoints

| Method | Path | Auth | Returns |
|---|---|---|---|
| GET | `/health` | no | `{ok: true}` |
| GET | `/userscript.js` | no | userscript with token injected |
| GET | `/status/<owner>/<repo>/<num>` | yes | `{found, branch, session, spawning, error}` (read-only) |
| GET | `/open-pr/<owner>/<repo>/<num>` | yes | `{found, branch, session?, spawning?}` (+ attaches or spawns) |
| GET | `/spawn/<owner>/<repo>/<branch>` | yes | same as `/open-pr`, for a branch name |
| GET | `/slack/status/<channel>/<thread_ts>` | yes | `{found, session, spawning, error}` (read-only) |
| GET | `/slack/open/<channel>/<thread_ts>?slug=&permalink=` | yes | same as `/open-pr`, for a Slack thread |

`/open-pr`, `/spawn` and `/slack/open` answer 200 when they jumped to an existing
session, and 202 with `spawning: true` when the client is on a placeholder.
Errors that happen while spawning show up in the placeholder and in the `error`
field of the status endpoints.

## Tests

```bash
python3 -m unittest discover tests
```

They run the daemon against a private tmux server and a throwaway git repo. To
try a daemon by hand next to the installed one, set `PR_TMUX_BRIDGE_PORT`.

## Portability

macOS-only today. The portable bits (userscript, daemon HTTP, gh/tmux/git
shell-outs) are isolated; the OS-specific bits (`focus_terminal`,
`show_session` when no client, launchd plist) are confined to small
functions and can be swapped for Linux (`wmctrl`/`gnome-terminal` + systemd
user unit) or Windows (`wt.exe` + Task Scheduler) later.
