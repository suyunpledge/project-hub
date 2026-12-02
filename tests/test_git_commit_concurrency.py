import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from hub import core


class ConcurrentGitCommitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "main"
        self.repo.mkdir()
        clean = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        clean.start()
        self.addCleanup(clean.stop)
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Test Agent")
        self.git("config", "user.email", "agent@example.invalid")
        (self.repo / "base.txt").write_text("original\n", encoding="utf-8")
        self.git("add", "base.txt")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.peer = self.root / "peer"
        self.git("worktree", "add", "-q", "-b", "other", str(self.peer))

    def git(self, *args, repo=None):
        return subprocess.check_output(["git", "-C", str(repo or self.repo), *args], encoding="utf-8").strip()

    def race(self, paths):
        # Each real writer captures its own worktree before the first CAS on the same new branch.
        barrier = threading.Barrier(2, timeout=15)
        first_attempt = threading.local()
        run_git = core._run_git

        def rendezvous(repo, *args, **opts):
            if args[:2] == ("update-ref", "refs/heads/target") and not getattr(first_attempt, "done", False):
                first_attempt.done = True
                barrier.wait()
            return run_git(repo, *args, **opts)

        def commit(repo, file):
            try:
                return core.commit_to_branch(str(repo), "target", repo.name, [file, "extra-" + repo.name])
            except core.HubError as exc:
                return exc.details

        for repo in (self.repo, self.peer):
            (repo / ("extra-" + repo.name)).write_text(repo.name, encoding="utf-8")
        with patch.object(core, "_run_git", side_effect=rendezvous), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(commit, repo, file) for repo, file in zip((self.repo, self.peer), paths)]
            return [f.result(timeout=25) for f in futures]

    def test_new_branch_race_retains_both_snapshots_and_checkouts(self):
        (self.repo / "one").write_text("one", encoding="utf-8")
        (self.peer / "two").write_text("two", encoding="utf-8")
        receipts = self.race(["one", "two"])
        self.assertEqual(sorted(r["created"] for r in receipts), [False, True])
        self.assertEqual({r["sha"] for r in receipts},
                         set(self.git("rev-list", f"{self.base}..target").splitlines()))
        self.assertEqual(self.git("show", "target:one"), "one")
        self.assertEqual(self.git("show", "target:two"), "two")
        self.assertEqual(self.git("show", "target:extra-main"), "main")
        self.assertEqual(self.git("show", "target:extra-peer"), "peer")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("rev-parse", "HEAD", repo=self.peer), self.base)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertEqual(self.git("diff", "--cached", "--name-only", repo=self.peer), "")

    def test_same_line_race_reports_path_and_preserves_winner(self):
        for repo in (self.repo, self.peer):
            (repo / "base.txt").write_text(repo.name + "\n", encoding="utf-8")
        results = self.race(["base.txt", "base.txt"])
        pushed, = [r for r in results if "sha" in r]
        conflict, = [r for r in results if r.get("code") == "commit_conflict"]
        self.assertEqual(conflict["conflictingFiles"], ["base.txt"])
        self.assertEqual(conflict["actualHead"], pushed["sha"])
        self.assertEqual(self.git("rev-parse", "target"), pushed["sha"])
        self.assertEqual(self.git("rev-list", "--count", f"{self.base}..target"), "1")

    def test_duplicate_change_returns_no_commit_for_both_branch_modes(self):
        for branch in ("target", "main"):
            with self.subTest(branch=branch):
                (self.repo / "base.txt").write_text(branch + "\n", encoding="utf-8")
                first = core.commit_to_branch(str(self.repo), branch, "first", ["base.txt"])
                with self.assertRaises(core.HubError) as caught:
                    core.commit_to_branch(str(self.repo), branch, "duplicate", ["base.txt"])
                self.assertEqual(caught.exception.details, {"code": "no_changes", "branch": branch,
                                                            "head": first["sha"], "committed": False})
                self.assertEqual(self.git("rev-parse", branch), first["sha"])

    def test_new_sha256_branch_uses_matching_object_format(self):
        repo = self.root / "sha256"
        repo.mkdir()
        try:
            self.git("init", "-qb", "main", "--object-format=sha256", repo=repo)
        except subprocess.CalledProcessError:
            self.skipTest("Git was built without SHA-256 repository support")
        self.git("config", "user.name", "Test Agent", repo=repo)
        self.git("config", "user.email", "agent@example.invalid", repo=repo)
        self.git("commit", "--allow-empty", "-qm", "base", repo=repo)
        (repo / "work").write_text("content", encoding="utf-8")
        result = core.commit_to_branch(str(repo), "new", "change", ["work"])
        self.assertEqual(len(result["sha"]), 64)
        self.assertEqual(self.git("rev-parse", "new", repo=repo), result["sha"])

    def test_repeated_deletion_does_not_block_remaining_files_or_commit_unrelated_index(self):
        (self.repo / "base.txt").unlink()
        first = core.commit_to_branch(str(self.repo), "main", "delete", ["base.txt"])
        (self.repo / "staged").write_text("for other agent", encoding="utf-8")
        self.git("add", "staged")
        with self.assertRaises(core.HubError) as repeat:
            core.commit_to_branch(str(self.repo), "main", "duplicate", ["base.txt"])
        self.assertEqual(repeat.exception.details["code"], "no_changes")
        self.assertEqual(repeat.exception.details["head"], first["sha"])
        (self.repo / "new").write_text("own work", encoding="utf-8")
        res = core.commit_to_branch(str(self.repo), "main", "remaining", ["base.txt", "new"])
        self.assertEqual(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", res["sha"]), "new")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "staged")
        with self.assertRaises(core.HubError) as typo:
            core.commit_to_branch(str(self.repo), "main", "typo", ["never-existed"])
        self.assertIn("pathspec", str(typo.exception))

    def test_hook_rejection_is_not_an_empty_commit(self):
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_bytes(b"#!/bin/sh\necho 'nothing to commit: denied by local policy' >&2\nexit 1\n")
        hook.chmod(0o700)
        (self.repo / "base.txt").write_text("changed\n", encoding="utf-8")
        with self.assertRaises(core.HubError) as denied:
            core.commit_to_branch(str(self.repo), "main", "attempt", ["base.txt"])
        self.assertIn("denied by local policy", str(denied.exception))
        self.assertNotEqual(denied.exception.details.get("code"), "no_changes")
        self.assertEqual(self.git("rev-parse", "main"), self.base)

    def test_matching_stale_guard_returns_no_changes_only_for_an_existing_target(self):
        self.git("branch", "target", self.base)
        for branch in ("main", "target"):
            with self.subTest(branch=branch):
                (self.repo / "base.txt").write_text(branch + "\n", encoding="utf-8")
                selected = ["base.txt", "new-" + branch]
                (self.repo / selected[1]).write_text("new", encoding="utf-8")
                winner = core.commit_to_branch(str(self.repo), branch, "winner", selected)
                (self.repo / "other-file").write_text("preserve", encoding="utf-8")
                self.git("add", "other-file")
                index = self.git("write-tree")
                with self.assertRaises(core.HubError) as applied:
                    core.commit_to_branch(str(self.repo), branch, "retry", selected,
                                          expected_head=self.base, if_changed=True)
                self.assertEqual(applied.exception.details["code"], "no_changes")
                self.assertEqual(applied.exception.details["head"], winner["sha"])
                (self.repo / selected[1]).write_text("another edit", encoding="utf-8")
                with self.assertRaises(core.HubError) as conflict:
                    core.commit_to_branch(str(self.repo), branch, "changed", selected,
                                          expected_head=self.base, if_changed=True)
                self.assertEqual(conflict.exception.details["reason"], "overlapping_files")
                self.assertEqual(self.git("write-tree"), index)
                self.assertEqual(self.git("rev-parse", branch), winner["sha"])
        # A baseline mismatch on a prospective branch cannot acknowledge delivery to that branch.
        (self.repo / "base.txt").write_text("main\n", encoding="utf-8")
        with self.assertRaises(core.HubError) as missing:
            core.commit_to_branch(str(self.repo), "missing", "new branch", ["base.txt"],
                                  expected_head=self.base, if_changed=True)
        self.assertEqual(missing.exception.details["reason"], "overlapping_files")
        self.assertEqual(self.git("branch", "--list", "missing"), "")

    def test_guard_after_ref_race_checks_captured_content(self):
        self.git("branch", "target", self.base)
        (self.peer / "base.txt").write_text("different\n", encoding="utf-8")
        self.git("commit", "-qam", "peer", repo=self.peer)
        peer_tip = self.git("rev-parse", "other")
        (self.repo / "base.txt").write_text("captured\n", encoding="utf-8")
        run_git = core._run_git

        def intervene(path, *args, **opts):
            if args[:2] == ("update-ref", "refs/heads/target"):
                self.git("update-ref", "refs/heads/target", peer_tip, self.base)
                # Reading the worktree again here would falsely classify the captured edit as delivered.
                (self.repo / "base.txt").write_text("different\n", encoding="utf-8")
            return run_git(path, *args, **opts)

        with patch.object(core, "_run_git", side_effect=intervene), self.assertRaises(core.HubError) as caught:
            core.commit_to_branch(str(self.repo), "target", "mine", ["base.txt"],
                                  expected_head=self.base, if_changed=True)
        self.assertEqual(caught.exception.details["reason"], "overlapping_files")
        self.assertEqual(self.git("rev-parse", "target"), peer_tip)

    def test_noop_on_checked_out_branch_preserves_a_different_staged_version(self):
        item = self.repo / "base.txt"
        item.write_text("other agent staged\n", encoding="utf-8")
        self.git("add", "base.txt")
        item.write_text("original\n", encoding="utf-8")
        index = self.git("write-tree")
        with self.assertRaises(core.HubError) as caught:
            core.commit_to_branch(str(self.repo), "main", "no change", ["base.txt"],
                                  expected_head=self.base, if_changed=True)
        self.assertEqual(caught.exception.details["code"], "no_changes")
        self.assertEqual(self.git("write-tree"), index)
        self.assertEqual(self.git("show", ":base.txt"), "other agent staged")
