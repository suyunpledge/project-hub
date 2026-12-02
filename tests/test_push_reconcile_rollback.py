"""A confirmed delivery followed by a rollback must not authorize another write."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import core, push_review


class ReconcileRollbackTests(unittest.TestCase):
    def test_offline_probe_retains_previous_read_only_confirmation(self):
        sha = "a" * 40
        saved = {"sha": sha, "tips": [None, None], "delivery": {"destinations": [
            {"status": "at_target", "lastPushStatus": "unknown", "remoteTip": sha},
            {"status": "not_attempted"},
        ]}}
        context = {"project": "p", "remote": "origin", "target": "main", "sha": sha}
        # A received its first ever branch, was verified after a lost acknowledgement,
        # then went offline. On reconnect its branch has been removed.
        for observation, code in [({"status": "unknown"}, "push_outcome_unknown"),
                                  ({"status": "pending", "remoteTip": None}, "preview_stale")]:
            rows = [{"url": "A", "previewTip": None, **observation},
                    {"url": "B", "previewTip": None, "remoteTip": None, "status": "pending"}]
            with patch.object(core, "_read_destinations", return_value=rows), \
                    patch.object(core, "_set_push_attempt") as record, self.assertRaises(core.HubError) as failure:
                core._reconcile_push("", ["A", "B"], saved, context)
            self.assertEqual(failure.exception.details["code"], code)
            saved["delivery"] = record.call_args.kwargs["delivery"]
            self.assertEqual(saved["delivery"]["destinations"][0]["lastConfirmedTip"], sha)
        self.assertEqual([r["status"] for r in saved["delivery"]["destinations"]], ["changed", "not_attempted"])

    def test_retry_cannot_overwrite_a_rolled_back_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            with patch.object(core, "DATA_DIR", data), patch.object(core, "REGISTRY_FILE", data / "hub.json"), \
                    patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}):
                self.check_rollback(root)

    def check_rollback(self, root):
        repo = root / "work"
        repo.mkdir()
        def git(*args, cwd=repo):
            return subprocess.check_output(["git", "-C", str(cwd), *args], encoding="utf-8", timeout=15).strip()

        git("init", "-q", "-b", "main")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "tester")
        git("commit", "--allow-empty", "-qm", "base")
        base = git("rev-parse", "HEAD")
        first, second = root / "A.git", root / "B.git"
        git("remote", "add", "origin", str(first))
        for mirror in (first, second):
            git("clone", "--bare", "-q", str(repo), str(mirror))
            git("remote", "set-url", "--add", "--push", "origin", str(mirror))
        reject = second / "hooks" / "pre-receive"
        reject.write_bytes(b"#!/bin/sh\nexit 1\n")
        reject.chmod(0o700)
        (repo / "release.txt").write_text("release")
        git("add", "release.txt")
        git("commit", "-qm", "release")
        target = git("rev-parse", "HEAD")
        project = core.add_project(str(repo))
        def push(preview_id=None):
            return core.push_project(project, "main", "origin", "main", preview_id is None, preview_id)

        preview = push()
        token = preview["previewId"]
        with self.assertRaises(core.HubError) as partial:
            push(token)
        self.assertEqual([r["status"] for r in partial.exception.details["destinations"]], ["pushed", "rejected"])
        self.assertEqual(git("rev-parse", "main", cwd=first), target)
        reject.unlink()
        git("update-ref", "refs/heads/main", base, target, cwd=first)
        hook = repo / ".git" / "hooks" / "pre-push"
        marker = repo / "push-called"
        hook.write_bytes(b"#!/bin/sh\necho invoked >> push-called\n")
        hook.chmod(0o700)
        for _ in range(2):
            with self.assertRaises(core.HubError) as stale:
                push(token)
            details = stale.exception.details
            self.assertEqual(details["code"], "preview_stale")
            rows = details["destinations"]
            self.assertEqual([(r["url"], r["status"]) for r in rows], [(str(first), "changed"), (str(second), "not_attempted")])
            self.assertEqual((rows[0]["previewTip"], rows[0]["lastConfirmedTip"], rows[0]["remoteTip"]), (base, target, base))
            change, = details["conflict"]["destinations"]
            self.assertEqual((change["before"], change["after"], change["files"]), (target, base, ["release.txt"]))
            self.assertIn(target[:12], str(stale.exception))
            self.assertEqual(push_review.read(project, token, status_only=True)["delivery"]["destinations"], rows)
            self.assertFalse(marker.exists())
            self.assertEqual([git("rev-parse", "main", cwd=d) for d in (first, second)], [base, base])
        fresh = push()
        self.assertNotEqual(fresh["previewId"], token)
        self.assertEqual([r["status"] for r in push(fresh["previewId"])["destinations"]], ["pushed", "pushed"])
