"""A single-address preview must remain bound to its configuration through pre-push."""
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import core, push_conflict, push_review


class HookPushUrlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "source"
        self.repo.mkdir()
        for change in (patch.object(core, "DATA_DIR", root / "data"),
                       patch.object(core, "REGISTRY_FILE", root / "data" / "hub.json"),
                       patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})):
            change.start()
            self.addCleanup(change.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Tester")
        self.git("config", "user.email", "tester@example.invalid")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.first, self.second = (root / "first.git").as_posix(), (root / "second.git").as_posix()
        for destination in (self.first, self.second):
            self.git("clone", "--bare", "-q", str(self.repo), destination)
        self.git("remote", "add", "origin", self.first)
        self.git("remote", "set-url", "--push", "origin", self.first)
        self.git("commit", "--allow-empty", "-qm", "pending")
        self.project = core.add_project(str(self.repo))
        self.token = self.push()["previewId"]
        self.hook = self.repo / ".git" / "hooks" / "pre-push"

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", "-C", str(cwd or self.repo), *args], timeout=20,
                                       encoding="utf-8").strip()

    def push(self, token=None):
        return core.push_project(self.project, "main", "origin", "main", token is None, token)

    def install(self, script):
        self.hook.write_bytes(("#!/bin/sh\n" + script + "\n").encode("utf-8"))
        self.hook.chmod(0o700)

    def check_stale(self, failure, current):
        details = failure.details
        self.assertEqual((details["code"], details["changes"]), ("preview_stale", ["push_urls"]))
        self.assertEqual((details["previewUrls"], details["pushUrls"]), ([self.first], current))
        self.assertEqual(details["conflict"]["currentUrls"], current)
        self.assertEqual(details["conflict"]["previousUrls"], [self.first])
        self.assertEqual(push_review.read(self.project, self.token, status_only=True)["conflict"], details["conflict"])
        self.assertEqual([self.git("rev-parse", "main", cwd=dest) for dest in (self.first, self.second)], [self.base] * 2)
        self.assertIn("重新预演", str(failure))
        with self.assertRaises(core.HubError) as retry:
            self.push(self.token)
        self.assertEqual(retry.exception.details["conflict"], details["conflict"])

    def test_user_hook_replaces_push_url(self):
        self.install("git remote set-url --push origin " + shlex.quote(self.second))
        with self.assertRaises(core.HubError) as failure:
            self.push(self.token)
        self.check_stale(failure.exception, [self.second])
        self.hook.unlink()
        self.git("remote", "set-url", "--push", "origin", self.first)
        with self.assertRaises(core.HubError) as restored:
            self.push(self.token)
        self.assertEqual(restored.exception.details["conflict"], failure.exception.details["conflict"])
        self.git("remote", "set-url", "--push", "origin", self.second)
        fresh = self.push()
        self.assertNotEqual(fresh["previewId"], self.token)
        self.push(fresh["previewId"])
        self.assertEqual(self.git("rev-parse", "main", cwd=self.first), self.base)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.second), self.git("rev-parse", "HEAD"))

    def test_user_hook_adds_push_url_and_details_are_redacted(self):
        address = "https://sample-user:sample-password@example.invalid/project.git?trace=sample-query#private"
        self.install("git remote set-url --add --push origin " + shlex.quote(address))
        with self.assertRaises(core.HubError) as failure:
            self.push(self.token)
        self.check_stale(failure.exception, [self.first, "https://example.invalid/project.git"])
        receipt = str(failure.exception) + json.dumps(failure.exception.details) + core.REGISTRY_FILE.read_text("utf-8")
        for secret in ("sample-user", "sample-password", "sample-query", "#private"):
            self.assertNotIn(secret, receipt)

    def test_address_added_before_user_hook_stops_first_write(self):
        marker = self.repo / "original-hook-ran"
        self.install("echo invoked > original-hook-ran")
        run_git = core._run_git

        def change_before_git(path, *args, **kwargs):
            if "push" in args:
                self.git("remote", "set-url", "--add", "--push", "origin", self.second)
            return run_git(path, *args, **kwargs)

        with patch.object(core, "_run_git", side_effect=change_before_git), self.assertRaises(core.HubError) as failure:
            self.push(self.token)
        self.check_stale(failure.exception, [self.first, self.second])
        self.assertFalse(marker.exists())

    def test_multi_address_hook_change_stops_before_writing(self):
        self.git("remote", "set-url", "--add", "--push", "origin", self.second)
        self.token = self.push()["previewId"]
        # Formal confirmation simulates both destinations first. Mutate the
        # configured list inside the original hook on the first real write.
        self.install("echo called >> calls\n"
                     "if test $(wc -l < calls) = 3; then git config --add remote.origin.pushurl "
                     "'https://user:sample-secret@example.invalid/repo?key=hidden'; fi")
        with self.assertRaises(core.HubError) as failure:
            self.push(self.token)
        details = failure.exception.details
        self.assertEqual(details["code"], "preview_stale")
        self.assertEqual(details["changes"], ["push_urls"])
        self.assertEqual(details["previewUrls"], [self.first, self.second])
        self.assertEqual(details["pushUrls"], [self.first, self.second, "https://example.invalid/repo"])
        self.assertEqual([r["status"] for r in details["destinations"]], ["changed", "not_attempted"])
        self.assertEqual([self.git("rev-parse", "main", cwd=d) for d in (self.first, self.second)], [self.base] * 2)
        review = push_review.read(self.project, self.token, status_only=True)
        self.assertEqual(review["conflict"], details["conflict"])
        for secret in ("sample-secret", "?key=hidden"):
            self.assertNotIn(secret, json.dumps(details) + core.REGISTRY_FILE.read_text("utf8"))

    def test_hook_change_after_first_write_keeps_the_reason_for_agent_and_review(self):
        self.git("remote", "set-url", "--add", "--push", "origin", self.second)
        self.token = self.push()["previewId"]
        self.install("echo called >> calls\n"
                     "if test $(wc -l < calls) = 4; then git config --add remote.origin.pushurl ../third.git; fi")
        with self.assertRaises(core.HubError) as failure:
            self.push(self.token)
        details = failure.exception.details
        self.assertEqual(details["changes"], ["push_urls"])
        self.assertEqual([r["status"] for r in details["destinations"]], ["pushed", "changed"])
        self.assertEqual(self.git("rev-parse", "main", cwd=self.first), self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("rev-parse", "main", cwd=self.second), self.base)
        review = push_review.read(self.project, self.token, status_only=True)
        self.assertEqual(review["delivery"]["changes"], ["push_urls"])
        self.assertEqual(review["delivery"]["destinations"], details["destinations"])
        saved = core.active_preview_snapshot(self.project["id"], self.token)
        self.assertEqual(push_conflict.inspect(self.project, saved).details["conflict"], details["conflict"])
        with self.assertRaises(core.HubError) as declined:
            core.decline_preview(self.project["id"], self.token, "stop")
        self.assertEqual(declined.exception.details["destinations"], details["destinations"])
