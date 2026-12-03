"""Faults on both sides of a real Git ref update must not create a second commit."""
import errno
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import board, core


class NetworkCommitPublishTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = temp.name
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}))
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "QA")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.logAllRefUpdates", "false")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], encoding="utf-8").strip()

    def test_lost_ack_after_another_writer_advances_returns_our_original_commit(self):
        for branch in ("topic", "main"):
            with self.subTest(branch=branch):
                real = core._run_git
                prepared, written = [], []
                ref = "refs/heads/" + branch
                def lose_ack(path, *args, **opts):
                    result = real(path, *args, **opts)
                    if args[:2] == ("update-ref", ref) or ("commit" in args and "-m" in args):
                        self.assertEqual(result.returncode, 0, result.stderr)
                        ours = self.git("rev-parse", ref)
                        written.append(ours)
                        peer = self.git("commit-tree", ours + "^{tree}", "-p", ours, "-m", "peer")
                        self.git("update-ref", "-m", "peer", ref, peer, ours)
                        return subprocess.CompletedProcess(args, 128, b"", b"I/O failure reading reply")
                    return result
                with patch.object(core, "_run_git", side_effect=lose_ack):
                    receipt = core.commit_to_branch(self.repo, branch, "release  one\nsecond line", allow_empty=True,
                                                    before_publish=prepared.append)
                self.assertEqual(written, [receipt["sha"]])
                self.assertTrue(receipt["recovered"])
                self.assertEqual(self.git("rev-parse", branch + "^"), receipt["sha"])
                self.assertEqual(self.git("rev-list", "--count", self.base + ".." + branch), "2")
                self.assertEqual(core.reconcile_commit(self.repo, prepared[0]), receipt)

    def test_unreadable_result_reconciles_after_connection_returns(self):
        for branch in ("topic", "main"):
            with self.subTest(branch=branch):
                real, prepared = core._run_git, []
                disconnected = False
                def drop(path, *args, **opts):
                    nonlocal disconnected
                    if disconnected:
                        raise OSError(errno.ENETDOWN, "test transport is down")
                    result = real(path, *args, **opts)
                    if args[:2] == ("update-ref", "refs/heads/" + branch) or ("commit" in args and "-m" in args):
                        self.assertEqual(result.returncode, 0, result.stderr)
                        disconnected = True
                        raise subprocess.TimeoutExpired(args, 1)
                    return result
                with patch.object(core, "_run_git", side_effect=drop), self.assertRaises(core.HubError) as error:
                    core.commit_to_branch(self.repo, branch, "new", allow_empty=True, before_publish=prepared.append)
                self.assertEqual(error.exception.details["code"], "commit_outcome_unknown")
                self.assertIsNone(error.exception.details["committed"])
                self.assertEqual(error.exception.details["recovery"], prepared[0])
                receipt = core.reconcile_commit(self.repo, prepared[0])
                self.assertEqual(receipt["sha"], self.git("rev-parse", branch))
                self.assertEqual(self.git("rev-list", "--count", self.base + ".." + branch), "1")

    def test_before_update_failure_does_not_attribute_an_unrelated_commit(self):
        real, prepared = core._run_git, []
        def never_written(path, *args, **opts):
            if args[:2] == ("update-ref", "refs/heads/topic"):
                raise OSError(errno.ENETDOWN, "lost write outcome")
            return real(path, *args, **opts)
        with patch.object(core, "_run_git", side_effect=never_written), self.assertRaises(core.HubError) as error:
            core.commit_to_branch(self.repo, "topic", "agent", allow_empty=True, before_publish=prepared.append)
        self.assertIsNone(error.exception.details["committed"])
        self.git("branch", "topic", self.base)
        with self.assertRaises(core.HubError) as retry:
            core.reconcile_commit(self.repo, prepared[0])
        self.assertEqual(retry.exception.details["code"], "commit_outcome_unknown")
        self.assertEqual(self.git("rev-parse", "topic"), self.base)

    def test_checkout_rolls_back_before_probe_still_returns_original_receipt(self):
        real, written = core._run_git, []
        def lost_after_reset(path, *args, **opts):
            result = real(path, *args, **opts)
            if "commit" in args and "-m" in args:
                self.assertEqual(result.returncode, 0)
                written.append(self.git("rev-parse", "HEAD"))
                self.git("update-ref", "-m", "peer rollback", "refs/heads/main", self.base, written[0])
                return subprocess.CompletedProcess(args, 1, b"", b"disconnected")
            return result
        with patch.object(core, "_run_git", side_effect=lost_after_reset):
            recovered = core.commit_to_branch(self.repo, "main", "agent", allow_empty=True)
        self.assertTrue(recovered["recovered"])
        self.assertEqual([recovered["sha"]], written)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_checked_out_receipt_reports_a_stale_ref_without_a_prepared_candidate(self):
        prepared = []
        sha = core.commit_to_branch(self.repo, "main", "agent", allow_empty=True, before_publish=prepared.append)["sha"]
        self.assertNotIn("candidateSha", prepared[0])
        ref = "refs/heads/main"
        self.git("update-ref", "-m", "rollback", ref, self.base, sha)
        peer = self.git("commit-tree", self.base + "^{tree}", "-p", self.base, "-m", "peer")
        self.git("update-ref", "-m", "advance", ref, peer, self.base)
        with patch.object(core, "_commit_ref", return_value=self.base), self.assertRaises(core.HubError) as stale:
            core.reconcile_commit(self.repo, prepared[0])
        self.assertEqual(stale.exception.details["reason"], "reflog_not_current")
        self.assertEqual(stale.exception.details["visibleReflogHead"], peer)
        self.assertEqual(stale.exception.details["candidateSha"], sha)
        self.assertTrue(stale.exception.details["retryable"])
        self.assertEqual(core.reconcile_commit(self.repo, prepared[0])["sha"], sha)
        self.assertEqual(self.git("rev-parse", ref), peer)

    def test_unreadable_source_or_target_never_becomes_delete_or_new_branch(self):
        tracked = Path(self.repo) / "work.txt"
        tracked.write_bytes(b"keep")
        self.git("add", "work.txt")
        self.git("commit", "-qm", "tracked")
        self.git("branch", "topic")
        prior = self.git("rev-parse", "topic")
        prepared = []
        real_lstat = os.lstat
        def unavailable(item, *args, **opts):
            if Path(item) == tracked:
                raise OSError(errno.ENETDOWN, "file server offline")
            return real_lstat(item, *args, **opts)
        with patch.object(os, "lstat", side_effect=unavailable), self.assertRaises(core.HubError) as source:
            core.commit_to_branch(self.repo, "topic", "agent", ["work.txt"], before_publish=prepared.append)
        self.assertIs(source.exception.details["committed"], False)
        real = core._run_git
        def fail_ref_read(path, *args, **opts):
            if args[0] == "rev-parse" and args[-1] == "refs/heads/topic":
                return subprocess.CompletedProcess(args, 128, b"", b"network failure")
            return real(path, *args, **opts)
        with patch.object(core, "_run_git", side_effect=fail_ref_read), self.assertRaises(core.HubError) as target:
            core.commit_to_branch(self.repo, "topic", "agent", ["work.txt"], before_publish=prepared.append)
        self.assertEqual(target.exception.details["code"], "repository_unavailable")
        self.assertEqual(prepared, [])
        self.assertEqual(self.git("rev-parse", "topic"), prior)
        self.assertEqual(self.git("show", "topic:work.txt"), "keep")

    def test_hook_commit_with_same_subject_cannot_supply_another_requests_receipt(self):
        path = Path(self.repo)
        hook = path / ".git/hooks/pre-commit"
        hook.write_bytes(b'#!/bin/sh\nset -e\n'
                         b'export GIT_INDEX_FILE="$(git rev-parse --absolute-git-dir)/hook-index"\n'
                         b'git read-tree HEAD\ngit add -- peer.txt\n'
                         b'git commit --no-verify -qm "same subject"\nexit 1\n')
        hook.chmod(0o755)
        (path / "agent.txt").write_bytes(b"requested")
        (path / "peer.txt").write_bytes(b"hook change")
        project = {"id": "test", "path": self.repo}
        with tempfile.TemporaryDirectory() as data, patch.object(core, "DATA_DIR", Path(data)):
            for _ in range(2):
                with self.assertRaises(core.HubError) as error:
                    board.commit(project, "main", "same subject", ["agent.txt"], request_id="same-subject")
                self.assertEqual(error.exception.details["code"], "commit_outcome_unknown")
                self.assertEqual(error.exception.details["reason"], "commit_evidence_mismatch")
                self.assertIsNone(error.exception.details["committed"])
            self.assertFalse(board.path_for(project).exists())
        self.assertEqual(self.git("ls-tree", "--name-only", "HEAD"), "peer.txt")
        self.assertEqual(self.git("rev-list", "--count", self.base + "..HEAD"), "1")
        self.assertEqual((path / "agent.txt").read_bytes(), b"requested")

    def test_partial_checked_out_commit_recovers_without_including_other_staged_files(self):
        path = Path(self.repo)
        (path / "agent").write_bytes(b"selected")
        (path / "peer").write_bytes(b"previously staged")
        self.git("add", "peer")
        real = core._run_git
        def lose_reply(cwd, *args, **options):
            result = real(cwd, *args, **options)
            if "commit" in args and "-m" in args:
                self.assertEqual(result.returncode, 0, result.stderr)
                raise OSError(errno.ENETDOWN, "commit acknowledgement lost")
            return result
        with patch.object(core, "_run_git", side_effect=lose_reply):
            result = core.commit_to_branch(self.repo, "main", "partial", ["agent"])
        self.assertTrue(result["recovered"])
        self.assertEqual(result["sha"], self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("ls-tree", "--name-only", "HEAD"), "agent")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "peer")

    def prepare_without_delivery(self):
        ref = "refs/project-hub/commit-requests/01/" + "a" * 62
        pending = core.git(self.repo, "hash-object", "-w", "--stdin", input="pending").strip()
        done = core.git(self.repo, "hash-object", "-w", "--stdin", input="published").strip()
        self.git("update-ref", ref, pending)
        receipt = {"receiptRef": ref, "pendingOid": pending, "doneOid": done}
        proofs = []
        def prepare(proof):
            proofs.append(proof)
            return receipt
        real = core._run_git
        def disconnect(path, *args, **opts):
            if args[:2] == ("update-ref", "--stdin"):
                raise OSError(errno.ENETDOWN, "request not received")
            return real(path, *args, **opts)
        (Path(self.repo) / "file").write_bytes(b"captured")
        with patch.object(core, "_run_git", side_effect=disconnect), self.assertRaises(core.HubError):
            core.commit_to_branch(self.repo, "topic", "agent", ["file"], before_publish=prepare)
        return proofs[0], receipt

    def test_resume_publishes_only_the_prepared_object_and_seals_receipt(self):
        recovery, receipt = self.prepare_without_delivery()
        (Path(self.repo) / "file").write_bytes(b"unrelated edit after outage")
        first = core.reconcile_commit(self.repo, recovery, receipt=receipt)
        self.assertTrue(first["recovered"])
        self.assertEqual(first["sha"], recovery["candidateSha"])
        self.assertEqual(self.git("show", "topic:file"), "captured")
        self.assertEqual((Path(self.repo) / "file").read_bytes(), b"unrelated edit after outage")
        self.assertEqual(self.git("rev-parse", receipt["receiptRef"]), receipt["doneOid"])
        self.assertEqual(core.reconcile_commit(self.repo, recovery, receipt=receipt), first)
        self.assertEqual(self.git("rev-list", "--count", self.base + "..topic"), "1")

    def test_case_alias_cannot_update_checked_out_branch_as_an_off_checkout_commit(self):
        self.git("config", "core.ignorecase", "true")
        with self.assertRaises(core.HubError) as caught:
            core.commit_to_branch(self.repo, "MAIN", "alias", allow_empty=True)
        self.assertEqual(caught.exception.details["code"], "commit_branch_checked_out")
        self.assertEqual(self.git("rev-parse", "main"), self.base)

    def test_unreadable_baseline_is_retryable_without_a_false_history_conflict(self):
        self.git("commit", "-qm", "peer", "--allow-empty")
        peer = self.git("rev-parse", "HEAD")
        (Path(self.repo) / "work").write_bytes(b"pending")
        real = core._run_git
        for command, code in (("rev-parse", 128), ("merge-base", 128), ("merge-base", 1), ("diff", 128)):
            with self.subTest(command=command, code=code):
                def unavailable(path, *args, **options):
                    if args[0] == command and (command != "rev-parse" or args[-1] == self.base + "^{commit}"):
                        return subprocess.CompletedProcess(args, code, b"", b"Input/output error")
                    return real(path, *args, **options)
                with patch.object(core, "_run_git", side_effect=unavailable), self.assertRaises(core.HubError) as error:
                    core.commit_to_branch(self.repo, "main", "agent", ["work"], expected_head=self.base)
                self.assertEqual(error.exception.details["code"], "repository_unavailable")
                self.assertIs(error.exception.details["committed"], False)
                self.assertTrue(error.exception.details["retryWithSameRequestId"])
                self.assertEqual(error.exception.details["actualHead"], peer)
                self.assertEqual(self.git("rev-parse", "HEAD"), peer)
        unrelated = self.git("commit-tree", "HEAD^{tree}", "-m", "unrelated root")
        with self.assertRaises(core.HubError) as diverged:
            core.commit_to_branch(self.repo, "main", "agent", ["work"], expected_head=unrelated)
        self.assertEqual(diverged.exception.details["reason"], "history_changed")
        recovered = core.commit_to_branch(self.repo, "main", "agent", ["work"], expected_head=self.base)
        self.assertEqual(self.git("show", recovered["sha"] + ":work"), "pending")

    def test_legacy_cas_race_then_read_failure_preserves_the_peer_commit(self):
        (Path(self.repo) / "work").write_bytes(b"pending")
        real = core._run_git
        peer = self.git("commit-tree", "HEAD^{tree}", "-p", self.base, "-m", "peer")
        for command in ("merge-base", "merge-tree"):
            with self.subTest(command=command):
                self.git("branch", "-f", "topic", self.base)
                def peer_then_unavailable(path, *args, **options):
                    if args[:2] == ("update-ref", "refs/heads/topic"):
                        self.git("update-ref", "refs/heads/topic", peer, self.base)
                    if args[0] == command:
                        raise OSError(errno.ENETDOWN, "file server unreachable")
                    return real(path, *args, **options)
                with patch.object(core, "_run_git", side_effect=peer_then_unavailable), self.assertRaises(core.HubError) as error:
                    core.commit_to_branch(self.repo, "topic", "agent", ["work"])
                self.assertEqual(error.exception.details["code"], "repository_unavailable")
                self.assertIs(error.exception.details["committed"], False)
                self.assertEqual(self.git("rev-parse", "topic"), peer)
                self.assertEqual(self.git("rev-list", "--count", self.base + "..topic"), "1")

    def test_resume_stops_after_advance_and_rollback_or_a_checkout(self):
        self.git("update-ref", "--create-reflog", "-m", "fixture", "refs/heads/topic", self.base)
        recovery, receipt = self.prepare_without_delivery()
        peer = self.git("commit-tree", "HEAD^{tree}", "-p", self.base, "-m", "peer")
        self.git("update-ref", "-m", "advance", "refs/heads/topic", peer, self.base)
        with self.assertRaises(core.HubError) as advanced:
            core.reconcile_commit(self.repo, recovery, receipt)
        self.assertEqual(advanced.exception.details["reason"], "target_changed")
        self.assertTrue(advanced.exception.details["requiresReview"])
        self.git("update-ref", "-m", "rollback", "refs/heads/topic", self.base, peer)
        with self.assertRaises(core.HubError) as reset:
            core.reconcile_commit(self.repo, recovery, receipt)
        self.assertEqual(reset.exception.details["reason"], "target_history_changed")
        self.assertEqual(self.git("rev-parse", "topic"), self.base)
        self.assertEqual(self.git("rev-parse", receipt["receiptRef"]), receipt["pendingOid"])
        self.git("switch", "-q", "topic")
        recovery["refGeneration"] = core._ref_generation(self.repo, recovery["ref"])
        with self.assertRaises(core.HubError) as checked:
            core.reconcile_commit(self.repo, recovery, receipt)
        self.assertEqual(checked.exception.details["reason"], "branch_checked_out")
