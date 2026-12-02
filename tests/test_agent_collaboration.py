"""Real Git and isolated MCP sessions for project notes and conflict delivery."""
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from hub import board, core


class Client:
    def __init__(self, case, env):
        self.proc = subprocess.Popen([sys.executable, str(core.ROOT / "hub.py"), "mcp"], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
        case.addCleanup(self.close)
        self.inbox = queue.Queue()
        self.alerts = []
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.request("initialize", {})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self):
        for line in self.proc.stdout:
            self.inbox.put(json.loads(line))

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        self.reader.join(2)
        self.proc.stdout.close()

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params):
        self.send({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})
        while True:
            msg = self.inbox.get(timeout=25)
            if "id" in msg:
                return msg["result"]
            self.alerts.append(msg["params"]["data"])

    def tool(self, name, **args):
        return self.request("tools/call", {"name": name, "arguments": args})["structuredContent"]


class AgentCollaborationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "示例"
        self.repo.mkdir()
        data = self.root / "data"
        self.env = {**os.environ, "PROJECT_HUB_DATA": str(data), "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "tester", "GIT_COMMITTER_NAME": "tester",
                    "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_EMAIL": "t@example.com"}
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "hub.json"))
        self.project = core.add_project(str(self.repo))
        self.pid = self.project["id"]
        self.git("init", "-qb", "main")
        self.file = "共享 文件.txt"
        (self.repo / self.file).write_text("first\nbase\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.remote = self.root / "remote.git"
        self.git("init", "--bare", "-qb", "main", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "origin", "main")

    def git(self, *args, path=None):
        return subprocess.check_output(["git", "-C", str(path or self.repo), *args], env=self.env,
                                       timeout=15, encoding="utf-8").strip()

    def test_remote_conflict_notifies_only_preview_owner_and_locates_incoming_change(self):
        peer = self.root / "peer"
        self.git("clone", "-q", str(self.remote), str(peer))
        owner, observer = Client(self, self.env), Client(self, self.env)
        (self.repo / self.file).write_text("first\nours\n", encoding="utf-8")
        commit = owner.tool("hub_commit", project=self.pid, message="change file", goal="修正本地输出")
        self.assertTrue(commit["board"]["recorded"])
        self.assertEqual(owner.alerts[-1]["type"], "open_project_board")
        notes = owner.tool("hub_board", **commit["board"]["openArguments"])
        self.assertEqual((notes["entries"][0]["goal"], notes["entries"][0]["files"]), ("修正本地输出", [self.file]))
        preview = owner.tool("hub_push", project=self.pid, dryRun=True, expectedSha=commit["sha"])
        self.assertIn("previewId", preview, preview)
        (peer / self.file).write_text("first\ntheirs\n", encoding="utf-8")
        self.git("commit", "-qam", "peer change", path=peer)
        self.git("push", "-q", path=peer)
        incoming = self.git("rev-parse", "HEAD", path=peer)
        tracking = self.git("rev-parse", "origin/main")
        msg = owner.inbox.get(timeout=25)
        event = msg["params"]["data"]
        self.assertEqual((msg["method"], event["type"], event["previewId"]),
                         ("notifications/message", "push_conflict", preview["previewId"]))
        target = event["destinations"][0]
        stale = observer.tool("hub_push_review", project=self.pid, previewId=preview["previewId"], statusOnly=True)
        self.assertEqual((stale["status"], stale["conflict"]), ("stale", event))
        self.assertEqual((target["after"], target["overlapFiles"]), (incoming, [self.file]))
        self.assertIn({"path": self.file, "line": 2, "revision": incoming}, target["locations"])
        self.assertEqual(observer.request("ping", {}), {})
        self.assertEqual(observer.alerts, [])
        stopped = owner.tool("hub_push", project=self.pid, previewId=preview["previewId"])
        self.assertEqual(stopped["conflict"]["destinations"][0]["files"], [self.file])
        self.assertEqual(self.git("rev-parse", "main", path=self.remote), incoming)
        self.assertEqual(self.git("rev-parse", "origin/main"), tracking)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.repo / ".git/FETCH_HEAD").exists())

    def test_replacement_owner_gets_local_and_address_changes(self):
        old, current = Client(self, self.env), Client(self, self.env)
        first = old.tool("hub_push", project=self.pid, dryRun=True)
        second = current.tool("hub_push", project=self.pid, dryRun=True)
        self.assertNotEqual(first["previewId"], second["previewId"])
        (self.repo / self.file).write_text("first\nlocal change\n", encoding="utf-8")
        self.git("commit", "-qam", "local change")
        head = self.git("rev-parse", "HEAD")
        local = current.inbox.get(timeout=25)["params"]["data"]
        self.assertEqual((local["previewId"], local["changes"]), (second["previewId"], ["local_sha"]))
        self.assertIn({"path": self.file, "line": 2, "revision": head}, local["local"]["locations"])
        third = current.tool("hub_push", project=self.pid, dryRun=True)
        moved = str(self.root / "new-destination.git")
        self.git("remote", "set-url", "--push", "origin", moved)
        changed = current.inbox.get(timeout=25)["params"]["data"]
        self.assertEqual((changed["previewId"], changed["changes"]), (third["previewId"], ["push_urls"]))
        self.assertEqual((changed["previousUrls"], changed["currentUrls"]), ([str(self.remote)], [moved]))
        self.assertEqual(old.request("ping", {}), {})
        self.assertEqual(old.alerts, [])

    def test_unresolved_merge_has_worktree_line(self):
        self.git("switch", "-qc", "peer")
        (self.repo / self.file).write_text("first\npeer\n", encoding="utf-8")
        self.git("commit", "-qam", "peer")
        self.git("switch", "-q", "main")
        (self.repo / self.file).write_text("first\nours\n", encoding="utf-8")
        self.git("commit", "-qam", "ours")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "peer")
        agent = Client(self, self.env)
        result = agent.tool("hub_push", project=self.pid, dryRun=True)
        self.assertEqual(result["code"], "unmerged_files")
        loc = result["conflict"]["locations"][0]
        self.assertEqual((loc["path"], loc["line"]), (self.file, 2))
        self.assertEqual(agent.alerts[-1]["type"], "push_conflict")

    def test_reviewers_partial_push_alerts_waiting_agent(self):
        second = self.root / "B.git"
        self.git("clone", "--bare", "-q", str(self.remote), str(second))
        for dest in [self.remote, second]:
            self.git("remote", "set-url", "--add", "--push", "origin", str(dest))
        self.git("switch", "-qc", "peer")
        (self.repo / self.file).write_text("first\nincoming\n", encoding="utf-8")
        self.git("commit", "-qam", "incoming")
        incoming = self.git("rev-parse", "HEAD")
        self.git("push", "-q", str(second), "peer")
        self.git("switch", "-q", "main")
        (self.repo / self.file).write_text("first\nrelease\n", encoding="utf-8")
        self.git("commit", "-qam", "release")
        owner, reviewer = Client(self, self.env), Client(self, self.env)
        preview = owner.tool("hub_push", project=self.pid, dryRun=True)
        hook = self.remote / "hooks/post-receive"
        hook.write_bytes(b'#!/bin/sh\ngit --git-dir="../B.git" update-ref refs/heads/main refs/heads/peer\n')
        hook.chmod(0o700)
        stopped = reviewer.tool("hub_push", project=self.pid, previewId=preview["previewId"])
        self.assertEqual([row["status"] for row in stopped["destinations"]], ["pushed", "changed"])
        alert = owner.inbox.get(timeout=25)["params"]["data"]
        self.assertEqual(alert["previewId"], preview["previewId"])
        self.assertEqual([r["url"] for r in alert["destinations"]], [str(second)])
        self.assertIn({"path": self.file, "line": 2, "revision": incoming}, alert["destinations"][0]["locations"])

    def test_commit_survives_board_error_and_can_be_repaired_by_sha(self):
        agent = Client(self, self.env)
        path = Path(agent.tool("hub_board", project=self.pid)["path"])
        path.write_text("invalid json\n", encoding="utf-8")
        (self.repo / self.file).unlink()
        result = agent.tool("hub_commit", project=self.pid, message="remove file", goal="清理旧文件")
        self.assertEqual(result["sha"], self.git("rev-parse", "HEAD"))
        self.assertFalse(result["board"]["recorded"])
        self.assertEqual(agent.alerts[-1]["retryArguments"], result["board"]["retryArguments"])
        path.write_bytes(b"")
        args = result["board"]["retryArguments"]
        self.assertTrue(agent.tool("hub_board_record", **args)["recorded"])
        self.assertTrue(agent.tool("hub_board_record", **args)["recorded"])
        entries = agent.tool("hub_board", project=self.pid)["entries"]
        self.assertEqual([(e["goal"], e["files"]) for e in entries], [("清理旧文件", [self.file])])

    def test_concurrent_board_entries_and_idempotent_repair(self):
        a, b = Client(self, self.env), Client(self, self.env)
        for name in ("a.txt", "b.txt", "not committed.txt"):
            (self.repo / name).write_text(name)
        def commit(client, branch):
            return client.tool("hub_commit", project=self.pid, branch=branch, files=[branch + ".txt"], message=branch)
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(commit, client, branch) for client, branch in [(a, "a"), (b, "b")]]
            results = [future.result() for future in futures]
        for result in results:
            a.tool("hub_board_record", project=self.pid, sha=result["sha"], goal="重复")
        notes = a.tool("hub_board", project=self.pid)
        self.assertEqual(sorted((e["goal"], e["files"]) for e in notes["entries"]), [("a", ["a.txt"]), ("b", ["b.txt"])])
        self.assertEqual(len(Path(notes["path"]).read_text("utf-8").splitlines()), 2)
        self.assertNotEqual(board.read(core.add_project(str(self.root)))["path"], notes["path"])

    def test_preflight_summary_target_auth_and_worktree_safe_sync(self):
        peer = self.root / "peer"
        self.git("clone", "-q", str(self.remote), str(peer))
        staging = self.root / "staging.git"
        self.git("init", "--bare", "-qb", "main", str(staging))
        self.git("remote", "add", "staging", str(staging))
        self.git("remote", "add", "gh", "https://github.com/example/demo.git")

        agent = Client(self, self.env)
        # Agent commits onto agent/feature while user has uncommitted draft in main worktree
        (self.repo / "feature.txt").write_text("agent feature\n", encoding="utf-8")
        commit = agent.tool("hub_commit", project=self.pid, branch="agent/feature",
                            files=["feature.txt"], message="feat: add feature", goal="新增后台特性")
        (self.repo / "draft.txt").write_text("user local draft\n", encoding="utf-8")

        preview = agent.tool("hub_push", project=self.pid, branch="agent/feature",
                             remote="staging", to="main", dryRun=True, expectedSha=commit["sha"])
        pf = preview["preflight"]
        self.assertEqual(pf["boardGoal"], "新增后台特性")
        self.assertTrue(pf["hasUncommittedChanges"])
        self.assertGreaterEqual(pf["uncommittedCount"], 1)
        self.assertTrue(pf["authorization"]["agentPushAllowed"])
        self.assertIsNone(preview["reviewUrl"])
        self.assertEqual(preview["desktopArguments"], ["desktop", "--open", preview["reviewFragment"]])
        # Pushing to non-GitHub remote succeeds even when an unrelated github.com remote exists without grant
        pushed = agent.tool("hub_push", **preview["pushArguments"])
        self.assertEqual(pushed["sha"], commit["sha"])
        self.assertEqual(self.git("rev-parse", "main", path=staging), commit["sha"])

        # Peer advances origin/main on a non-overlapping file -> Agent hits non_fast_forward with recovery recipe
        (peer / "peer_only.txt").write_text("peer update\n", encoding="utf-8")
        self.git("add", "peer_only.txt", path=peer)
        self.git("commit", "-qm", "peer update", path=peer)
        self.git("push", "-q", "origin", "main", path=peer)
        rejected = agent.tool("hub_push", project=self.pid, branch="agent/feature",
                              remote="origin", to="main", dryRun=True)
        self.assertEqual(rejected["code"], "non_fast_forward")
        self.assertEqual(rejected["recovery"]["tool"], "hub_sync")
        recovery = rejected["recovery"]["arguments"]
        self.assertEqual(recovery["expectedSha"], commit["sha"])
        self.assertRegex(recovery["expectedDestination"], r"^[a-f0-9]{64}$")
        self.git("remote", "set-url", "--push", "origin", str(staging))
        moved = agent.tool("hub_sync", **recovery)
        self.assertEqual(moved["code"], "destination_mismatch")
        self.assertEqual(self.git("rev-parse", "agent/feature"), commit["sha"])
        self.git("config", "--unset-all", "remote.origin.pushurl")
        old_tip = self.git("rev-parse", "main")
        self.git("update-ref", "refs/heads/agent/feature", old_tip, commit["sha"])
        changed = agent.tool("hub_sync", **recovery)
        self.assertEqual(changed["code"], "unexpected_local_sha")
        self.assertEqual(changed["actualSha"], old_tip)
        self.assertEqual(self.git("rev-parse", "agent/feature"), old_tip)
        self.git("update-ref", "refs/heads/agent/feature", commit["sha"], old_tip)

        # Sync rebases agent/feature onto origin/main in memory without switching main or touching user draft
        synced = agent.tool("hub_sync", **recovery)
        self.assertEqual(synced["status"], "rebased")
        self.assertTrue(synced["updated"])
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual((self.repo / "draft.txt").read_text(encoding="utf-8"), "user local draft\n")
        next_preview = synced["nextPreviewArguments"]
        self.assertEqual(next_preview["expectedSha"], synced["sha"])
        self.assertEqual(next_preview["expectedDestination"], recovery["expectedDestination"])
        self.git("remote", "set-url", "--push", "origin", str(staging))
        self.assertEqual(agent.tool("hub_push", **next_preview)["code"], "destination_mismatch")
        self.assertEqual(self.git("rev-parse", "main", path=staging), commit["sha"])
        self.git("config", "--unset-all", "remote.origin.pushurl")
        fresh = agent.tool("hub_push", **next_preview)
        done = agent.tool("hub_push", **fresh["pushArguments"])
        self.assertEqual(self.git("rev-parse", "main", path=self.remote), done["sha"])
        self.assertEqual(self.git("show", "main:peer_only.txt", path=self.remote), "peer update")
        self.assertEqual(self.git("show", "main:feature.txt", path=self.remote), "agent feature")

        # True line conflict reports conflictingFiles without dirtying working tree
        self.git("pull", "-q", "origin", "main", path=peer)
        (peer / "feature.txt").write_text("peer conflicting line\n", encoding="utf-8")
        self.git("commit", "-qam", "conflict on feature", path=peer)
        self.git("push", "-q", "origin", "main", path=peer)
        (self.repo / "feature.txt").write_text("agent v2 conflicting\n", encoding="utf-8")
        agent.tool("hub_commit", project=self.pid, branch="agent/feature",
                   files=["feature.txt"], message="feat: v2")
        conflict_sync = agent.tool("hub_sync", project=self.pid, branch="agent/feature",
                                   remote="origin", fromBranch="main")
        self.assertEqual(conflict_sync["code"], "sync_conflict")
        self.assertIn("feature.txt", conflict_sync["conflictingFiles"])
        self.assertFalse((self.repo / ".git/rebase-merge").exists())

    def test_review_url_and_grant_follow_the_actual_destination(self):
        from hub import github, server
        local = self.root / "github.com-backup.git"
        self.git("clone", "--bare", "-q", str(self.repo), str(local))
        self.git("remote", "add", "backup", str(local))
        self.git("commit", "--allow-empty", "-qm", "release")
        httpd, url = server.start(0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        server.write_endpoint(url)
        self.addCleanup(server.clear_endpoint, url)
        agent = Client(self, self.env)
        preview = agent.tool("hub_push", project=self.pid, remote="backup", dryRun=True)
        self.assertEqual(preview["reviewUrl"], url + preview["reviewFragment"])
        self.assertTrue(preview["preflight"]["authorization"]["agentPushAllowed"])
        pushed = agent.tool("hub_push", project=self.pid, previewId=preview["previewId"])
        self.assertEqual(pushed["sha"], self.git("rev-parse", "main", path=local))
        self.git("remote", "set-url", "origin", "https://github.com/example/archive.git")
        replay = agent.tool("hub_push", project=self.pid, previewId=preview["previewId"])
        self.assertEqual(replay["code"], "preview_already_pushed")
        self.assertTrue(github._is_github("ssh://git@SSH.GitHub.Com:443/org/repo.git"))
        endpoint = core.DATA_DIR / "server.json"
        endpoint.write_text(json.dumps({"url": url, "instance": "previous-instance"}), encoding="utf-8")
        self.assertIsNone(core.active_hub_url())

    def test_mcp_stays_responsive_during_review_wait(self):
        agent = Client(self, self.env)
        preview = agent.tool("hub_push", project=self.pid, dryRun=True)
        agent.send({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {
            "name": "hub_push_review", "arguments": {**preview["reviewArguments"], "waitSeconds": 12}}})
        agent.send({"jsonrpc": "2.0", "id": 11, "method": "ping"})
        self.assertEqual(agent.inbox.get(timeout=5)["id"], 11)
        core.decline_preview(self.pid, preview["previewId"], "请修改")
        message = agent.inbox.get(timeout=5)
        if "id" not in message:
            message = agent.inbox.get(timeout=5)
        self.assertEqual(message["id"], 10)
        self.assertEqual(message["result"]["structuredContent"]["reviewNote"], "请修改")

    def test_wait_deadline_and_nonfinite_input(self):
        from hub import push_review
        agent = Client(self, self.env)
        preview = agent.tool("hub_push", project=self.pid, dryRun=True)
        with self.assertRaises(core.HubError):
            push_review.read(self.project, preview["previewId"], wait_seconds=float("nan"))
        started, release = threading.Event(), threading.Event()
        def slow_probe(*args):
            started.set()
            release.wait(9)
        with patch("hub.push_conflict.inspect", side_effect=slow_probe), ThreadPoolExecutor(1) as pool:
            result = pool.submit(push_review.read, self.project, preview["previewId"], status_only=True, wait_seconds=3)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(result.result(timeout=3)["status"], "pending")
            finally:
                release.set()

    def test_human_review_wait_and_mcp_notifications(self):
        from hub import server
        owner = Client(self, self.env)
        (self.repo / self.file).write_text("first\nv1\n", encoding="utf-8")
        c1 = owner.tool("hub_commit", project=self.pid, message="v1", goal="第一版待审核")
        owner.alerts.clear()

        p1 = owner.tool("hub_push", project=self.pid, dryRun=True, expectedSha=c1["sha"])
        reg_view = server.api_get("/api/registry", {})
        proj_row = next(p for p in reg_view["projects"] if p["id"] == self.pid)
        self.assertEqual(proj_row["pendingPush"]["previewId"], p1["previewId"])

        # Decline while Agent waits via waitSeconds -> wakes immediately and MCP receives push_review_declined
        def decline_soon():
            threading.Event().wait(0.35)
            server.api_post(f"/api/projects/{self.pid}/decline-push",
                            {"previewId": p1["previewId"], "reviewNote": "请补齐异常处理"})
        threading.Thread(target=decline_soon, daemon=True).start()
        waited = owner.tool("hub_push_review", project=self.pid, previewId=p1["previewId"],
                            statusOnly=True, waitSeconds=8)
        self.assertEqual((waited["status"], waited["reviewNote"]), ("declined", "请补齐异常处理"))
        note_msg = owner.inbox.get(timeout=10)["params"]["data"]
        self.assertEqual((note_msg["type"], note_msg["reviewNote"]), ("push_review_declined", "请补齐异常处理"))

        # Second preview confirmed by human in UI -> MCP receives push_review_pushed & history records both
        p2 = owner.tool("hub_push", project=self.pid, dryRun=True, expectedSha=c1["sha"])
        server.api_post(f"/api/projects/{self.pid}/confirm-push", {"previewId": p2["previewId"]})
        pushed_msg = owner.inbox.get(timeout=10)["params"]["data"]
        self.assertEqual((pushed_msg["type"], pushed_msg["sha"]), ("push_review_pushed", c1["sha"]))
        hist = server.api_get(f"/api/projects/{self.pid}/push-history", {})
        self.assertIsNone(hist["active"])
        self.assertEqual([h["status"] for h in hist["history"][:2]], ["pushed", "declined"])
        board_api = server.api_get(f"/api/projects/{self.pid}/board", {})
        self.assertEqual(board_api["entries"][-1]["goal"], "第一版待审核")
