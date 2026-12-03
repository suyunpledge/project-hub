"""End-to-end verification of multi-agent conflict localization, per-branch previews,
shared worktree boards, and fresh-environment startup."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import board, core


class MultiAgentClosureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "fresh-data"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.env = {
            **os.environ,
            "PROJECT_HUB_DATA": str(self.data),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "agent",
            "GIT_COMMITTER_NAME": "agent",
            "GIT_AUTHOR_EMAIL": "agent@example.com",
            "GIT_COMMITTER_EMAIL": "agent@example.com",
        }
        self.enterContext(patch.object(core, "DATA_DIR", self.data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", self.data / "hub.json"))
        self.git("init", "-qb", "main")
        (self.repo / "shared.txt").write_text("line1\nbase\nline3\n", encoding="utf-8")
        (self.repo / "a.txt").write_text("a0\n", encoding="utf-8")
        (self.repo / "b.txt").write_text("b0\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "init")
        self.remote = self.root / "remote.git"
        self.git("init", "--bare", "-qb", "main", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "origin", "main")
        self.project = core.add_project(str(self.repo))
        self.pid = self.project["id"]

    def git(self, *args, path=None):
        return subprocess.check_output(
            ["git", "-C", str(path or self.repo), *args],
            env=self.env,
            timeout=15,
            encoding="utf-8",
        ).strip()

    def cli(self, *args, check=True):
        proc = subprocess.run(
            [sys.executable, str(core.ROOT / "hub.py"), "--data", str(self.data), *args, "--json"],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        return proc.returncode, json.loads(proc.stdout)

    def test_commit_conflict_locates_lines_commits_and_board_goal(self):
        base = self.git("rev-parse", "HEAD")
        (self.repo / "shared.txt").write_text("line1\nagent-a\nline3\n", encoding="utf-8")
        a_res = board.commit(
            self.project, "main", "fix: agent a", ["shared.txt"],
            goal="修正登录超时逻辑", expected_head=base,
        )
        self.assertTrue(a_res["committed"])

        (self.repo / "shared.txt").write_text("line1\nagent-b\nline3\n", encoding="utf-8")
        with self.assertRaises(core.HubError) as ctx:
            board.commit(
                self.project, "main", "fix: agent b", ["shared.txt"],
                goal="另一项修改", expected_head=base,
            )
        d = ctx.exception.details
        self.assertEqual(d["code"], "commit_conflict")
        self.assertFalse(d["committed"])
        self.assertEqual(d["conflictingFiles"], ["shared.txt"])
        self.assertIn({"path": "shared.txt", "line": 2, "revision": a_res["sha"]}, d["locations"])
        self.assertEqual(d["conflictingCommits"][0]["sha"], a_res["sha"])
        self.assertEqual(d["conflictingCommits"][0]["goal"], "修正登录超时逻辑")
        self.assertEqual(d["recentBoard"][0]["goal"], "修正登录超时逻辑")
        self.assertIn("shared.txt:2", str(ctx.exception))

    def test_conflict_markers_rejected_on_background_branch(self):
        (self.repo / "broken.txt").write_text(
            "ok\n<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> peer\n",
            encoding="utf-8",
        )
        with self.assertRaises(core.HubError) as ctx:
            board.commit(self.project, "agent/broken", "wip", ["broken.txt"])
        d = ctx.exception.details
        self.assertEqual(d["code"], "conflict_markers")
        self.assertFalse(d["committed"])
        self.assertEqual(d["conflictingFiles"], ["broken.txt"])
        self.assertEqual(d["locations"], [{"path": "broken.txt", "line": 2}])

    def test_multi_branch_push_previews_do_not_supersede_each_other(self):
        (self.repo / "a.txt").write_text("a1\n", encoding="utf-8")
        ca = board.commit(self.project, "agent/a", "feat a", ["a.txt"], goal="分支 A 改动")
        (self.repo / "b.txt").write_text("b1\n", encoding="utf-8")
        cb = board.commit(self.project, "agent/b", "feat b", ["b.txt"], goal="分支 B 改动")

        pa = core.push_project(self.project, "agent/a", "origin", "agent/a", dry_run=True, expected_sha=ca["sha"])
        pb = core.push_project(self.project, "agent/b", "origin", "agent/b", dry_run=True, expected_sha=cb["sha"])
        self.assertNotIn("replacesPreviewId", pb)

        history = core.push_history(self.pid)
        active_ids = {item["previewId"] for item in history["activePreviews"]}
        self.assertEqual(active_ids, {pa["previewId"], pb["previewId"]})

        ra = core.push_project(self.project, None, None, None, False, pa["previewId"])
        rb = core.push_project(self.project, None, None, None, False, pb["previewId"])
        self.assertEqual(ra["sha"], ca["sha"])
        self.assertEqual(rb["sha"], cb["sha"])
        self.assertEqual(self.git("rev-parse", "refs/heads/agent/a", path=self.remote), ca["sha"])
        self.assertEqual(self.git("rev-parse", "refs/heads/agent/b", path=self.remote), cb["sha"])

    def test_fresh_env_cli_and_shared_worktree_board_visibility(self):
        wt2 = self.root / "repo-wt2"
        self.git("worktree", "add", "-q", "-b", "agent/wt2", str(wt2))
        _, added = self.cli("add", str(wt2))
        wt2_id = added["id"]

        (self.repo / "a.txt").write_text("a2\n", encoding="utf-8")
        _, committed = self.cli(
            "commit", self.pid, "-m", "feat: handoff", "--goal", "主仓交接：已更新 API", "a.txt"
        )
        self.assertTrue(committed["committed"])

        _, status_wt2 = self.cli("status", wt2_id)
        _, info_wt2 = self.cli("info", wt2_id)
        _, board_wt2 = self.cli("board", wt2_id)

        self.assertEqual(status_wt2["recentBoard"][0]["goal"], "主仓交接：已更新 API")
        self.assertEqual(info_wt2["recentBoard"][0]["goal"], "主仓交接：已更新 API")
        self.assertEqual(board_wt2["entries"][-1]["goal"], "主仓交接：已更新 API")


if __name__ == "__main__":
    unittest.main()
