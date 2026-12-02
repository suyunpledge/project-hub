import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import core, push_review


class PushTipAccuracyTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.repo = Path(tmp) / "workspace"
        self.remote = Path(tmp) / "mirror.git"
        self.repo.mkdir()
        data = Path(tmp) / "data"
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "hub.json"))
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                                                 "GH_TOKEN": "", "GITHUB_TOKEN": ""}))
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "QA")
        self.git("config", "user.email", "qa@example.invalid")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.git("init", "--bare", "-qb", "main", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "origin", "main")
        self.base = self.git("rev-parse", "main")
        self.project = core.add_project(str(self.repo))

    def git(self, *args, remote=False):
        return subprocess.check_output(["git", "-C", str(self.remote if remote else self.repo), *args],
                                       encoding="utf-8", timeout=15).strip()

    def push(self, preview=None):
        return core.push_project(self.project, None, None, None, preview is None,
                                 preview["previewId"] if preview else None)

    def hook(self, name, script, remote=False):
        path = (self.remote if remote else self.repo / ".git") / "hooks" / name
        path.write_bytes(("#!/bin/sh\n" + script + "\n").encode())
        path.chmod(0o700)
        return path

    def test_empty_updates_are_noop_only_when_porcelain_confirms(self):
        noop = self.push()
        self.assertEqual(noop["remoteTips"], [self.base])
        self.assertTrue(self.push(noop)["upToDate"])
        self.git("commit", "--allow-empty", "-qm", "release")
        preview = self.push()
        self.git("push", "-q", "origin", "main")
        with self.assertRaises(core.HubError) as raised:
            self.push(preview)
        self.assertEqual(raised.exception.details["changes"], ["remote_tip"])
        self.assertEqual(self.git("rev-parse", "main", remote=True), preview["sha"])

    def test_local_hook_rejection_and_server_policy_can_retry_same_preview(self):
        self.git("commit", "--allow-empty", "-qm", "release")
        preview = self.push()
        hook = self.hook("pre-push", 'cat >/dev/null\necho "checks pending" >&2\nexit 1')
        with self.assertRaises(core.HubError) as caught:
            self.push(preview)
        self.assertEqual((caught.exception.details["code"], caught.exception.details["reason"]),
                         ("push_rejected", "pre_push_hook"))
        self.assertIn("checks pending", str(caught.exception))
        hook.unlink()
        hook = self.hook("pre-receive", 'echo "cannot lock ref refs/heads/main: expected approval" >&2\nexit 1',
                         remote=True)
        with self.assertRaises(core.HubError) as caught:
            self.push(preview)
        self.assertEqual(caught.exception.details["code"], "push_rejected")
        self.assertEqual(push_review.read(self.project, preview["previewId"], status_only=True)["status"], "pending")
        self.assertEqual(self.git("rev-parse", "main", remote=True), self.base)
        hook.unlink()
        self.assertEqual(self.push(preview)["sha"], preview["sha"])

    def test_local_branch_changes_while_delegated_hook_is_running(self):
        self.git("commit", "--allow-empty", "-qm", "release")
        preview = self.push()
        hook = self.hook("pre-push", 'git commit --allow-empty -qm "another commit"')
        with self.assertRaises(core.HubError) as caught:
            self.push(preview)
        details = caught.exception.details
        self.assertEqual((details["code"], details["changes"]), ("preview_stale", ["local_sha"]))
        actual = self.git("rev-parse", "main")
        self.assertEqual((details["previewSha"], details["sha"]), (preview["sha"], actual))
        self.assertEqual(self.git("rev-parse", "main", remote=True), self.base)
        hook.unlink()
        self.assertEqual(self.push(self.push())["sha"], actual)

    def test_generic_server_refusal_after_peer_update_reports_exact_tip(self):
        self.git("commit", "--allow-empty", "-qm", "peer")
        peer = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", "HEAD:refs/heads/peer")
        self.git("commit", "--allow-empty", "-qm", "release")
        preview = self.push()
        self.hook("pre-push", 'git --git-dir="$2" update-ref refs/heads/main refs/heads/peer')
        self.hook("pre-receive", 'echo "policy refused update" >&2\nexit 1', remote=True)
        with self.assertRaises(core.HubError) as caught:
            self.push(preview)
        details = caught.exception.details
        self.assertEqual(details["code"], "preview_stale")
        row, = details["destinations"]
        self.assertEqual((row["previewTip"], row["remoteTip"], row["status"]), (self.base, peer, "changed"))
        self.assertEqual(self.git("rev-parse", "main", remote=True), peer)
