"""Exercise repository-wide commit contention with independent Hub processes."""
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from hub import board, core, push_review


# Mark the point at which this real CLI process has tried to acquire a held lock.
# Accelerate its monotonic clock to model queues longer than the old 15-second timeout.
CONTENDER = """
import os, runpy, sys, types
from pathlib import Path
from hub import core, push_lock
clock = push_lock.time
push_lock.time = types.SimpleNamespace(monotonic=lambda: 1000 * clock.monotonic(), sleep=clock.sleep)
original = push_lock._open_locked
def observe(path):
    try:
        return original(path)
    except OSError:
        Path(os.environ['TEST_HUB_WAITING']).touch()
        raise
push_lock._open_locked = observe
sys.argv[0] = str(core.ROOT / 'hub.py')
runpy.run_path(sys.argv[0], run_name='__main__')
"""


class CommitQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.env = {**os.environ, "PYTHONUTF8": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "QA", "GIT_COMMITTER_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
                    "GIT_COMMITTER_EMAIL": "qa@example.invalid", "TEST_HUB_WAITING": str(self.root / "waiting")}
        self.enterContext(patch.dict(os.environ, self.env))
        self.git("init", "-qb", "main")
        self.git("commit", "--allow-empty", "-qm", "initial")
        self.cli = [sys.executable, str(core.ROOT / "hub.py")]

    def git(self, *args):
        return core.git(str(self.repo), *args).strip()

    def process(self, data, path, name, *, branch="main", contender=False):
        added = json.loads(subprocess.check_output([*self.cli, "--data", str(data), "add", str(path), "--json"],
                                                   env=self.env, encoding="utf-8", timeout=15))
        (path / name).write_text(name, encoding="utf-8")
        runner = [sys.executable, "-c", CONTENDER] if contender else self.cli
        return subprocess.Popen([*runner, "--data", str(data), "commit", "id:" + added["id"], "-b", branch,
                                 "-m", name, name, "--json"], cwd=core.ROOT, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")

    def wait_for(self, marker, proc):
        deadline = time.monotonic() + 15
        while not marker.exists():
            if proc.poll() is not None:
                self.fail(f"Agent exited before reaching {marker.name}: {proc.communicate()}")
            self.assertLess(time.monotonic(), deadline, f"Agent never reached {marker.name}")
            time.sleep(0.03)

    def test_linked_worktrees_and_separate_registries_wait_for_same_writer(self):
        linked = self.root / "linked"
        self.git("worktree", "add", "-qb", "agent/linked", str(linked))
        with core._repository_write_lock(str(self.repo)):
            worker = self.process(self.root / "registry", linked, "linked.txt", branch="topic", contender=True)
            try:
                self.wait_for(self.root / "waiting", worker)
                # At least two attempts; a fixed 15-second deadline on the accelerated clock expires.
                time.sleep(0.2)
                self.assertIsNone(worker.poll())
            except BaseException:
                worker.kill()
                worker.communicate()
                raise
        stdout, stderr = worker.communicate(timeout=20)
        self.assertEqual(worker.returncode, 0, stdout + stderr)
        self.assertEqual(json.loads(stdout)["sha"], self.git("rev-parse", "refs/heads/topic"))
        self.assertEqual(self.git("show", "topic:linked.txt"), "linked.txt")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_git_child_retains_writer_lock_after_agent_exits(self):
        entered = self.root / "hook-entered"
        release = self.root / "release-hook"
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_bytes(("#!/bin/sh\nif git diff --cached --name-only | grep -qx first.txt; then\n"
                          f"  touch {shlex.quote(entered.as_posix())}\n"
                          f"  until test -e {shlex.quote(release.as_posix())}; do sleep 0.05; done\nfi\n").encode())
        hook.chmod(0o700)
        first = self.process(self.root / "first-registry", self.repo, "first.txt")
        try:
            self.wait_for(entered, first)
            first.kill()
            first.wait(timeout=10)
            second = self.process(self.root / "second-registry", self.repo, "second.txt", contender=True)
            try:
                self.wait_for(self.root / "waiting", second)
            finally:
                release.touch()
                stdout, stderr = second.communicate(timeout=20)
            self.assertEqual(second.returncode, 0, stdout + stderr)
        finally:
            release.touch()
            first.communicate(timeout=15)
        self.assertEqual(self.git("log", "-2", "--format=%s").splitlines(), ["second.txt", "first.txt"])
        self.assertEqual(json.loads(stdout)["sha"], self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_recursive_commit_from_hook_returns_without_deadlock(self):
        data = self.root / "registry"
        result = self.root / "nested.json"
        python = Path(sys.executable).as_posix()
        # A regression should fail the outer hook without leaving a waiting process behind.
        invoke = "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:], timeout=8).returncode)"
        cmd = shlex.join([python, "-c", invoke, python, (core.ROOT / "hub.py").as_posix(),
                          "--data", data.as_posix(), "commit", "id:project", "-m", "nested", "--json"])
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_bytes((f"#!/bin/sh\n{cmd} > {shlex.quote(result.as_posix())}\ntest $? -eq 2\n").encode())
        hook.chmod(0o700)
        worker = self.process(data, self.repo, "outer.txt")
        stdout, stderr = worker.communicate(timeout=20)
        self.assertEqual(worker.returncode, 0, stdout + stderr)
        self.assertEqual(json.loads(result.read_text("utf-8"))["code"], "repository_write_reentrant")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")

    def test_slow_board_replacement_allows_other_projects_and_registry_updates(self):
        data = self.root / "data"
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "hub.json"))
        project = core.add_project(str(self.repo))
        linked = self.root / "linked"
        self.git("worktree", "add", "-qb", "linked", str(linked))
        other = core.add_project(str(linked))
        sha = self.git("rev-parse", "HEAD")
        entered, release = threading.Event(), threading.Event()
        original = os.replace

        def slow_replace(src, dst):
            if Path(dst) == board.path_for(project):
                entered.set()
                if not release.wait(15):
                    raise TimeoutError("test did not release the active board writer")
            return original(src, dst)

        with ThreadPoolExecutor(max_workers=3) as pool, patch.object(os, "replace", side_effect=slow_replace):
            slow = pool.submit(board.record, project, sha, "first")
            try:
                self.assertTrue(entered.wait(10))
                note = pool.submit(board.record, other, sha, "second")
                registered = pool.submit(core.add_project, str(self.root))
                self.assertTrue(note.result(timeout=5)["recorded"])
                self.assertIsNotNone(registered.result(timeout=5)["id"])
                self.assertEqual(push_review.board_goal(other, sha)["boardGoal"], "second")
                self.assertEqual(board.read(other)["entries"][0]["goal"], "second")
            finally:
                release.set()
            self.assertTrue(slow.result(timeout=5)["recorded"])

    def test_queued_commit_rechecks_source_checkout(self):
        for detached in (False, True):
            with self.subTest(detached=detached):
                if detached:
                    self.git("switch", "--detach", "-q", "HEAD")
                before = {"detachedSha": self.git("rev-parse", "HEAD")} if detached else {"branch": "main"}
                marker = self.root / "waiting"
                marker.unlink(missing_ok=True)
                with core._repository_write_lock(str(self.repo)):
                    worker = self.process(self.root / "registry", self.repo, "queued.txt", branch="topic", contender=True)
                    try:
                        self.wait_for(marker, worker)
                        if detached:
                            self.git("commit", "--allow-empty", "-qm", "new detached tip")
                            after = {"detachedSha": self.git("rev-parse", "HEAD")}
                        else:
                            self.git("switch", "-qc", "another")
                            after = {"branch": "another"}
                    except BaseException:
                        worker.kill()
                        worker.communicate()
                        raise
                stdout, stderr = worker.communicate(timeout=20)
                self.assertEqual(worker.returncode, 2, stdout + stderr)
                receipt = json.loads(stdout)
                self.assertEqual((receipt["code"], receipt["committed"]), ("commit_checkout_changed", False))
                self.assertEqual((receipt["expectedCheckout"], receipt["actualCheckout"]), (before, after))
                self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/heads/topic"), "")

    def test_sync_rechecks_local_tip_after_waiting_for_writer(self):
        data = self.root / "data"
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "hub.json"))
        project = core.add_project(str(self.repo))
        remote = str(self.root / "remote.git")
        self.git("init", "--bare", "-qb", "main", remote)
        self.git("remote", "add", "origin", remote)
        base = self.git("rev-parse", "HEAD")
        incoming = self.git("commit-tree", self.git("rev-parse", "HEAD^{tree}"), "-p", base, "-m", "incoming")
        self.git("push", "origin", incoming + ":refs/heads/main")
        waiting = threading.Event()
        original = core.push_lock._open_locked

        def observe(path):
            try:
                return original(path)
            except OSError:
                if path.name == "project-hub-write.lock":
                    waiting.set()
                raise

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(core.push_lock, "_open_locked", side_effect=observe):
            with core._repository_write_lock(str(self.repo)):
                sync = pool.submit(core.sync_branch, project, "main", "origin")
                self.assertTrue(waiting.wait(10))
                self.git("commit", "--allow-empty", "-qm", "local")
                local = self.git("rev-parse", "HEAD")
            with self.assertRaises(core.HubError) as caught:
                sync.result(timeout=10)
        details = caught.exception.details
        self.assertEqual((details["code"], details["expectedSha"], details["actualSha"]),
                         ("sync_ref_changed", base, local))
        self.assertEqual(self.git("rev-parse", "HEAD"), local)
