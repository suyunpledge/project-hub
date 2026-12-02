"""A registered package may share a Git root, lock and journal with sibling packages."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import board, commit_request, core, manage, network_commit


class NetworkSubprojectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "monorepo"
        self.a, self.b = (self.repo / "packages" / name for name in ("one", "two"))
        self.a.mkdir(parents=True)
        self.b.mkdir()
        data = self.root / "data"
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "registry.json"))
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                         "GIT_AUTHOR_NAME": "QA", "GIT_COMMITTER_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
                         "GIT_COMMITTER_EMAIL": "qa@example.invalid"}))
        mount = Path(core._path_key(str(self.repo)))
        self.enterContext(patch.object(core, "is_network_worktree", side_effect=lambda path, **kw:
                                      Path(core._path_key(path)).is_relative_to(mount)))
        self.git("init", "-qb", "main")
        self.git("config", "diff.relative", "true")
        for package in (self.a, self.b):
            (package / "main.py").write_bytes(b"base")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.one = core.add_project(str(self.a))
        self.two = core.add_project(str(self.b))
        self.assertEqual(self.one["networkGitRoot"], core._path_key(str(self.repo)))

    def git(self, *args):
        return core.git(str(self.repo), *args).strip()

    def worker(self, project, request="package-change", **overrides):
        args = {"project": project, "branch": "main", "message": "change", "files": ["main.py"],
                "expected_head": self.base, "request_id": request, **overrides}
        payload = {"args": args, "data": str(core.DATA_DIR), "registry": str(core.REGISTRY_FILE)}
        commands = io.TextIOWrapper(io.BytesIO((json.dumps(payload) + "\nG\n").encode()))
        replies = io.StringIO()
        with commands, patch.object(sys, "stdin", commands), patch.object(sys, "stdout", replies), \
                patch.object(core._git_extra, "admit_network_write", None, create=True):
            network_commit._work()
        return json.loads(replies.getvalue().splitlines()[-1])

    def test_same_relative_name_in_sibling_has_independent_scope(self):
        (self.b / "main.py").write_bytes(b"peer")
        self.git("commit", "-qam", "peer")
        (self.a / "main.py").write_bytes(b"agent")
        ours = self.worker(self.one)["success"]
        self.assertEqual(self.git("show", "HEAD:packages/one/main.py"), "agent")
        self.assertEqual(self.git("show", "HEAD:packages/two/main.py"), "peer")
        self.assertEqual(board.read(self.one)["entries"][0]["files"], ["packages/one/main.py"])
        self.assertEqual(self.worker(self.one)["success"]["sha"], ours["sha"])
        self.assertEqual(self.worker(self.two)["details"]["code"], "commit_request_mismatch")
        (self.a / "main.py").write_bytes(b"later peer change")
        self.git("commit", "-qam", "peer in first package")
        tip = self.git("rev-parse", "HEAD")
        (self.a / "main.py").write_bytes(b"stale")
        conflict = self.worker(self.one, "second", expected_head=ours["sha"])["details"]
        self.assertEqual(conflict["conflictingFiles"], ["packages/one/main.py"])
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual((self.a / "main.py").read_bytes(), b"stale")
        topic = self.worker(self.one, "package-topic", expected_head=tip, branch="topic")["success"]
        self.assertEqual(self.git("show", topic["sha"] + ":packages/one/main.py"), "stale")
        self.assertEqual(self.git("show", topic["sha"] + ":packages/two/main.py"), "peer")
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)

    def test_nested_or_disappearing_repository_requires_explicit_relocation(self):
        with patch.object(core, "is_network_worktree", return_value=False), self.assertRaises(core.HubError) as offline:
            manage.relocate("id:" + self.one["id"], str(self.a))
        self.assertEqual(offline.exception.details["code"], "repository_unavailable")
        self.assertEqual(core.find_project("id:" + self.one["id"])["networkGitRoot"], self.one["networkGitRoot"])
        with patch.object(core, "_network_git_root", return_value=None):
            unchanged = manage.relocate("id:" + self.one["id"], str(self.a))
        self.assertEqual(unchanged["networkGitRoot"], self.one["networkGitRoot"])
        # A new nested .git does not silently change the registered repository.
        core.git(str(self.a), "init", "-qb", "nested")
        self.assertEqual(core.add_project(str(self.a))["networkGitRoot"], self.one["networkGitRoot"])
        self.assertEqual(self.worker(self.one)["details"]["code"], "repository_unavailable")
        self.assertFalse((self.a / ".git/project-hub-write.lock").exists())
        rebound = manage.relocate("id:" + self.one["id"], str(self.a))
        self.assertEqual(rebound["networkGitRoot"], core._path_key(str(self.a)))
        self.assertIn("success", self.worker(rebound, expected_head=None, branch="nested"))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

        # Leave a readable parent repository outside the bound Git root.
        core.git(str(self.root), "init", "-qb", "outer")
        (self.repo / ".git").rename(self.repo / "offline-metadata")
        failure = self.worker(self.two)["details"]
        self.assertEqual(failure["code"], "repository_unavailable")
        self.assertFalse(failure["committed"])
        self.assertFalse((self.root / ".git/project-hub-write.lock").exists())

    def test_nested_git_appearing_during_publication_cannot_redirect_the_commit(self):
        other = self.root / "other"
        other.mkdir()
        core.git(str(other), "init", "-qb", "main")
        (other / "main.py").write_bytes(b"unrelated repo")
        core.git(str(other), "add", "main.py")
        core.git(str(other), "commit", "-qm", "unrelated base")
        nested_tip = core.git(str(other), "rev-parse", "HEAD").strip()
        (self.a / "main.py").write_bytes(b"original scope")
        save = commit_request._Journal.save
        def add_nested_repo(journal, phase, **fields):
            save(journal, phase, **fields)
            if phase == "publishing":
                (other / ".git").rename(self.a / ".git")
        with patch.object(commit_request._Journal, "save", add_nested_repo):
            receipt = self.worker(self.one)["success"]
        self.assertEqual(self.git("rev-parse", "main"), receipt["sha"])
        self.assertEqual(self.git("show", "main:packages/one/main.py"), "original scope")
        self.assertTrue(receipt["board"]["recorded"])
        self.assertEqual(core.git(str(self.a), "rev-parse", "HEAD").strip(), nested_tip)
        self.assertEqual(core.git(str(self.a), "for-each-ref", "refs/project-hub/commit-requests"), "")
