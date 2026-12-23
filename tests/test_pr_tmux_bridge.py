"""End to end tests on a private tmux server, a throwaway git repo and fake gh/open/osascript.

Run with: python3 -m unittest discover tests
"""

import http.client
import json
import os
import pty
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

# Everything below must be in place before the daemon is imported: it reads HOME at import, and
# a TMUX variable would make tmux talk to the server the tests are started from.
SANDBOX = Path(os.path.realpath(tempfile.mkdtemp(prefix="bridge-")))
for variable in [name for name in os.environ if name.startswith(("TMUX", "PR_TMUX_BRIDGE_", "GIT_"))]:
    del os.environ[variable]
tempfile.tempdir = str(SANDBOX)
HOME = SANDBOX / "home"
BIN = SANDBOX / "bin"
CALLS = SANDBOX / "calls"
GATE = SANDBOX / "gate"
REPO = SANDBOX / "workspace" / "widgets"
for directory in (HOME, BIN, CALLS, REPO.parent):
    directory.mkdir()
os.environ.update(
    HOME=str(HOME),
    TMUX_TMPDIR=str(SANDBOX),
    PATH=f"{BIN}{os.pathsep}{os.environ['PATH']}",
    TERM="xterm-256color",
    GIT_CONFIG_NOSYSTEM="1",
    PR_TMUX_BRIDGE_WORKSPACE=str(REPO.parent),
    PR_TMUX_BRIDGE_WORKTREE_BASE=str(SANDBOX / "worktrees"),
    PR_TMUX_BRIDGE_SLACK_REPO="acme/widgets",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon"))

import pr_tmux_bridge as bridge  # noqa: E402

THREAD = "/slack/open/C0123456/1700000000.123456"


def executable(name: str, body: str) -> Path:
    path = BIN / name
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)
    return path


def git(*args: str) -> None:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
    subprocess.run(["git", *identity, *args], check=True, capture_output=True)


def tmux(*args: str) -> str:
    return subprocess.run(["tmux", "-u", *args], capture_output=True, text=True, check=False).stdout.strip()


def calls(name: str) -> list[str]:
    path = CALLS / name
    return path.read_text().splitlines() if path.exists() else []


def wait_for(condition, timeout_s: float = 15):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out, sessions: {session_names()}, clients: {client_sessions()}, jobs: {list(bridge.JOBS.values())}")


def attach_client(command: str) -> None:
    """Run a tmux client on its own pseudo terminal until the server goes away."""
    master, terminal = pty.openpty()
    client = subprocess.Popen(
        ["/bin/sh", "-c", command], stdin=terminal, stdout=terminal, stderr=terminal, start_new_session=True
    )
    os.close(terminal)

    def drain() -> None:
        try:
            while os.read(master, 65536):
                pass
        except OSError:
            pass
        client.wait()
        os.close(master)

    threading.Thread(target=drain, daemon=True).start()


def client_sessions() -> list[str]:
    return tmux("list-clients", "-F", "#{session_name}").splitlines()


def session_names() -> list[str]:
    return tmux("list-sessions", "-F", "#{session_name}").splitlines()


class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        origin = SANDBOX / "acme" / "widgets.git"
        git("init", "--bare", "-b", "main", str(origin))
        git("clone", str(origin), str(REPO))
        git("-C", str(REPO), "commit", "--allow-empty", "-m", "first")
        git("-C", str(REPO), "push", "origin", "HEAD:main")
        executable("gh", f'echo "$@" >>{CALLS}/gh; printf \'{{"headRefName": "%s"}}\' "$(cat {SANDBOX}/head)"')
        executable("osascript", f"echo focus >>{CALLS}/focus")
        executable("open", f'echo "${{@: -1}}" >>{CALLS}/open')
        reference = Path(bridge.__file__).parent.parent / "scripts" / "create-worktree.sh"
        cls.create = executable(
            "create",
            f'echo "$1" >>{CALLS}/create; echo "provisioning output"\n'
            f"while [ ! -e {GATE} ]; do sleep 0.02; done\n"
            f'git rev-parse -q --verify "refs/heads/$1" || git branch "$1"\n'
            f'bash {shlex.quote(str(reference))} "$1" || exit 1\n'
            f'tmux rename-session -t "=${{1//\\//-}}" "🛠️ ${{1//\\//-}} 🌱"',
        )
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
        cls.port = cls.server.server_address[1]
        bridge.ALLOWED_HOSTS = frozenset({f"127.0.0.1:{cls.port}"})
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(SANDBOX, ignore_errors=True)

    def setUp(self) -> None:
        for path in CALLS.iterdir():
            path.unlink()
        GATE.unlink(missing_ok=True)
        bridge.JOBS.clear()
        bridge.BRANCH_CACHE.clear()
        self.use_create_command(f"{self.create} {{branch}}")
        self.branch = f"feat/{self._testMethodName}"
        self.placeholder = bridge.placeholder_name(self.branch)
        self.real = f"🛠️ {self.branch.replace('/', '-')} 🌱"
        git("-C", str(REPO), "push", "origin", f"main:refs/heads/{self.branch}")
        self.set_head(self.branch)
        subprocess.run(["tmux", "-f", "/dev/null", "new-session", "-d", "-s", "home", "-c", str(HOME)], check=True)
        self.addCleanup(self.stop)

    def stop(self) -> None:
        GATE.touch()
        wait_for(lambda: not any(job.running for job in list(bridge.JOBS.values())))
        tmux("kill-server")
        wait_for(lambda: not session_names())

    def use_create_command(self, command: str) -> None:
        os.environ["PR_TMUX_BRIDGE_CREATE_COMMAND"] = command

    def set_head(self, branch: str) -> None:
        (SANDBOX / "head").write_text(branch)

    def attach(self) -> None:
        attach_client("exec tmux attach -t home")
        wait_for(lambda: client_sessions() == ["home"])

    def get(self, path: str) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        connection.request("GET", path, headers={bridge.TOKEN_HEADER: bridge.TOKEN})
        response = connection.getresponse()
        body = json.loads(response.read())
        connection.close()
        return response.status, body

    def pane(self, name: str | None = None) -> str:
        return tmux("capture-pane", "-p", "-J", "-t", f"={name or self.placeholder}:")

    def wait_for_failure(self, text: str, name: str | None = None) -> None:
        wait_for(lambda: text in self.pane(name) and "click the tmux button to retry" in self.pane(name))

    def test_handover(self) -> None:
        self.attach()
        status, body = self.get("/open-pr/acme/widgets/1")
        self.assertEqual((status, body["spawning"], body["branch"]), (202, True, self.branch))
        self.assertEqual(client_sessions(), [self.placeholder])
        wait_for(lambda: "provisioning output" in self.pane())
        self.assertIn(f"Fetching {self.branch}", self.pane())
        self.assertTrue(self.get("/status/acme/widgets/1")[1]["spawning"])

        GATE.touch()
        wait_for(lambda: client_sessions() == [self.real])
        wait_for(lambda: self.get("/status/acme/widgets/1")[1]["found"])
        self.assertNotIn(self.placeholder, session_names())
        self.assertEqual(calls("focus"), ["focus"])

        self.assertEqual(self.get("/open-pr/acme/widgets/1")[1]["session"], self.real)
        self.assertEqual(len(calls("create")), 1)

    def test_client_that_moved_away_stays_there(self) -> None:
        self.attach()
        self.get("/open-pr/acme/widgets/1")
        tmux("switch-client", "-t", "=home")
        GATE.touch()
        wait_for(lambda: self.real in session_names() and self.placeholder not in session_names())
        self.assertEqual(client_sessions(), ["home"])

    def test_every_client_on_the_placeholder_is_handed_over(self) -> None:
        self.attach()
        self.get("/open-pr/acme/widgets/1")
        attach_client(f"exec tmux attach -t {shlex.quote('=' + self.placeholder)}")
        wait_for(lambda: client_sessions() == [self.placeholder] * 2)
        GATE.touch()
        wait_for(lambda: client_sessions() == [self.real] * 2)

    def test_new_terminal_window_is_handed_over(self) -> None:
        self.get("/open-pr/acme/widgets/1")
        self.get("/open-pr/acme/widgets/1")
        self.assertEqual(len(calls("open")), 1)
        GATE.touch()
        wait_for(lambda: self.real in session_names())
        time.sleep(0.5)
        self.assertIn(self.placeholder, session_names())
        attach_client(calls("open")[0])
        wait_for(lambda: client_sessions() == [self.real])
        self.assertEqual(calls("focus"), [])

    def test_second_click_joins_the_running_provisioning(self) -> None:
        self.attach()
        threads = [threading.Thread(target=self.get, args=("/open-pr/acme/widgets/1",)) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        tmux("switch-client", "-t", "=home")
        self.assertEqual(self.get("/open-pr/acme/widgets/1")[0], 202)
        self.assertEqual(client_sessions(), [self.placeholder])

        tmux("kill-session", "-t", f"={self.placeholder}")
        wait_for(lambda: client_sessions() == ["home"])
        self.get("/open-pr/acme/widgets/1")
        self.assertEqual(client_sessions(), [self.placeholder])
        GATE.touch()
        wait_for(lambda: client_sessions() == [self.real])
        self.assertEqual(calls("create"), [self.branch])

    def test_failure_stays_in_the_placeholder_and_can_be_retried(self) -> None:
        self.attach()
        failing = executable("failing", "echo 'disk on fire' >&2; exit 3")
        self.use_create_command(f"{failing} {{branch}}")
        self.assertEqual(self.get("/open-pr/acme/widgets/1")[0], 202)
        self.wait_for_failure("disk on fire")
        self.assertIn("failing exited with status 3", self.pane())
        self.assertEqual(client_sessions(), [self.placeholder])
        body = self.get("/status/acme/widgets/1")[1]
        self.assertEqual((body["found"], body["spawning"]), (False, False))
        self.assertIn("status 3", body["error"])

        self.use_create_command(f"{self.create} {{branch}}")
        GATE.touch()
        self.get("/open-pr/acme/widgets/1")
        wait_for(lambda: client_sessions() == [self.real])
        self.assertNotIn(self.placeholder, session_names())

    def test_every_other_failure_ends_in_the_placeholder(self) -> None:
        self.attach()
        self.get("/spawn/acme/widgets/gone")
        self.wait_for_failure("branch gone not found on origin or locally", "opening gone")

        self.get("/spawn/acme/unknown/no-clone")
        self.wait_for_failure("no local clone of acme/unknown found", "opening no-clone")

        self.use_create_command("/nonexistent/command {branch}")
        self.get(f"/spawn/acme/widgets/{self.branch}")
        self.wait_for_failure("No such file or directory: '/nonexistent/command'")

        self.use_create_command("")
        self.get(f"/spawn/acme/widgets/{self.branch}")
        self.wait_for_failure("no create command configured")

        self.get(f"{THREAD}?slug=Hello")
        self.wait_for_failure("no create command configured", "opening slack-hello-123456")

    def test_session_missing_after_create(self) -> None:
        self.attach()
        self.use_create_command("/usr/bin/true")
        poll = bridge._poll_for_session
        bridge._poll_for_session = lambda branch: poll(branch, timeout_s=0.1)
        self.addCleanup(setattr, bridge, "_poll_for_session", poll)
        self.get("/open-pr/acme/widgets/1")
        self.wait_for_failure("session not found after the create command")

    def test_branch_name_is_never_executed(self) -> None:
        self.attach()
        marker = SANDBOX / "executed"
        for branch in (f"x#(touch${{IFS}}{marker})", f"x;touch${{IFS}}{marker}", f"--upload-pack=touch {marker};"):
            self.set_head(branch)
            bridge.BRANCH_CACHE.clear()
            self.assertEqual(self.get("/open-pr/acme/widgets/1")[0], 202)
            self.wait_for_failure("Failed:", bridge.placeholder_name(branch))
        time.sleep(0.3)
        self.assertFalse(marker.exists())
        self.assertEqual(calls("create"), [])

    def test_slack_thread(self) -> None:
        self.attach()
        self.assertEqual(self.get(f"{THREAD}?slug=Hello%20%24(world)")[0], 202)
        self.assertEqual(client_sessions(), ["opening slack-hello-world-123456"])
        self.assertTrue(self.get(THREAD.replace("open", "status"))[1]["spawning"])
        self.get(f"{THREAD}?slug=another%20message")
        GATE.touch()
        wait_for(lambda: client_sessions() == ["🛠️ slack-hello-world-123456 🌱"])
        wait_for(lambda: self.get(THREAD.replace("open", "status"))[1]["found"])
        self.assertEqual(calls("create"), ["slack/hello-world-123456"])

    def test_click_uses_the_branch_resolved_by_status(self) -> None:
        self.attach()
        self.get("/status/acme/widgets/1")
        self.get("/open-pr/acme/widgets/1")
        self.assertEqual(len(calls("gh")), 1)

    def test_status_refreshes_the_branch(self) -> None:
        self.get("/status/acme/widgets/1")
        self.set_head("renamed")
        self.assertEqual(self.get("/status/acme/widgets/1")[1]["branch"], "renamed")
        self.assertEqual(bridge.cached_pr_branch("acme", "widgets", 1), "renamed")

    def test_expired_branch_is_resolved_again(self) -> None:
        bridge.BRANCH_CACHE[("acme", "widgets", 1)] = ("old", time.time() - bridge.BRANCH_CACHE_TTL_S - 1)
        self.assertIsNone(bridge.cached_pr_branch("acme", "widgets", 1))

    def test_missing_branch_is_forgotten(self) -> None:
        self.attach()
        bridge.BRANCH_CACHE[("acme", "widgets", 1)] = ("renamed-away", time.time())
        self.get("/open-pr/acme/widgets/1")
        self.wait_for_failure("renamed-away not found", "opening renamed-away")
        self.assertEqual(self.get("/open-pr/acme/widgets/1")[1]["branch"], self.branch)

    def test_checked_out_branch(self) -> None:
        worktree = SANDBOX / "linked"
        git("-C", str(REPO), "worktree", "add", "-b", "topic/linked", str(worktree), "main")
        (worktree / "nested").mkdir()
        self.assertEqual(bridge.checked_out_branch(str(REPO)), "main")
        self.assertEqual(bridge.checked_out_branch(str(worktree / "nested")), "topic/linked")
        self.assertIsNone(bridge.checked_out_branch(str(HOME)))
        git("-C", str(worktree), "checkout", "--detach")
        self.assertIsNone(bridge.checked_out_branch(str(worktree)))

    def test_placeholder_name_has_no_tmux_syntax(self) -> None:
        self.assertEqual(bridge.placeholder_name("feat/v1.2:#(x)"), "opening feat-v1-2---x-")
        self.assertTrue(re.fullmatch(r"opening [\w-]+", bridge.placeholder_name("a/b.c")))


if __name__ == "__main__":
    unittest.main()
