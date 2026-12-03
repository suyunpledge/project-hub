import json
import os
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from hub import board, core, mcp_server, push_review, server


class SyncReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                                     "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
                                     "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid"})
        env.start()
        self.addCleanup(env.stop)
        data = patch.object(core, "DATA_DIR", self.root / "data")
        data.start()
        self.addCleanup(data.stop)
        self.repo = self.root / "local"
        self.repo.mkdir()
        self.project = {"id": "local", "path": str(self.repo)}
        self.git(self.repo, "init", "-qb", "main")
        self.base = self.commit(self.repo, "base", "")
        self.release = self.root / "release"
        self.git(self.repo, "clone", "-q", str(self.repo), str(self.release))
        self.remote = self.commit(self.release, "incoming.txt", "remote")
        self.git(self.repo, "remote", "add", "origin", str(self.repo))
        self.git(self.repo, "remote", "set-url", "--push", "origin", str(self.release))

    def git(self, path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args], encoding="utf-8").strip()

    def commit(self, repo, name, value):
        (repo / name).write_text(value, encoding="utf-8")
        self.git(repo, "add", name)
        self.git(repo, "commit", "-qm", name)
        return self.git(repo, "rev-parse", "HEAD")

    def test_sync_reads_push_destination_and_preserves_dirty_work(self):
        self.commit(self.repo, "local.txt", "local")
        self.git(self.repo, "commit", "--allow-empty", "-qm", "release checkpoint")
        (self.repo / "staged.txt").write_text("already staged")
        self.git(self.repo, "add", "staged.txt")
        (self.repo / "local.txt").write_text("unrelated in progress")
        result = core.sync_branch(self.project)
        self.assertEqual((result["status"], result["remoteSha"]), ("rebased", self.remote))
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD~2"), self.remote)
        self.assertEqual(self.git(self.repo, "log", "-1", "--format=%s"), "release checkpoint")
        self.assertEqual((self.repo / "local.txt").read_text(), "unrelated in progress")
        self.assertEqual((self.repo / "incoming.txt").read_text(), "remote")
        self.assertEqual(self.git(self.repo, "diff", "--cached", "--name-only"), "staged.txt")
        self.assertEqual(self.git(self.repo, "show", ":staged.txt"), "already staged")

    def test_http_and_mcp_enforce_the_same_git_receipt_guards(self):
        self.enterContext(patch.object(core, "REGISTRY_FILE", core.DATA_DIR / "hub.json"))
        project = core.add_project(str(self.repo))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        connection = HTTPConnection("127.0.0.1", httpd.server_port, timeout=10)
        self.addCleanup(connection.close)

        def post(operation, fields):
            connection.request("POST", f"/api/projects/{project['id']}/{operation}", json.dumps(fields),
                               headers={"Content-Type": "application/json", "X-Hub": "1"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())

        for operation, fields, code in (
                ("commit", {"message": "wrong baseline", "expectedHead": None}, "invalid_expected_head"),
                ("sync", {"expectedSha": None}, "invalid_expected_sha"),
                ("sync", {"expectedDestination": None}, "invalid_expected_destination"),
                ("sync", {"expectedSha": self.remote}, "unexpected_local_sha")):
            with self.subTest(operation=operation, fields=fields):
                status, receipt = post(operation, fields)
                agent = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "hub_" + operation, "arguments": {"project": "id:" + project["id"], **fields}}})["result"]
                self.assertEqual(status, 400)
                self.assertEqual(receipt["code"], code)
                self.assertTrue(agent["isError"])
                self.assertEqual(receipt, agent["structuredContent"])
                self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.base)
                self.assertFalse((self.repo / "incoming.txt").exists())
        status, result = post("sync", {"source": "upstream", "strategy": "", "remote": ""})
        self.assertEqual(status, 200)
        self.assertEqual(result["sha"], self.base)  # The desktop can explicitly read the fetch URL.
        status, result = post("sync", {})  # Omitted guards use the push destination.
        self.assertEqual(status, 200)
        self.assertEqual(result["sha"], self.remote)
        self.assertEqual(core.sync_branch(self.project)["nextPreviewArguments"]["expectedSha"], result["sha"])

    def test_locked_ref_and_overlapping_untracked_file_preserve_index(self):
        lock = self.repo / ".git/refs/heads/main.lock"
        lock.touch()
        try:
            with self.assertRaises(core.HubError) as caught:
                core.sync_branch(self.project)
            self.assertEqual(caught.exception.details["code"], "sync_ref_changed")
            self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
            self.assertFalse((self.repo / "incoming.txt").exists())
        finally:
            lock.unlink()
        (self.repo / "incoming.txt").write_text("uncommitted")
        with self.assertRaises(core.HubError) as caught:
            core.sync_branch(self.project)
        self.assertEqual(caught.exception.details["code"], "worktree_dirty_overlap")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertEqual((self.repo / "incoming.txt").read_text(), "uncommitted")

    def test_divergent_mirrors_are_identified(self):
        self.git(self.repo, "remote", "set-url", "--add", "--push", "origin", str(self.repo))
        with self.assertRaises(core.HubError) as caught:
            core.sync_branch(self.project)
        self.assertEqual(caught.exception.details["code"], "sync_remote_diverged")
        self.assertEqual([row["remoteTip"] for row in caught.exception.details["destinations"]], [self.remote, self.base])
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_preflight_identifies_each_range_and_source_revision(self):
        self.git(self.repo, "rm", "-q", "base")
        tip = self.commit(self.repo, "added.txt", "")
        bpath = board.ensure(self.project)
        bpath.write_text("\n".join(json.dumps({"sha": sha, "goal": "original"}) for sha in [tip] + ["later"] * 25))
        got = core._build_preflight_summary(self.project, str(self.repo), "main", tip,
                                            [self.base, None, tip], ["one", "two", "three"], False)
        self.assertNotIn("commitCount", got)
        self.assertEqual(got["boardGoal"], "original")
        self.assertEqual([c["commitCount"] for c in got["comparisons"]], [1, 2, 0])
        self.assertEqual([c["destinations"] for c in got["comparisons"]], [["one"], ["two"], ["three"]])
        files = push_review._compare(str(self.repo), self.base, tip)["files"]
        self.assertEqual({f["path"]: f["revision"] for f in files}, {"base": self.base, "added.txt": tip})

    def test_upstream_and_release_have_independent_destinations(self):
        self.git(self.repo, "branch", "tracking", self.base)
        self.git(self.repo, "fetch", "origin", "tracking:refs/remotes/origin/tracking")
        self.git(self.repo, "branch", "--set-upstream-to=origin/tracking", "main")
        info = core.git_info(str(self.repo))
        self.assertEqual((info["upstreamRemote"], info["upstreamBranch"]), ("origin", "tracking"))
        result = core.sync_branch(self.project, "main", "origin", "tracking", use_fetch_url=True)
        self.assertEqual(result["status"], "up_to_date")
        self.assertEqual(core.sync_branch(self.project)["sha"], self.remote)

    def test_large_range_preserves_visible_revisions_and_counts_every_file(self):
        bulk = 12000
        # Populate Git trees directly so the host file system never needs 24,000 test files.
        header = b"commit refs/heads/many\ncommitter QA <qa@example.invalid> 1000000000 +0000\n"
        stream = [b"blob\nmark :1\ndata 2\nx\n\nblob\nmark :2\ndata 1\n\x00\nblob\nmark :3\ndata 0\n\n",
                  header, b"data 4\nbase\nM 100644 :2 00-deleted.bin\nM 100644 :3 01-empty.txt\n"]
        stream.extend(f"M 100644 :1 retired/{i:05}.txt\n".encode() for i in range(bulk))
        stream.extend([b"\n", header, b"data 3\ntip\nD 00-deleted.bin\nD 01-empty.txt\nM 100644 :2 02-added.bin\n"])
        stream.extend(f"D retired/{i:05}.txt\nM 100644 :1 current/{i:05}.txt\n".encode() for i in range(bulk))
        subprocess.run(["git", "-C", str(self.repo), "fast-import", "--quiet"], input=b"".join(stream) + b"\n",
                       check=True, timeout=60)
        base = self.git(self.repo, "rev-parse", "many^")
        tip = self.git(self.repo, "rev-parse", "many")
        summary = core._build_preflight_summary(self.project, str(self.repo), "many", tip,
                                                [base, None, base, tip], ["A", "B", "C", "D"], False)
        existing, created, current = summary["comparisons"]
        self.assertEqual((existing["destinations"], existing["fileCount"], len(existing["files"])),
                         (["A", "C"], 2 * bulk + 3, 25))
        self.assertEqual([(row["path"], row["added"], row["deleted"], row["revision"])
                          for row in existing["files"][:3]],
                         [("00-deleted.bin", "-", "-", base), ("01-empty.txt", "0", "0", base),
                          ("02-added.bin", "-", "-", tip)])
        self.assertEqual((created["commitCount"], created["fileCount"], len(created["files"])), (2, bulk + 1, 25))
        self.assertTrue(all(row["revision"] == tip for row in created["files"]))
        self.assertEqual((current["fileCount"], current["files"]), (0, []))

    def test_conflicting_rebase_preserves_checkout_and_returns_path(self):
        self.commit(self.repo, "incoming.txt", "local conflict")
        before = self.git(self.repo, "rev-parse", "HEAD")
        with self.assertRaises(core.HubError) as caught:
            core.sync_branch(self.project)
        self.assertEqual(caught.exception.details["code"], "sync_conflict")
        self.assertEqual(caught.exception.details["conflictingFiles"], ["incoming.txt"])
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
