import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import core, git_view, server


class LargeGitViewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "repo"
        self.path.mkdir()
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                                                  "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
                                                  "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid"}))
        self.git("init", "-qb", "main")
        self.enterContext(patch.object(server, "_project", return_value={"id": "fixture", "path": str(self.path)}))

    def git(self, *args, data=None):
        return subprocess.check_output(["git", "-C", str(self.path), *args], input=data, timeout=60)

    def test_status_pages_cover_twenty_five_thousand_real_tracked_deletions(self):
        records = "".join(f"M 100644 :1 packages/module-{i:05d}.txt\n" for i in range(25_000))
        stream = "blob\nmark :1\ndata 1\nx\ncommit refs/heads/main\ncommitter QA <qa@example.invalid> 1000000000 +0000\ndata 4\nbase\n"
        self.git("fast-import", "--quiet", data=(stream + records + "\ndone\n").encode())
        self.git("read-tree", "HEAD")  # Populate the real index only: all tracked paths are now deleted.
        summary = core.git_info(str(self.path), change_limit=0)
        self.assertEqual((summary["changeCount"], summary["changes"]), (25_000, []))
        page = core.git_info(str(self.path), change_offset=24_990, change_limit=7)
        self.assertEqual(page["nextChangeOffset"], 24_997)
        tail = core.git_info(str(self.path), change_offset=page["nextChangeOffset"], change_limit=7)
        self.assertIsNone(tail["nextChangeOffset"])
        self.assertEqual([c["path"] for c in page["changes"] + tail["changes"]],
                         [f"packages/module-{i:05d}.txt" for i in range(24_990, 25_000)])
        raw = b"R  new\0old\0 M tail\0"
        items, count = core._status_page(raw, offset=1, limit=1)
        self.assertEqual((items[0]["path"], count), ("tail", 2))

    def test_history_pages_pin_the_tip_when_new_commits_arrive(self):
        stream = []
        for i in range(2_500):
            message = f"revision {i}"
            stream.append(f"commit refs/heads/main\ncommitter QA <qa@example.invalid> {1000000000+i} +0000\n"
                          f"data {len(message)}\n{message}\n\n")
        self.git("fast-import", "--quiet", data=("".join(stream) + "done\n").encode())
        endpoint = "/api/projects/fixture/log"
        page = server.api_get(endpoint, {"ref": ["main"], "pageSize": ["80"]})
        self.assertEqual((len(page["commits"]), page["commits"][0]["subject"], page["hasMore"]), (80, "revision 2499", True))
        self.git("commit", "--allow-empty", "-qm", "newer")
        tail = server.api_get(endpoint, {"ref": [page["revision"]], "offset": ["2480"], "pageSize": ["80"]})
        self.assertFalse(tail["hasMore"])
        self.assertEqual([c["subject"] for c in tail["commits"]], [f"revision {i}" for i in reversed(range(20))])
        self.assertEqual(server.api_get(endpoint, {"n": ["1"]})[0]["subject"], "newer")

    def test_large_patch_reports_truncation_and_exact_stats(self):
        generated = self.path / "generated.txt"
        generated.write_bytes(b"row\n" * 100_000)
        delta = server.api_get("/api/projects/fixture/diff", {"path": [generated.name]})
        self.assertTrue(delta["truncated"])
        self.assertLessEqual(delta["diff"].count("\n"), git_view.PATCH_LINES)
        self.assertLessEqual(len(delta["diff"].encode()), git_view.PATCH_BYTES)
        self.git("add", generated.name)
        staged = core.git_diff_preview(str(self.path), generated.name, staged=True)
        self.assertTrue(staged["truncated"])
        self.git("commit", "-qm", "generated code")
        detail = server.api_get("/api/projects/fixture/commit", {"sha": ["HEAD"], "fileLimit": ["0"]})
        self.assertEqual((detail["added"], detail["deleted"], detail["fileCount"], detail["files"]), (100_000, 0, 1, []))
        self.assertTrue(detail["truncated"] and detail["filesTruncated"])
        self.assertFalse(core.git_diff_preview(str(self.path), generated.name)["truncated"])
        other = self.path / "renamed.txt"
        self.git("mv", generated.name, other.name)
        self.git("commit", "-qm", "rename")
        item = core.git_show_commit(str(self.path), "HEAD")
        self.assertFalse(item["truncated"])
        self.assertEqual((item["added"], item["deleted"], item["fileCount"]), (0, 0, 1))
        self.assertIn(other.name, item["files"][0]["path"])
