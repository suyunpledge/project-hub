"""Round-trip a commit receipt through the normal Agent push entry point."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import board, core, mcp_server, server


class CommitPushHandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data = root / "data"
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "hub.json"))
        self.enterContext(patch.dict(os.environ, {
            "PROJECT_HUB_DATA": str(data), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "QA", "GIT_COMMITTER_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
            "GIT_COMMITTER_EMAIL": "qa@example.invalid", "GH_TOKEN": "", "GITHUB_TOKEN": "",
        }))
        self.repo = root / "checkout"
        self.repo.mkdir()
        self.project = core.add_project(str(self.repo), name="服务")
        self.ref = "id:" + self.project["id"]
        other = root / "other"
        other.mkdir()
        core.add_project(str(other), name="服务")
        core.git(str(self.repo), "init", "-qb", "main")
        core.git(str(self.repo), "commit", "--allow-empty", "-qm", "base")
        self.remote = str(root / "origin.git")
        core.git(str(self.repo), "init", "--bare", "-qb", "main", self.remote)
        core.git(str(self.repo), "remote", "add", "origin", self.remote)

    def call(self, name, args, *, error=False):
        response = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}})["result"]
        self.assertEqual(response["isError"], error, response["content"])
        return response["structuredContent"]

    def test_cli_commit_off_checkout_survives_name_ambiguity_and_detects_branch_advance(self):
        path = self.repo / "file.txt"
        path.write_text("first", encoding="utf-8")
        receipt = json.loads(subprocess.check_output([
            sys.executable, str(core.ROOT / "hub.py"), "commit", self.ref, "-b", "agent/topic", "-m", "first",
            path.name, "--json"], timeout=20))
        args = receipt["nextPreviewArguments"]
        self.assertEqual(args, {"project": self.ref, "branch": "agent/topic", "expectedSha": receipt["sha"], "dryRun": True})
        self.assertEqual(self.call("hub_push", {**args, "project": "服务"}, error=True)["code"], "ambiguous_project")
        preview = self.call("hub_push", args)
        self.assertEqual((preview["sha"], preview["branch"]), (receipt["sha"], "agent/topic"))
        self.assertEqual(core.git(self.remote, "show-ref", check=False).strip(), "")

        path.write_text("second", encoding="utf-8")
        second = server.api_post("/api/projects/" + self.project["id"] + "/commit",
                                 {"branch": "agent/topic", "message": "second", "files": [path.name]})
        drift = self.call("hub_push", args, error=True)
        self.assertEqual((drift["code"], drift["expectedSha"], drift["actualSha"]),
                         ("unexpected_local_sha", receipt["sha"], second["sha"]))
        updated = self.call("hub_push", second["nextPreviewArguments"])
        self.assertEqual(self.call("hub_push", updated["pushArguments"])["sha"], second["sha"])
        self.assertEqual(core.git(self.remote, "rev-parse", "refs/heads/agent/topic").strip(), second["sha"])
        self.assertEqual(core.git(str(self.repo), "branch", "--show-current").strip(), "main")

    def test_post_commit_branch_advance_pins_note_and_preview_to_original_object(self):
        # The user's hook legitimately appends a second commit before Hub gets control back.
        hook = self.repo / ".git/hooks/post-commit"
        hook.write_bytes(b'#!/bin/sh\nset -e\noriginal=$(git rev-parse HEAD)\n'
                         b'extra=$(git commit-tree HEAD^{tree} -p "$original" -m followup)\n'
                         b'git update-ref -m followup HEAD "$extra" "$original"\n')
        hook.chmod(0o700)
        path = self.repo / "app.py"
        path.write_text("print(1)\n", encoding="utf-8")
        message = "agent change [related " + "f" * 40 + "]"
        receipt = self.call("hub_commit", {"project": self.ref, "message": message, "files": [path.name]})
        original = core.git(str(self.repo), "rev-parse", "HEAD^").strip()
        followup = core.git(str(self.repo), "rev-parse", "HEAD").strip()
        self.assertEqual(receipt["sha"], original)
        self.assertEqual(receipt["nextPreviewArguments"]["expectedSha"], original)
        note, = board.read(self.project)["entries"]
        self.assertEqual((note["sha"], note["files"]), (original, [path.name]))
        drift = self.call("hub_push", receipt["nextPreviewArguments"], error=True)
        self.assertEqual((drift["code"], drift["actualSha"]), ("unexpected_local_sha", followup))

    def test_baseline_accepts_disjoint_edits_and_identifies_overlapping_paths(self):
        status = self.call("hub_status", {"project": self.ref})
        base = status["headSha"]
        self.assertEqual(next(b["fullSha"] for b in status["branches"] if b["ref"] == "refs/heads/main"), base)
        peer_path = self.repo / "nested" / "peer.txt"
        peer_path.parent.mkdir()
        peer_path.write_bytes(b"peer result\n")
        self.call("hub_commit", {"project": self.ref, "message": "peer", "files": ["nested/peer.txt"]})
        local = self.repo / "local.txt"
        local.write_text("my result\n", encoding="utf-8")
        result = server.api_post("/api/projects/" + self.project["id"] + "/commit",
                                 {"message": "mine", "expectedHead": base, "files": ["local.txt"]})
        self.assertTrue(result["committed"])
        self.assertEqual(core.git(str(self.repo), "show", "HEAD:nested/peer.txt"), "peer result\n")
        peer_path.write_text("stale version\n", encoding="utf-8")
        args = {"project": self.ref, "message": "stale", "expectedHead": base, "files": ["./nested"]}
        conflict = self.call("hub_commit", args, error=True)
        self.assertEqual((conflict["code"], conflict["reason"], conflict["conflictingFiles"]),
                         ("commit_conflict", "overlapping_files", ["nested/peer.txt"]))
        self.assertEqual((conflict["expectedHead"], conflict["actualHead"]), (base, result["sha"]))
        self.assertEqual(core.git(str(self.repo), "diff", "--cached", "--name-only"), "")
        self.assertEqual(core.git(str(self.repo), "rev-parse", "HEAD").strip(), result["sha"])
        self.assertEqual(len(board.read(self.project)["entries"]), 2)
        self.assertEqual(self.call("hub_commit", {k: v for k, v in args.items() if k != "files"},
                                   error=True)["reason"], "whole_tree_changed")

    def test_off_checkout_guard_and_empty_file_selection(self):
        args = {"project": self.ref, "branch": "agent/shared", "message": "update"}
        base = self.call("hub_status", {"project": self.ref})["headSha"]
        (self.repo / "one.txt").write_text("one\n", encoding="utf-8")
        self.call("hub_commit", {**args, "expectedHead": base, "files": ["one.txt"]})
        (self.repo / "two.txt").write_text("two\n", encoding="utf-8")
        result = self.call("hub_commit", {**args, "expectedHead": base, "files": ["two.txt"]})
        check = self.call("hub_commit", {**args, "expectedHead": base, "files": ["one.txt"]}, error=True)
        self.assertEqual(check["conflictingFiles"], ["one.txt"])
        self.assertEqual(check["actualHead"], result["sha"])
        self.assertEqual(core.git(str(self.repo), "rev-parse", "main").strip(), base)
        self.assertEqual(self.call("hub_commit", {**args, "files": [], "ifChanged": True}, error=True)["error"],
                         "请选择要提交的文件")
        self.assertEqual(len(board.read(self.project)["entries"]), 2)

    def test_failed_note_and_detached_commit(self):
        board.path_for(self.project).write_text("broken JSON\n", encoding="utf-8")
        path = self.repo / "file.txt"
        path.write_text("change", encoding="utf-8")
        args = {"project": self.ref, "message": "change"}
        receipt = self.call("hub_commit", args)
        self.assertFalse(receipt["board"]["recorded"])
        self.assertEqual(receipt["board"]["retryArguments"]["sha"], receipt["nextPreviewArguments"]["expectedSha"])
        self.assertEqual(self.call("hub_push", receipt["nextPreviewArguments"])["sha"], receipt["sha"])
        self.assertNotIn("nextPreviewArguments", self.call("hub_commit", args, error=True))
        core.git(str(self.repo), "switch", "--detach", "-q", "HEAD")
        path.write_text("detached", encoding="utf-8")
        detached = self.call("hub_commit", args)
        self.assertIsNone(detached["nextPreviewArguments"])
        self.assertIn("分支", detached["nextPreviewHint"])
