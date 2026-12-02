"""Verify receipts with independent Hub registries and real Git refs and objects."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from hub import board, commit_request, core, network_commit


class CommitRequestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        data = self.root / "hub"
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "hub.json"))
        self.enterContext(patch.dict(os.environ, {"PYTHONUTF8": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                                                  "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "QA",
                                                  "GIT_COMMITTER_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
                                                  "GIT_COMMITTER_EMAIL": "qa@example.invalid"}))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-qb", "main")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.project = core.add_project(str(self.repo))

    def git(self, *args):
        return core.git(str(self.repo), *args).strip()

    def test_existing_git_locks_are_reported_and_preserved_until_recovery(self):
        (self.repo / "selected.txt").write_bytes(b"reviewed bytes")
        baseline = self.git("rev-parse", "HEAD")
        for kind in ("branch", "request"):
            with self.subTest(lock=kind):
                branch = "topic-" + kind
                self.git("branch", branch)
                request_id = "busy-" + kind
                hashed = hashlib.sha256(request_id.encode()).hexdigest()
                ref = ("refs/heads/" + branch if kind == "branch" else
                       "refs/project-hub/commit-requests/" + hashed[:2] + "/" + hashed[2:])
                lock = self.repo / ".git" / (ref + ".lock")
                lock.parent.mkdir(parents=True, exist_ok=True)
                lock.write_bytes(b"held by another writer")
                args = dict(project=self.project, branch=branch, message="update", files=["selected.txt"],
                            expected_head=baseline, request_id=request_id)
                with self.assertRaises(core.HubError) as held:
                    board.commit(**args)
                detail = held.exception.details
                self.assertEqual(detail["reason"], "git_lock_exists")
                self.assertEqual(Path(detail["gitLockFile"]).resolve(), lock.resolve())
                self.assertTrue(detail["requiresReview"])
                self.assertIn("File exists", detail["detail"])
                self.assertEqual(lock.read_bytes(), b"held by another writer")
                self.assertEqual(self.git("rev-parse", branch), baseline)
                lock.unlink()  # The test's other writer releases its own lock.
                sha = board.commit(**args)["sha"]
                self.assertEqual(sha, board.commit(**args)["sha"])
                self.assertEqual(self.git("rev-list", baseline + ".." + branch), sha)
                self.assertEqual(self.git("show", branch + ":selected.txt"), "reviewed bytes")

    def test_existing_real_index_lock_stops_staging_before_any_branch_update(self):
        (self.repo / "chosen.txt").write_bytes(b"change")
        lock = self.repo / ".git/index.lock"
        lock.write_bytes(b"owned by Git")
        args = dict(project=self.project, branch="main", message="update", files=["chosen.txt"], request_id="index-busy")
        before = self.git("rev-parse", "HEAD")
        with self.assertRaises(core.HubError) as held:
            core.network_commit(args)
        receipt = held.exception.details
        self.assertEqual((receipt["code"], receipt["reason"], receipt["committed"]),
                         ("repository_locked", "git_lock_exists", False))
        self.assertEqual(Path(receipt["gitLockFile"]).resolve(), lock.resolve())
        self.assertEqual(lock.read_bytes(), b"owned by Git")
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        lock.unlink()
        sha = core.network_commit(args)["sha"]
        self.assertEqual(core.network_commit(args)["sha"], sha)
        self.assertEqual(self.git("rev-list", before + "..HEAD"), sha)

    def test_abandoned_private_index_cleanup_is_scoped_to_its_slot_and_attempt(self):
        slot = self.root / "7.lock"
        token = "a" * 32
        own = self.root / f"hub-index-7-{token}-first"
        other_attempt = self.root / ("hub-index-7-" + "b" * 32 + "-second")
        other_slot = self.root / f"hub-index-17-{token}-other"
        unrelated = self.root / "hub-index-7-my-backup"
        for directory in (own, other_attempt, other_slot, unrelated):
            directory.mkdir()
            (directory / "index").write_bytes(b"sample private index")
            (directory / "index.lock").touch()
        network_commit._clear_abandoned_indexes(slot, token)
        self.assertFalse(own.exists())
        self.assertTrue((other_attempt / "index").is_file())
        network_commit._clear_abandoned_indexes(slot)
        self.assertFalse(other_attempt.exists())
        self.assertTrue((other_slot / "index").is_file())
        self.assertTrue((unrelated / "index").is_file())

    def test_network_project_registered_by_local_alias_can_be_found_offline(self):
        target = self.root / "share"
        target.mkdir()
        alias = self.root / "alias"
        if os.name == "nt":
            subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(alias), str(target)],
                           check=True, capture_output=True)
        else:
            alias.symlink_to(target, target_is_directory=True)
        key = core._path_key(str(target))
        with patch.object(network_commit, "is_network_path", side_effect=lambda path: path == key):
            project = core.add_project(str(alias))
        self.assertTrue(project["networkWorktree"])
        self.assertEqual(project["networkPath"], key)
        self.assertEqual(core.find_project(str(target))["id"], project["id"])
        with patch.object(core, "_path_key", side_effect=AssertionError("unbounded share access")):
            self.assertEqual(core.find_project(key)["id"], project["id"])
            self.assertEqual(core.find_project(str(alias))["id"], project["id"])

    def test_network_snapshot_uses_local_index_and_preserves_shared_staging(self):
        local = self.root / "local-scratch"
        local.mkdir()
        (self.repo / "staged.txt").write_bytes(b"keep staged")
        self.git("add", "staged.txt")
        index = self.repo / ".git/index"
        original_index = index.read_bytes()
        (self.repo / "feature.txt").write_bytes(b"feature")
        self.git("config", "core.splitIndex", "true")
        with patch.object(core, "is_network_worktree", return_value=True), \
                patch.object(network_commit, "local_worker_directory", return_value=local), \
                patch.object(core, "_run_git", wraps=core._run_git) as git_calls:
            result = core.commit_to_branch(str(self.repo), "topic", "feature", ["feature.txt"])
        indexes = {Path(call.kwargs["env"]["GIT_INDEX_FILE"]) for call in git_calls.call_args_list
                   if (call.kwargs.get("env") or {}).get("GIT_INDEX_FILE")}
        self.assertEqual(len(indexes), 1)
        self.assertTrue(indexes.pop().is_relative_to(local))
        self.assertEqual(list(local.iterdir()), [])
        self.assertEqual(index.read_bytes(), original_index)
        self.assertEqual(list((self.repo / ".git").glob("sharedindex.*")), [])
        self.assertEqual(self.git("diff-tree", "--name-only", "-r", result["sha"] + "^!"), "feature.txt")

    def test_two_registries_use_one_id_for_an_empty_commit(self):
        def cli(data, *args):
            p = subprocess.run([sys.executable, str(core.ROOT / "hub.py"), "--data", str(data), "--json", *args],
                               encoding="utf-8", capture_output=True, timeout=40)
            return p.returncode, json.loads(p.stdout)
        data = self.root / "second"
        _, other = cli(data, "add", str(self.repo))
        args = {"project": self.project, "branch": "main", "message": "release", "allow_empty": True,
                "request_id": "empty-01"}
        first = board.commit(**args)
        status, again = cli(data, "commit", "id:" + other["id"], "-b", "main", "-m", "release",
                            "--request-id", "empty-01", "--allow-empty")
        self.assertEqual(status, 0, again)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["sha"], first["sha"])
        self.assertEqual(self.git("rev-list", "--count", "main"), "2")
        with self.assertRaises(core.HubError) as mismatch:
            board.commit(**{**args, "message": "different work"})
        self.assertEqual(mismatch.exception.details["code"], "commit_request_mismatch")

    def test_missing_final_receipt_recovers_original_checked_out_commit(self):
        path = self.repo / "feature.txt"
        path.write_bytes(b"original")
        args = dict(project=self.project, branch="main", message="feature", files=["feature.txt"],
                    request_id="lost-ack", goal="Original feature")
        save = commit_request._Journal.save
        def lose_result(journal, phase, **fields):
            if phase == "done":
                raise OSError("session disconnected")
            return save(journal, phase, **fields)
        with patch.object(commit_request._Journal, "save", lose_result):
            confirmed = board.commit(**args)
        self.assertTrue(confirmed["committed"])
        self.assertTrue(confirmed["requestReceiptPending"])
        published = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "peer")
        peer = self.git("rev-parse", "HEAD")
        path.write_bytes(b"later draft")
        recovered = board.commit(**args)
        self.assertEqual(recovered["sha"], published)
        self.assertTrue(recovered["recovered"])
        self.assertTrue(recovered["replayed"])
        # Once the local handoff is present, replay should not re-read its files from SMB.
        with patch.object(board, "record", side_effect=AssertionError("redundant Git read of a finished commit")):
            replay = board.commit(**args)
        self.assertEqual(replay["sha"], published)
        self.assertTrue(replay["board"]["recorded"])
        self.assertEqual(self.git("rev-parse", "HEAD"), peer)
        self.assertEqual(path.read_bytes(), b"later draft")
        self.assertEqual([e["sha"] for e in board.read(self.project)["entries"]], [published])

    def test_original_candidate_survives_gc_and_resumes_without_reading_new_draft(self):
        path = self.repo / "feature.txt"
        path.write_bytes(b"first version")
        args = dict(project=self.project, branch="agent/topic", message="feature", files=["feature.txt"],
                    request_id="interrupted-before-update")
        run = commit_request.run
        def interrupt(path, request_id, intent, submit, **options):
            def fail_after_prepare(before_publish):
                def disconnected(proof):
                    before_publish(proof)
                    raise OSError("session lost before updating the branch")
                return submit(disconnected)
            return run(path, request_id, intent, fail_after_prepare, **options)
        with patch.object(commit_request, "run", interrupt), self.assertRaises(core.HubError) as failed:
            board.commit(**args)
        self.assertEqual(failed.exception.details["code"], "commit_outcome_unknown")
        candidate = failed.exception.details["candidateSha"]
        self.assertTrue(candidate)
        self.assertFalse(self.git("branch", "--list", "agent/topic"))
        self.git("gc", "--prune=now")
        path.write_bytes(b"later draft")
        result = board.commit(**args)
        self.assertEqual(result["sha"], candidate)
        self.assertEqual(self.git("show", "agent/topic:feature.txt"), "first version")
        self.assertEqual(self.git("rev-list", "--count", "main..agent/topic"), "1")
        self.assertEqual(board.commit(**args)["sha"], candidate)
        self.assertEqual(path.read_bytes(), b"later draft")
        self.assertEqual([n["sha"] for n in board.read(self.project)["entries"]], [candidate])

    def test_published_transaction_never_writes_a_later_shared_object(self):
        (self.repo / "work").write_bytes(b"original")
        args = dict(project=self.project, branch="topic", message="proof", files=["work"], request_id="published-case")
        run = core._run_git
        applied = False
        def cut_final_writes(path, *argv, **options):
            nonlocal applied
            if applied and argv[0] in ("hash-object", "mktag", "update-ref"):
                self.fail("redundant write after branch and published receipt were applied: " + argv[0])
            result = run(path, *argv, **options)
            if argv[:2] == ("update-ref", "--stdin") and result.returncode == 0:
                applied = True
            return result
        with patch.object(core, "_run_git", side_effect=cut_final_writes):
            first = board.commit(**args)
            (self.repo / "work").write_bytes(b"later")
            second = board.commit(**args)
        self.assertTrue(applied)
        self.assertEqual(first["sha"], second["sha"])
        self.assertTrue(second["replayed"])
        self.assertEqual(self.git("show", "topic:work"), "original")
        self.assertEqual(self.git("rev-list", "--count", "main..topic"), "1")
        self.assertEqual(len(board.read(self.project)["entries"]), 1)
        journal_ref = self.git("for-each-ref", "--format=%(refname)", "refs/project-hub/commit-requests")
        self.assertEqual(json.loads(self.git("cat-file", "-p", journal_ref).partition("\n\n")[2])["phase"], "published")
        # A receipt alone cannot prove a target ref write on a damaged file server.
        self.git("update-ref", "-d", "refs/heads/topic", first["sha"])
        with self.assertRaises(core.HubError) as missing_branch:
            board.commit(**args)
        self.assertIsNone(missing_branch.exception.details["committed"])
        self.assertEqual(self.git("branch", "--list", "topic"), "")

    def test_two_checked_out_finalizers_read_the_winning_sha_outside_the_repository_lock(self):
        other_data = self.root / "other-hub"
        def cli(*args):
            return json.loads(subprocess.check_output([sys.executable, str(core.ROOT / "hub.py"), "--data",
                              str(other_data), "--json", *args], encoding="utf-8", timeout=15))
        other_id = cli("add", str(self.repo))["id"]
        entered, release = threading.Event(), threading.Event()
        save = commit_request._Journal.save
        def late_save(journal, phase, **fields):
            if phase == "done":
                self.assertIsNone(getattr(core._git_extra, "write_lock_fd", None))
                entered.set()
                self.assertTrue(release.wait(20))
            return save(journal, phase, **fields)
        with patch.object(commit_request._Journal, "save", late_save), ThreadPoolExecutor(1) as pool:
            late = pool.submit(board.commit, self.project, "main", "one operation", allow_empty=True,
                               request_id="two-finalizers")
            try:
                self.assertTrue(entered.wait(15))
                winner = cli("commit", "id:" + other_id, "-b", "main", "-m", "one operation",
                             "--allow-empty", "--request-id", "two-finalizers")
            finally:
                release.set()
            slower = late.result(timeout=15)
        self.assertEqual(slower["sha"], winner["sha"])
        self.assertTrue(slower["replayed"])
        self.assertTrue(slower["board"]["recorded"] and winner["board"]["recorded"])
        self.assertEqual(self.git("rev-list", "--count", "main"), "2")
