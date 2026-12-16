#!/usr/bin/env python3
"""Localhost daemon that bridges GitHub PRs to tmux worktree sessions.

Endpoints (GET, JSON responses):
    /health                                  -> {"ok": true} (unauthenticated)
    /userscript.js                           -> the userscript, token injected (unauthenticated)
    /status/<owner>/<repo>/<number>          -> {found, branch} read-only, no side effects
    /open-pr/<owner>/<repo>/<number>         -> resolve PR branch, attach to tmux if found
    /spawn/<owner>/<repo>/<branch>           -> create worktree + tmux session, then attach
    /slack/status/<channel>/<thread_ts>      -> {found, session} for a Slack thread, read-only
    /slack/open/<channel>/<thread_ts>        -> attach to the thread's session, or spawn one first
                                                (query: slug, permalink)


All endpoints except /health and /userscript.js require the X-PR-Tmux-Token header.

Settings come from ~/.config/pr-tmux-bridge/config (KEY=value lines), each overridable by an
env var PR_TMUX_BRIDGE_<KEY>. The key one is CREATE_COMMAND: the command that provisions a
worktree + session, run with cwd set to the repo root, with {branch}/{repo_root} substituted
as whole argv tokens (no shell). A reference implementation ships in scripts/create-worktree.sh.

Stdlib only. Run with: python3 pr_tmux_bridge.py
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

PORT = 47811
CONFIG_DIR = os.path.expanduser("~/.config/pr-tmux-bridge")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config")
TOKEN_PATH = os.path.join(CONFIG_DIR, "token")
USERSCRIPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "userscript", "pr-tmux-bridge.user.js")
ALLOWED_HOSTS = frozenset({f"127.0.0.1:{PORT}", f"localhost:{PORT}"})
TOKEN_HEADER = "X-PR-Tmux-Token"
# Settings resolved per request via setting(); these are the built-in defaults.
SETTING_DEFAULTS = {
    "CREATE_COMMAND": "",  # no built-in default; must be configured to spawn
    "TERMINAL_APP": "Ghostty",
    "WORKSPACE": "~/workspace",  # os.pathsep-separated search roots
    "WORKTREE_BASE": "~/wt",  # consumed by the create command, not the daemon
    "REPOS": "{}",  # JSON map {"owner/repo": "/path/to/clone"}
    "SLACK_REPO": "",  # owner/repo that a Slack thread session opens in
    "SLACK_CREATE_COMMAND": "",  # falls back to CREATE_COMMAND; may use {prompt}
    "SLACK_PROMPT": (
        "#sarj name={name}\\n"
        "Read the Slack thread {permalink} (channel {channel}, thread_ts {thread_ts}) with the Slack read "
        "tools. Summarize what it reports or asks, check the code it touches, and propose what to do next. "
        "Do not post anything to Slack."
    ),
}
SLACK_THREAD_OPTION = "@slack_thread"
SLACK_CHANNEL_PATTERN = re.compile(r"^[A-Z0-9]{6,20}$")
SLACK_TS_PATTERN = re.compile(r"^\d{10}\.\d{6}$")
SLACK_PERMALINK_PATTERN = re.compile(
    r"^https://[a-z0-9-]+\.slack\.com/archives/[A-Z0-9]+/p\d{16}(\?thread_ts=\d{10}\.\d{6}(&cid=[A-Z0-9]+)?)?$"
)
LOG = logging.getLogger("pr-tmux-bridge")


class BranchNotFound(Exception):
    """The branch exists neither on origin nor locally, so no worktree can be built for it."""

    def __init__(self, branch: str, detail: str = "") -> None:
        super().__init__(f"branch not found: {branch}")
        self.branch = branch
        self.detail = detail


def _read_config_file() -> dict[str, str]:
    """Parse the config file (KEY=value lines, # comments). Empty dict if absent."""
    values: dict[str, str] = {}
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                values[key.strip()] = val.strip()
    return values


def setting(key: str) -> str:
    """Resolve a setting: env PR_TMUX_BRIDGE_<key> > config file <key> > built-in default.

    Read live so edits to the config file take effect without restarting the daemon.
    """
    env = os.environ.get(f"PR_TMUX_BRIDGE_{key}")
    if env is not None and env.strip():
        return env.strip()
    file_val = _read_config_file().get(key)
    if file_val is not None and file_val.strip():
        return file_val.strip()
    return SETTING_DEFAULTS.get(key, "")


def load_or_create_token() -> str:
    """Read the shared secret from TOKEN_PATH, generating it (0600) on first run."""
    if os.path.exists(TOKEN_PATH):
        with open(TOKEN_PATH, encoding="utf-8") as handle:
            existing = handle.read().strip()
        if existing:
            return existing
    os.makedirs(os.path.dirname(TOKEN_PATH), exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token)
    return token


TOKEN = load_or_create_token()


def load_create_command() -> str | None:
    """The configured provisioning command, or None if unset."""
    return setting("CREATE_COMMAND") or None


def search_roots() -> list[str]:
    """Expanded list of roots to look for local clones under."""
    return [os.path.expanduser(part) for part in setting("WORKSPACE").split(os.pathsep) if part]


def repo_overrides() -> dict[str, str]:
    """Parsed REPOS map, or empty dict on bad JSON."""
    try:
        return json.loads(setting("REPOS"))
    except json.JSONDecodeError:
        return {}


def create_command_env() -> dict[str, str]:
    """Subprocess env for the create command: config settings exported as PR_TMUX_BRIDGE_*.

    Lets the create command (e.g. scripts/create-worktree.sh) read settings like
    WORKTREE_BASE from the config file even when the daemon runs under launchd.
    """
    env = dict(os.environ)
    for key in SETTING_DEFAULTS:
        env[f"PR_TMUX_BRIDGE_{key}"] = setting(key)
    return env


def _run(
    cmd: list[str], check: bool = True, cwd: str | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=check, cwd=cwd, env=env)


def resolve_pr_branch(owner: str, repo: str, number: int) -> str:
    """Return the head branch name of a PR via gh."""
    result = _run(["gh", "pr", "view", str(number), "-R", f"{owner}/{repo}", "--json", "headRefName"])
    return json.loads(result.stdout)["headRefName"]


def _list_tmux_sessions() -> list[tuple[str, str]]:
    """Return [(session_name, session_path), ...] from tmux, or [] if no server."""
    result = _run(["tmux", "list-sessions", "-F", "#{session_name}\t#{session_path}"], check=False)
    if result.returncode != 0:
        return []
    pairs = []
    for line in result.stdout.splitlines():
        name, _, path = line.partition("\t")
        if name:
            pairs.append((name, path))
    return pairs


def find_session_for_branch(branch: str) -> str | None:
    """Return the tmux session whose cwd is a git checkout on `branch`, or None.

    Scanning real tmux sessions (rather than asking a worktree manager) means the
    returned name is exactly what tmux knows it as, including any emoji prefix, so it
    can be handed straight to `tmux switch-client -t`.
    """
    for name, path in _list_tmux_sessions():
        if not path:
            continue
        head = _run(["git", "-C", path, "rev-parse", "--abbrev-ref", "HEAD"], check=False)
        if head.returncode == 0 and head.stdout.strip() == branch:
            return name
    return None


def has_attached_client() -> bool:
    result = _run(["tmux", "list-clients", "-F", "#{client_name}"], check=False)
    return result.returncode == 0 and bool(result.stdout.strip())


def focus_terminal() -> None:
    subprocess.run(
        ["osascript", "-e", f'tell application "{setting("TERMINAL_APP")}" to activate'],
        check=False,
    )


def session_exists(session: str) -> bool:
    """True if tmux knows a session by exactly this name (`=` disables prefix matching)."""
    return _run(["tmux", "has-session", "-t", f"={session}"], check=False).returncode == 0


def attach_session(session: str, branch: str | None = None) -> str:
    """Switch the attached tmux client to `session`, or spawn a new terminal window if none.

    Returns the session name actually targeted. A provisioner may rename the session just
    after creating it (e.g. prefixing a status dot), so a name captured moments earlier can
    already be stale; when `branch` is given we re-resolve rather than silently failing to
    switch. Names are passed with a `=` prefix so tmux matches them exactly instead of
    falling back to prefix/glob matching onto some other session.
    """
    if branch and not session_exists(session):
        refreshed = find_session_for_branch(branch)
        if refreshed:
            LOG.info("session %r was renamed to %r; attaching to the current name", session, refreshed)
            session = refreshed
    if has_attached_client():
        _run(["tmux", "switch-client", "-t", f"={session}"], check=False)
        focus_terminal()
        return session
    # No attached client: open a new terminal window running `tmux attach`.
    subprocess.run(
        ["open", "-na", setting("TERMINAL_APP"), "--args", "-e", f"tmux attach -t {shlex.quote(session)}"],
        check=False,
    )
    return session


def read_pr_status(owner: str, repo: str, number: int) -> tuple[str, str | None]:
    """Read-only: return (branch, session_or_none) for a PR. No side effects."""
    branch = resolve_pr_branch(owner, repo, number)
    return branch, find_session_for_branch(branch)


def _is_git_repo(path: str) -> bool:
    return os.path.isdir(os.path.join(path, ".git"))


def _origin_slug(path: str) -> tuple[str, str] | None:
    """Parse (owner, repo) from a clone's origin remote URL, or None."""
    result = _run(["git", "-C", path, "remote", "get-url", "origin"], check=False)
    if result.returncode != 0:
        return None
    match = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", result.stdout.strip())
    return (match.group(1), match.group(2)) if match else None


def find_repo_root(owner: str, repo: str) -> str | None:
    """Resolve a local clone path for owner/repo.

    Order: explicit override map, then <root>/<repo> by convention, then a scan of each
    search root matching the clone's `origin` URL (handles dir name != repo name).
    """
    overrides = repo_overrides()
    key = f"{owner}/{repo}"
    if key in overrides:
        path = os.path.expanduser(overrides[key])
        return path if _is_git_repo(path) else None

    roots = search_roots()
    for root in roots:
        candidate = os.path.join(root, repo)
        if _is_git_repo(candidate):
            return candidate

    for root in roots:
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir() and _is_git_repo(entry.path) and _origin_slug(entry.path) == (owner, repo):
                return entry.path
    return None


def _worktree_path_for_branch(repo_root: str, branch: str) -> str | None:
    """Path of the worktree (main or linked) that has `branch` checked out, or None."""
    result = _run(["git", "-C", repo_root, "worktree", "list", "--porcelain"], check=False)
    if result.returncode != 0:
        return None
    current: str | None = None
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            current = line[len("worktree ") :]
        elif line == f"branch refs/heads/{branch}":
            return current
    return None


def _ref_exists(repo_root: str, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", repo_root, "show-ref", "--verify", "--quiet", ref], check=False
        ).returncode
        == 0
    )


def ensure_local_branch_tracks_remote(repo_root: str, branch: str) -> None:
    """Make sure `repo_root` has a local branch named `branch`, synced to origin when possible.

    Runs before the create command so that a `git worktree add <branch>` checks out the
    PR's actual commits. Without an existing local branch, a provisioner may instead create
    a fresh branch off the default base (e.g. origin/main), losing the PR's work.

    - Fetches origin/<branch> to refresh the remote tracking ref. A failing fetch is not
      fatal: a merged PR usually has its remote branch deleted, yet the local branch and
      remote-tracking ref still hold the commits, which is all a respawn needs.
    - Creates a local branch if missing, from origin/<branch> when that ref is available.
    - Fast-forwards an existing local branch only if it's strictly an ancestor of
      origin/<branch> (never overwrites diverged local work), and only when the fetch
      succeeded, since a stale tracking ref is not something to sync to.
    - When the branch is already checked out in a worktree, git refuses `git branch -f`,
      so we fast-forward inside that worktree via `git merge --ff-only` instead. This is
      done tolerantly: a dirty or diverged worktree leaves the existing checkout untouched
      rather than aborting the spawn (the create command will still attach a session to it).

    Raises BranchNotFound when neither the remote nor any local ref can supply the branch.
    """
    fetch = _run(["git", "-C", repo_root, "fetch", "origin", branch], check=False)
    remote_available = fetch.returncode == 0
    if not remote_available:
        LOG.info(
            "could not fetch origin/%s (%s); falling back to local refs",
            branch,
            (fetch.stderr or "").strip(),
        )
    local_exists = _ref_exists(repo_root, f"refs/heads/{branch}")
    if not local_exists:
        if not _ref_exists(repo_root, f"refs/remotes/origin/{branch}"):
            raise BranchNotFound(branch, (fetch.stderr or "").strip())
        subprocess.run(
            ["git", "-C", repo_root, "branch", "--track", branch, f"origin/{branch}"],
            capture_output=True,
            text=True,
            check=True,
        )
        return
    if not remote_available:
        return
    local_is_ancestor = (
        subprocess.run(
            ["git", "-C", repo_root, "merge-base", "--is-ancestor", branch, f"origin/{branch}"],
            check=False,
        ).returncode
        == 0
    )
    if not local_is_ancestor:
        return
    worktree_path = _worktree_path_for_branch(repo_root, branch)
    if worktree_path:
        # Branch is checked out somewhere; `git branch -f` would fail. Fast-forward in place.
        result = _run(
            ["git", "-C", worktree_path, "merge", "--ff-only", f"origin/{branch}"], check=False
        )
        if result.returncode != 0:
            LOG.warning(
                "could not fast-forward worktree %s to origin/%s: %s",
                worktree_path,
                branch,
                (result.stderr or "").strip(),
            )
        return
    subprocess.run(
        ["git", "-C", repo_root, "branch", "-f", branch, f"origin/{branch}"],
        capture_output=True,
        text=True,
        check=True,
    )


def build_create_argv(command: str, branch: str, repo_root: str, prompt: str = "") -> list[str]:
    """Split `command` and substitute {branch}/{repo_root}/{prompt} inside argv tokens (no shell)."""
    return [
        token.replace("{branch}", branch).replace("{repo_root}", repo_root).replace("{prompt}", prompt)
        for token in shlex.split(command)
    ]


def start_session_in_worktree(worktree_path: str, branch: str) -> str | None:
    """Start a detached tmux session in an existing worktree, returning its name.

    Used when a worktree already exists but its tmux session is gone. The session name is
    derived from the branch; the daemon finds sessions by checkout path (not name), so this
    name need not match whatever convention the provisioner uses.
    """
    name = branch.replace("/", "-")
    _run(["tmux", "new-session", "-d", "-s", name, "-c", worktree_path], check=False)
    return find_session_for_branch(branch)


def _poll_for_session(branch: str, timeout_s: float) -> str | None:
    """Poll until a tmux session for `branch` appears, or the timeout elapses.

    A provisioner may register the tmux session asynchronously after creating the worktree,
    so the session isn't guaranteed to exist the instant the create command returns.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        session = find_session_for_branch(branch)
        if session:
            return session
        time.sleep(0.3)
    return None


def create_session(command: str, repo_root: str, branch: str, timeout_s: float = 8.0) -> str | None:
    """Provision a worktree + tmux session for `branch`, returning the tmux session name.

    Runs `command` with cwd=repo_root, then polls until the session shows up.

    When a worktree for `branch` already exists but its tmux session is gone, the command is
    still run so an idempotent provisioner (e.g. `sarj create ... --reuse-existing`) rebuilds
    the configured session layout instead of a bare one. If the provisioner is not idempotent
    and errors on the existing worktree, the daemon falls back to starting a bare session in
    that worktree so the spawn still succeeds.
    """
    ensure_local_branch_tracks_remote(repo_root, branch)
    existing_worktree = _worktree_path_for_branch(repo_root, branch)
    if existing_worktree:
        session = find_session_for_branch(branch)
        if session:
            return session
        try:
            _run(build_create_argv(command, branch, repo_root), cwd=repo_root, env=create_command_env())
        except subprocess.CalledProcessError as exc:
            LOG.info(
                "create command did not handle existing worktree (%s); starting a bare session",
                (exc.stderr or "").strip(),
            )
            return start_session_in_worktree(existing_worktree, branch)
        return _poll_for_session(branch, timeout_s) or start_session_in_worktree(existing_worktree, branch)
    _run(build_create_argv(command, branch, repo_root), cwd=repo_root, env=create_command_env())
    return _poll_for_session(branch, timeout_s)


def slack_thread_key(channel: str, thread_ts: str) -> str:
    return f"{channel}/{thread_ts}"


def find_session_for_slack_thread(thread_key: str) -> str | None:
    """Return the tmux session tagged with this Slack thread, or None.

    The tag is a tmux user option set on the session at spawn time. It survives the renames a
    provisioner applies (status emoji prefixes) and dies with the tmux server.
    """
    result = _run(
        [
            "tmux",
            "list-sessions",
            "-F",
            f"#{{session_name}}\t#{{{SLACK_THREAD_OPTION}}}",
        ],
        check=False,
    )
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        name, _, tag = line.partition("\t")
        if name and tag == thread_key:
            return name
    return None


def slack_branch_name(slug: str, thread_ts: str) -> str:
    """Branch for a thread session: a readable slug plus the thread's microseconds for uniqueness."""
    words = re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-")[:40].strip("-") or "thread"
    return f"slack/{words}-{thread_ts.split('.')[1]}"


def build_slack_prompt(branch: str, channel: str, thread_ts: str, permalink: str) -> str:
    template = setting("SLACK_PROMPT").replace("\\n", "\n")
    return template.format(
        name=branch.removeprefix("slack/"),
        permalink=permalink or "(no permalink)",
        channel=channel,
        thread_ts=thread_ts,
    )


def spawn_slack_session(repo_root: str, branch: str, prompt: str, thread_key: str) -> str | None:
    """Provision a session for a Slack thread on a new branch, then tag it with the thread."""
    command = setting("SLACK_CREATE_COMMAND") or load_create_command() or ""
    session = find_session_for_branch(branch)
    if not session:
        _run(
            build_create_argv(command, branch, repo_root, prompt),
            cwd=repo_root,
            env=create_command_env(),
        )
        session = _poll_for_session(branch, timeout_s=8.0)
    if session:
        _run(
            [
                "tmux",
                "set-option",
                "-t",
                f"={session}",
                SLACK_THREAD_OPTION,
                thread_key,
            ],
            check=False,
        )
    return session


class Handler(BaseHTTPRequestHandler):
    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _valid_host(self) -> bool:
        """Reject requests whose Host isn't loopback (defends against DNS rebinding)."""
        return self.headers.get("Host", "") in ALLOWED_HOSTS

    def _authorized(self) -> bool:
        supplied = self.headers.get(TOKEN_HEADER, "")
        return bool(supplied) and hmac.compare_digest(supplied, TOKEN)

    def do_OPTIONS(self) -> None:  # noqa: N802
        # Only the userscript (via GM.xmlHttpRequest, which bypasses CORS) talks to us.
        # A browser preflight here means a plain cross-site fetch is probing us — deny it
        # by responding without any Access-Control-Allow-* grant.
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path

        # Unauthenticated endpoints.
        if path == "/health":
            self._json(200, {"ok": True})
            return
        if path == "/userscript.js":
            self._serve_userscript()
            return

        # Everything below is authenticated and loopback-only.
        if not self._valid_host():
            self._json(403, {"error": "forbidden host"})
            return
        if not self._authorized():
            self._json(401, {"error": "missing or invalid token"})
            return

        match = re.match(r"^/status/([^/]+)/([^/]+)/(\d+)$", path)
        if match:
            self._status(match.group(1), match.group(2), int(match.group(3)))
            return

        match = re.match(r"^/open-pr/([^/]+)/([^/]+)/(\d+)$", path)
        if match:
            self._open_pr(match.group(1), match.group(2), int(match.group(3)))
            return

        match = re.match(r"^/spawn/([^/]+)/([^/]+)/(.+)$", path)
        if match:
            self._spawn(match.group(1), match.group(2), unquote(match.group(3)))
            return

        match = re.match(r"^/slack/(status|open)/([^/]+)/([^/]+)$", path)
        if match:
            self._slack(
                match.group(1),
                match.group(2),
                match.group(3),
                parse_qs(urlparse(self.path).query),
            )
            return

        self._json(404, {"error": "not found"})

    def _serve_userscript(self) -> None:
        try:
            with open(USERSCRIPT_PATH, encoding="utf-8") as handle:
                source = handle.read()
        except OSError as exc:
            self._json(500, {"error": "userscript not found", "detail": str(exc)})
            return
        body = source.replace("__TOKEN__", TOKEN).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _status(self, owner: str, repo: str, number: int) -> None:
        try:
            branch, session = read_pr_status(owner, repo, number)
        except subprocess.CalledProcessError as exc:
            self._json(502, {"error": "gh pr view failed", "stderr": exc.stderr})
            return
        self._json(200, {"found": bool(session), "branch": branch, "session": session})

    def _open_pr(self, owner: str, repo: str, number: int) -> None:
        try:
            branch, session = read_pr_status(owner, repo, number)
        except subprocess.CalledProcessError as exc:
            self._json(502, {"error": "gh pr view failed", "stderr": exc.stderr})
            return
        if session:
            session = attach_session(session, branch)
            self._json(200, {"found": True, "branch": branch, "session": session})
        else:
            self._json(200, {"found": False, "branch": branch})

    def _spawn(self, owner: str, repo: str, branch: str) -> None:
        command = load_create_command()
        if not command:
            self._json(
                400,
                {
                    "error": "no create command configured",
                    "hint": (
                        "set PR_TMUX_BRIDGE_CREATE_COMMAND or write the command to "
                        "~/.config/pr-tmux-bridge/create-command"
                    ),
                },
            )
            return
        repo_root = find_repo_root(owner, repo)
        if not repo_root:
            self._json(
                404,
                {
                    "error": "no local clone found",
                    "repo": f"{owner}/{repo}",
                    "searched": search_roots(),
                    "hint": 'set PR_TMUX_BRIDGE_REPOS env var, e.g. {"owner/repo": "/path/to/clone"}',
                },
            )
            return
        try:
            session = create_session(command, repo_root, branch)
        except BranchNotFound as exc:
            LOG.error("cannot spawn %s: %s", exc.branch, exc.detail or "no remote or local ref")
            self._json(
                404,
                {
                    "error": "branch not found on origin or locally",
                    "branch": exc.branch,
                    "detail": exc.detail,
                    "hint": "the remote branch was likely deleted after merge and no local copy remains",
                },
            )
            return
        except subprocess.CalledProcessError as exc:
            LOG.error("create command failed: %s", (exc.stderr or "").strip())
            self._json(502, {"error": "create command failed", "stderr": exc.stderr})
            return
        if not session:
            self._json(500, {"error": "session not found after create", "branch": branch})
            return
        session = attach_session(session, branch)
        self._json(200, {"spawned": True, "branch": branch, "session": session, "repo_root": repo_root})

    def _slack(self, action: str, channel: str, thread_ts: str, query: dict[str, list[str]]) -> None:
        if not SLACK_CHANNEL_PATTERN.match(channel) or not SLACK_TS_PATTERN.match(thread_ts):
            self._json(400, {"error": "invalid channel or thread_ts"})
            return
        thread_key = slack_thread_key(channel, thread_ts)
        session = find_session_for_slack_thread(thread_key)
        if action == "status" or session:
            if session and action == "open":
                session = attach_session(session)
            self._json(200, {"found": bool(session), "session": session})
            return
        self._spawn_slack(channel, thread_ts, query)

    def _spawn_slack(self, channel: str, thread_ts: str, query: dict[str, list[str]]) -> None:
        if not (setting("SLACK_CREATE_COMMAND") or load_create_command()):
            self._json(
                400,
                {
                    "error": "no create command configured",
                    "hint": "set SLACK_CREATE_COMMAND",
                },
            )
            return
        slack_repo = setting("SLACK_REPO")
        owner, _, repo = slack_repo.partition("/")
        repo_root = find_repo_root(owner, repo) if owner and repo else None
        if not repo_root:
            self._json(404, {"error": "no local clone for SLACK_REPO", "repo": slack_repo})
            return
        permalink = query.get("permalink", [""])[0]
        if not SLACK_PERMALINK_PATTERN.match(permalink):
            permalink = ""
        branch = slack_branch_name(query.get("slug", [""])[0], thread_ts)
        prompt = build_slack_prompt(branch, channel, thread_ts, permalink)
        try:
            session = spawn_slack_session(repo_root, branch, prompt, slack_thread_key(channel, thread_ts))
        except subprocess.CalledProcessError as exc:
            LOG.error("create command failed: %s", (exc.stderr or "").strip())
            self._json(502, {"error": "create command failed", "stderr": exc.stderr})
            return
        if not session:
            self._json(500, {"error": "session not found after create", "branch": branch})
            return
        session = attach_session(session, branch)
        self._json(200, {"found": True, "spawned": True, "branch": branch, "session": session})

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        LOG.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    LOG.info("pr-tmux-bridge listening on http://127.0.0.1:%d", PORT)
    LOG.info("create command: %s", load_create_command() or "(none configured)")
    LOG.info("install/update userscript from http://127.0.0.1:%d/userscript.js", PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("shutting down")
        server.server_close()
        sys.exit(0)


if __name__ == "__main__":
    main()
