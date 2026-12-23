#!/usr/bin/env python3
"""Localhost daemon that bridges GitHub PRs to tmux worktree sessions.

Endpoints (GET, JSON responses):
    /health                                  -> {"ok": true} (unauthenticated)
    /userscript.js                           -> the userscript, token injected (unauthenticated)
    /status/<owner>/<repo>/<number>          -> {found, branch, session, spawning, error} read-only
    /open-pr/<owner>/<repo>/<number>         -> attach to the PR's session, or spawn one
    /spawn/<owner>/<repo>/<branch>           -> the same for a branch name
    /slack/status/<channel>/<thread_ts>      -> {found, session, spawning, error} read-only
    /slack/open/<channel>/<thread_ts>        -> attach to the thread's session, or spawn one
                                                (query: slug, permalink)

Spawning answers right away: the tmux client is moved to a placeholder session that shows the
progress, a background thread provisions the real session, then hands the client over to it.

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
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple
from urllib.parse import parse_qs, unquote, urlparse

PORT = int(os.environ.get("PR_TMUX_BRIDGE_PORT", "47811"))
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
PLACEHOLDER_OPTION = "@pr_tmux_placeholder"
COMMAND_TIMEOUT_S = 600
WINDOW_ATTACH_TIMEOUT_S = 10
BRANCH_CACHE_TTL_S = 3600
# A leading dash would be read as a flag by git and the create command. tmux expands #(...) in
# a session name by running it in a shell, and create commands name sessions after the branch.
UNSAFE_BRANCH_PATTERN = re.compile(r"^-|#[({]")
SLACK_CHANNEL_PATTERN = re.compile(r"^[A-Z0-9]{6,20}$")
SLACK_TS_PATTERN = re.compile(r"^\d{10}\.\d{6}$")
SLACK_PERMALINK_PATTERN = re.compile(
    r"^https://[a-z0-9-]+\.slack\.com/archives/[A-Z0-9]+/p\d{16}(\?thread_ts=\d{10}\.\d{6}(&cid=[A-Z0-9]+)?)?$"
)
LOG = logging.getLogger("pr-tmux-bridge")


class ProvisionError(Exception):
    """A spawn failed for a reason worth showing to the user as is."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


class BranchNotFound(ProvisionError):
    """The branch exists neither on origin nor locally, so no worktree can be built for it."""

    def __init__(self, branch: str, detail: str = "") -> None:
        hint = "The remote branch was likely deleted after merge and no local copy remains."
        super().__init__(f"branch {branch} not found on origin or locally", f"{detail}\n{hint}".strip())


class Session(NamedTuple):
    """A tmux session. The id is stable, while the name changes under us (status emojis)."""

    id: str
    name: str
    path: str
    placeholder_key: str
    slack_thread: str


def create_log_file() -> str:
    descriptor, path = tempfile.mkstemp(prefix="pr-tmux-bridge-", suffix=".log")
    os.close(descriptor)
    return path


@dataclass
class Job:
    """One provisioning run, shown live in a placeholder session that tails `log_path`."""

    key: str
    branch: str
    log_path: str = field(default_factory=create_log_file)
    placeholder_id: str | None = None
    window_opened: bool = False
    running: bool = True
    error: str | None = None

    def report(self, text: str) -> None:
        printable = "".join(char for char in text if char.isprintable() or char in "\n\t")
        with open(self.log_path, "a", encoding="utf-8") as log:
            log.write(f"{printable}\n")

    def run(self, argv: list[str], cwd: str) -> None:
        """Run the create command with its output going straight to the placeholder."""
        with open(self.log_path, "ab") as log:
            subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                cwd=cwd,
                env=create_command_env(),
                timeout=COMMAND_TIMEOUT_S,
            )


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()
BRANCH_CACHE: dict[tuple[str, str, int], tuple[str, float]] = {}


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


def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=check, timeout=COMMAND_TIMEOUT_S)


def _tmux(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    """Run tmux. -u keeps emojis and tabs intact in its output when launchd sets no locale."""
    return _run(["tmux", "-u", *args], check=check)


def resolve_pr_branch(owner: str, repo: str, number: int) -> str:
    """Return the head branch name of a PR via gh, and remember it."""
    result = _run(["gh", "pr", "view", str(number), "-R", f"{owner}/{repo}", "--json", "headRefName"])
    branch = json.loads(result.stdout)["headRefName"]
    BRANCH_CACHE[(owner, repo, number)] = (branch, time.time())
    return branch


def cached_pr_branch(owner: str, repo: str, number: int) -> str | None:
    """The remembered head branch of a PR, or None when unknown or expired."""
    branch, resolved_at = BRANCH_CACHE.get((owner, repo, number), (None, 0.0))
    return branch if time.time() - resolved_at < BRANCH_CACHE_TTL_S else None


def forget_branch(branch: str) -> None:
    """Drop a branch from the cache, so that the next click asks gh for the current name."""
    for pr, (cached_branch, _) in list(BRANCH_CACHE.items()):
        if cached_branch == branch:
            BRANCH_CACHE.pop(pr, None)


def _list_tmux_sessions() -> list[Session]:
    """Return every tmux session, or [] if no server."""
    tags = f"#{{{PLACEHOLDER_OPTION}}}\t#{{{SLACK_THREAD_OPTION}}}"
    result = _tmux("list-sessions", "-F", f"#{{session_id}}\t{tags}\t#{{session_name}}\t#{{session_path}}")
    sessions = []
    for line in result.stdout.splitlines():
        session_id, placeholder_key, slack_thread, name, path = line.split("\t", 4)
        sessions.append(Session(session_id, name, path, placeholder_key, slack_thread))
    return sessions


def checked_out_branch(path: str) -> str | None:
    """Branch checked out at `path` (or the closest parent checkout), or None.

    Reads HEAD directly: one git subprocess per session made the lookup slow.
    """
    directory = os.path.realpath(path)
    while not os.path.exists(os.path.join(directory, ".git")):
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent
    git_dir = os.path.join(directory, ".git")
    try:
        if os.path.isfile(git_dir):
            with open(git_dir, encoding="utf-8") as handle:
                git_dir = os.path.join(directory, handle.read().strip().removeprefix("gitdir: "))
        with open(os.path.join(git_dir, "HEAD"), encoding="utf-8") as handle:
            head = handle.read().strip()
    except OSError:
        return None
    prefix = "ref: refs/heads/"
    return head.removeprefix(prefix) if head.startswith(prefix) else None


def find_session_for_branch(branch: str) -> Session | None:
    """Return the tmux session whose cwd is a git checkout on `branch`, or None.

    Scanning real tmux sessions (rather than asking a worktree manager) finds the session
    whatever its name is and however it was made.
    """
    for session in _list_tmux_sessions():
        if session.path and not session.placeholder_key and checked_out_branch(session.path) == branch:
            return session
    return None


def has_attached_client() -> bool:
    return bool(_tmux("list-clients", "-F", "#{client_name}").stdout.strip())


def was_ever_attached(session_id: str) -> bool:
    return bool(_tmux("display-message", "-p", "-t", session_id, "#{session_last_attached}").stdout.strip())


def focus_terminal() -> None:
    subprocess.run(
        ["osascript", "-e", f'tell application "{setting("TERMINAL_APP")}" to activate'],
        check=False,
    )


def show_session(session_id: str) -> bool:
    """Switch the attached tmux client to a session, or open a terminal window if there is none.

    Returns True when a client was switched, so the caller still has to focus the terminal.
    """
    if has_attached_client():
        _tmux("switch-client", "-t", session_id)
        return True
    subprocess.run(
        ["open", "-na", setting("TERMINAL_APP"), "--args", "-e", f"tmux attach -t {shlex.quote(session_id)}"],
        check=False,
    )
    return False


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


def ensure_local_branch_tracks_remote(job: Job, repo_root: str) -> None:
    """Make sure `repo_root` has a local branch for the job, synced to origin when possible.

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
    branch = job.branch
    job.report(f"Fetching {branch} from origin")
    fetch = _run(["git", "-C", repo_root, "fetch", "origin", branch], check=False)
    remote_available = fetch.returncode == 0
    if not remote_available:
        job.report(f"{(fetch.stderr or '').strip()}\nCould not fetch it, falling back to the local copy")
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


def start_session_in_worktree(worktree_path: str, branch: str) -> Session | None:
    """Start a detached tmux session in an existing worktree and return it.

    Used when a worktree already exists but its tmux session is gone. The session name is
    derived from the branch; the daemon finds sessions by checkout path (not name), so this
    name need not match whatever convention the provisioner uses.
    """
    _tmux("new-session", "-d", "-s", branch.replace("/", "-"), "-c", worktree_path)
    return find_session_for_branch(branch)


def _poll_for_session(branch: str, timeout_s: float = 8.0) -> Session | None:
    """Poll until a tmux session for `branch` appears, or the timeout elapses.

    A provisioner may register the tmux session asynchronously after creating the worktree,
    so the session isn't guaranteed to exist the instant the create command returns.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        session = find_session_for_branch(branch)
        if session:
            return session
        time.sleep(0.1)
    return None


def create_session(job: Job, command: str, repo_root: str) -> Session | None:
    """Provision a worktree + tmux session for the job's branch and return the session.

    Runs `command` with cwd=repo_root, then polls until the session shows up.

    When a worktree for the branch already exists but its tmux session is gone, the command is
    still run so an idempotent provisioner (e.g. `sarj create ... --reuse-existing`) rebuilds
    the configured session layout instead of a bare one. If the provisioner is not idempotent
    and errors on the existing worktree, the daemon falls back to starting a bare session in
    that worktree so the spawn still succeeds.
    """
    branch = job.branch
    ensure_local_branch_tracks_remote(job, repo_root)
    existing_worktree = _worktree_path_for_branch(repo_root, branch)
    job.report("Running the create command")
    try:
        job.run(build_create_argv(command, branch, repo_root), cwd=repo_root)
    except subprocess.CalledProcessError:
        if not existing_worktree:
            raise
        job.report("The create command failed on the existing worktree, starting a plain session in it")
        return start_session_in_worktree(existing_worktree, branch)
    session = _poll_for_session(branch)
    if not session and existing_worktree:
        session = start_session_in_worktree(existing_worktree, branch)
    return session


def provision_branch(job: Job, owner: str, repo: str) -> Session | None:
    """Build the session of a GitHub branch."""
    if UNSAFE_BRANCH_PATTERN.search(job.branch):
        raise ProvisionError("refusing this branch name", "It could be run as a flag or a command.")
    command = load_create_command()
    if not command:
        raise ProvisionError("no create command configured", f"Set CREATE_COMMAND in {CONFIG_PATH}")
    repo_root = find_repo_root(owner, repo)
    if not repo_root:
        raise ProvisionError(
            f"no local clone of {owner}/{repo} found",
            f"Searched {', '.join(search_roots())}\nSet WORKSPACE or REPOS in {CONFIG_PATH}",
        )
    return create_session(job, command, repo_root)


def slack_thread_key(channel: str, thread_ts: str) -> str:
    return f"{channel}/{thread_ts}"


def find_session_for_slack_thread(thread_key: str) -> Session | None:
    """Return the tmux session tagged with this Slack thread, or None.

    The tag is a tmux user option set on the session at spawn time. It survives the renames a
    provisioner applies (status emoji prefixes) and dies with the tmux server.
    """
    return next((session for session in _list_tmux_sessions() if session.slack_thread == thread_key), None)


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


def provision_slack_thread(job: Job, channel: str, thread_ts: str, permalink: str) -> Session | None:
    """Build the session of a Slack thread on a new branch, then tag it with the thread."""
    command = setting("SLACK_CREATE_COMMAND") or load_create_command()
    if not command:
        raise ProvisionError("no create command configured", f"Set SLACK_CREATE_COMMAND in {CONFIG_PATH}")
    slack_repo = setting("SLACK_REPO")
    owner, _, repo = slack_repo.partition("/")
    repo_root = find_repo_root(owner, repo) if owner and repo else None
    if not repo_root:
        raise ProvisionError(f"no local clone for SLACK_REPO ({slack_repo or 'not set'})")
    session = find_session_for_branch(job.branch)
    if not session:
        prompt = build_slack_prompt(job.branch, channel, thread_ts, permalink)
        job.report("Running the create command")
        job.run(build_create_argv(command, job.branch, repo_root, prompt), cwd=repo_root)
        session = _poll_for_session(job.branch)
    if session:
        _tmux("set-option", "-t", session.id, SLACK_THREAD_OPTION, job.key)
    return session


def placeholder_name(branch: str) -> str:
    return "opening " + re.sub(r"[^\w-]", "-", branch)


def ensure_placeholder(job: Job) -> None:
    """Make sure a placeholder session shows the job's log.

    A placeholder left by a failed attempt, or by a daemon that has since restarted, is reused.
    It starts in $HOME, outside the worktrees that session lookups and status scripts look at.
    """
    existing = next((session for session in _list_tmux_sessions() if session.placeholder_key == job.key), None)
    if existing and existing.id == job.placeholder_id:
        return
    show_log = ["/usr/bin/tail", "-n", "+1", "-f", job.log_path]
    if existing:
        _tmux("respawn-pane", "-k", "-t", existing.id, *show_log, check=True)
        job.placeholder_id = existing.id
        return
    created = _tmux(
        *("new-session", "-d", "-P", "-F", "#{session_id}"),
        *("-s", placeholder_name(job.branch), "-c", os.path.expanduser("~")),
        *show_log,
        check=True,
    )
    job.placeholder_id = created.stdout.strip()
    _tmux("set-option", "-t", job.placeholder_id, PLACEHOLDER_OPTION, job.key)
    _tmux("set-option", "-t", job.placeholder_id, "detach-on-destroy", "off")


def show_placeholder(job: Job) -> bool:
    """Bring the user to the placeholder. Returns True when the terminal still needs focus."""
    ensure_placeholder(job)
    if job.window_opened and not has_attached_client() and not was_ever_attached(job.placeholder_id):
        return False
    switched = show_session(job.placeholder_id)
    job.window_opened = job.window_opened or not switched
    return switched


def hand_over(job: Job, session: Session) -> None:
    """Move the clients still on the placeholder to the real session, then drop the placeholder."""
    deadline = time.monotonic() + WINDOW_ATTACH_TIMEOUT_S
    while job.window_opened and not was_ever_attached(job.placeholder_id) and time.monotonic() < deadline:
        time.sleep(0.1)
    with JOBS_LOCK:
        clients = _tmux("list-clients", "-t", job.placeholder_id, "-F", "#{client_name}")
        for client in clients.stdout.splitlines():
            _tmux("switch-client", "-c", client, "-t", session.id)
        _tmux("kill-session", "-t", job.placeholder_id)
        job.running = False
        JOBS.pop(job.key, None)
    os.unlink(job.log_path)


def run_job(job: Job, provision: Callable[[Job], Session | None]) -> None:
    """Provision the real session and hand over to it, or leave the error in the placeholder."""
    detail = ""
    try:
        session = provision(job)
        if session:
            hand_over(job, session)
            LOG.info("%s is ready in session %s", job.branch, session.name)
            return
        error = "session not found after the create command"
    except ProvisionError as exc:
        error, detail = str(exc), exc.detail
        if isinstance(exc, BranchNotFound):
            forget_branch(job.branch)
    except subprocess.CalledProcessError as exc:
        error, detail = f"{os.path.basename(exc.cmd[0])} exited with status {exc.returncode}", exc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        error = f"{os.path.basename(exc.cmd[0])} timed out after {COMMAND_TIMEOUT_S} s"
    except OSError as exc:
        error = str(exc)
    except Exception as exc:  # noqa: BLE001
        LOG.exception("unexpected error")
        error = f"{type(exc).__name__}: {exc}"
    LOG.error("cannot open %s: %s", job.branch, error)
    message = f"{error}\n{detail}".strip()
    job.report(f"\nFailed: {message}\n\nPress Ctrl-C to close, or click the tmux button to retry.")
    job.error = error
    job.running = False


def open_or_spawn(
    key: str,
    branch: str,
    find_session: Callable[[], Session | None],
    provision: Callable[[Job], Session | None],
) -> dict:
    """Bring the user to the session, or to a placeholder while the session is provisioned."""
    new_job = None
    with JOBS_LOCK:
        job = JOBS.get(key)
        session = None
        if not job or not job.running:
            session = find_session()
            if session:
                JOBS.pop(key, None)
            else:
                job = new_job = Job(key, branch)
        if session:
            needs_focus = show_session(session.id)
        else:
            needs_focus = show_placeholder(job)
            JOBS[key] = job
    try:
        if needs_focus:
            focus_terminal()
    finally:
        if new_job:
            threading.Thread(target=run_job, args=(new_job, provision), daemon=True).start()
    if session:
        return {"found": True, "branch": branch, "session": session.name}
    return {"found": False, "spawning": True, "branch": branch}


def session_status(key: str, find_session: Callable[[], Session | None]) -> dict:
    """Read-only state of a branch or Slack thread. A session counts once it is handed over."""
    job = JOBS.get(key)
    if job and job.running:
        return {"found": False, "session": None, "spawning": True, "error": None}
    session = find_session()
    return {
        "found": bool(session),
        "session": session.name if session else None,
        "spawning": False,
        "error": job.error if job and not session else None,
    }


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
        branch = cached_pr_branch(owner, repo, number)
        job = JOBS.get(branch) if branch else None
        if not job or not job.running:
            try:
                branch = resolve_pr_branch(owner, repo, number)
            except subprocess.CalledProcessError as exc:
                self._json(502, {"error": "gh pr view failed", "stderr": exc.stderr})
                return
        self._json(200, {"branch": branch, **session_status(branch, lambda: find_session_for_branch(branch))})

    def _open_pr(self, owner: str, repo: str, number: int) -> None:
        try:
            branch = cached_pr_branch(owner, repo, number) or resolve_pr_branch(owner, repo, number)
        except subprocess.CalledProcessError as exc:
            self._json(502, {"error": "gh pr view failed", "stderr": exc.stderr})
            return
        self._spawn(owner, repo, branch)

    def _spawn(self, owner: str, repo: str, branch: str) -> None:
        self._open(
            branch,
            branch,
            lambda: find_session_for_branch(branch),
            lambda job: provision_branch(job, owner, repo),
        )

    def _slack(self, action: str, channel: str, thread_ts: str, query: dict[str, list[str]]) -> None:
        if not SLACK_CHANNEL_PATTERN.match(channel) or not SLACK_TS_PATTERN.match(thread_ts):
            self._json(400, {"error": "invalid channel or thread_ts"})
            return
        thread_key = slack_thread_key(channel, thread_ts)
        if action == "status":
            self._json(200, session_status(thread_key, lambda: find_session_for_slack_thread(thread_key)))
            return
        permalink = query.get("permalink", [""])[0]
        if not SLACK_PERMALINK_PATTERN.match(permalink):
            permalink = ""
        self._open(
            thread_key,
            slack_branch_name(query.get("slug", [""])[0], thread_ts),
            lambda: find_session_for_slack_thread(thread_key),
            lambda job: provision_slack_thread(job, channel, thread_ts, permalink),
        )

    def _open(
        self,
        key: str,
        branch: str,
        find_session: Callable[[], Session | None],
        provision: Callable[[Job], Session | None],
    ) -> None:
        try:
            result = open_or_spawn(key, branch, find_session, provision)
        except subprocess.CalledProcessError as exc:
            self._json(500, {"error": f"tmux could not open a placeholder session: {(exc.stderr or '').strip()}"})
            return
        self._json(202 if result.get("spawning") else 200, result)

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
