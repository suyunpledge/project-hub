"""Exercise independent CLI and MCP processes writing into one real Git checkout."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from hub import core


class ConcurrentAgentCommitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "checkout"
        self.repo.mkdir()
        self.env = {**os.environ, "PROJECT_HUB_DATA": str(root / "data"), "PYTHONUTF8": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "Tester", "GIT_AUTHOR_EMAIL": "tester@example.invalid",
                    "GIT_COMMITTER_NAME": "Tester", "GIT_COMMITTER_EMAIL": "tester@example.invalid"}
        self.git("init", "-q", "-b", "main")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.project = "id:" + self.cli("add", str(self.repo))["id"]

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], env=self.env,
                                       timeout=20, encoding="utf-8").rstrip("\n")

    def process(self, *args, payload=None):
        proc = subprocess.run([sys.executable, str(core.ROOT / "hub.py"), *args], input=payload,
                              env=self.env, capture_output=True, encoding="utf-8", timeout=90)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout

    def cli(self, *args):
        return json.loads(self.process("--json", *args))

    def mcp_commit(self, args):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "hub_commit", "arguments": args}},
        ]
        output = self.process("mcp", payload="".join(json.dumps(m) + "\n" for m in messages))
        replies = [json.loads(line) for line in output.splitlines()]
        result, = [msg["result"] for msg in replies if msg.get("id") == 2]
        self.assertFalse(result["isError"], result["content"])
        receipt = result["structuredContent"]
        notices = [msg["params"]["data"] for msg in replies if msg.get("method") == "notifications/message"]
        expected = [("open_project_board", receipt["sha"])] if receipt["sha"] else []
        self.assertEqual([(n["type"], n["sha"]) for n in notices], expected)
        return receipt

    def test_simultaneous_cli_and_mcp_commits_keep_each_agents_paths_and_receipt(self):
        branches = ["main", "agent/shared", "agent/solo-one", "main", "agent/shared",
                    "main", "agent/shared", "agent/solo-two", "main", "agent/shared"]
        paths = [f"agent {i}.txt" for i in range(len(branches))]
        for path in paths:
            (self.repo / path).write_text(path + "\n", encoding="utf-8")
        (self.repo / "staged.txt").write_text("user staged this\n", encoding="utf-8")
        self.git("add", "staged.txt")
        barrier = threading.Barrier(len(branches))

        def submit(i):
            branch, path = branches[i], paths[i]
            message, goal = f"agent {i} commit", f"goal {i}"
            barrier.wait(timeout=30)
            if i % 2:
                return self.mcp_commit({"project": self.project, "branch": branch, "base": self.base,
                                        "files": [path], "message": message, "goal": goal})
            return self.cli("commit", self.project, "-b", branch, "--base", self.base,
                            "-m", message, "--goal", goal, path)

        with ThreadPoolExecutor(max_workers=len(branches)) as workers:
            receipts = list(workers.map(submit, range(len(branches))))

        entries = self.cli("board", self.project)["entries"]
        notes = {note["sha"]: note for note in entries}
        shas = [receipt["sha"] for receipt in receipts]
        self.assertEqual(len(entries), len(branches))
        self.assertCountEqual(shas, list(notes))
        for i, (receipt, branch, path) in enumerate(zip(receipts, branches, paths)):
            sha = receipt["sha"]
            with self.subTest(agent=i, branch=branch):
                self.assertEqual(receipt["branch"], branch)
                self.assertTrue(receipt["board"]["recorded"])
                self.assertEqual(receipt["nextPreviewArguments"],
                                 {"project": self.project, "branch": branch, "dryRun": True, "expectedSha": sha})
                self.assertEqual(self.git("show", "-s", "--format=%s", sha), f"agent {i} commit")
                self.assertEqual(self.git("diff-tree", "-r", "--no-commit-id", "--name-only", "-z", sha), path + "\0")
                self.assertEqual(self.git("show", f"{sha}:{path}"), path)
                note = notes[sha]
                self.assertEqual((note["branch"], note["goal"], note["files"]), (branch, f"goal {i}", [path]))
        for branch in set(branches):
            ancestry = self.git("rev-list", self.base + ".." + branch).splitlines()
            self.assertCountEqual(ancestry, [sha for sha, target in zip(shas, branches) if target == branch])
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "staged.txt")

    def test_same_base_and_edit_only_records_the_agent_that_committed_it(self):
        paths = {"main": "main.txt", "agent/shared": "shared.txt"}
        branches = ["main", "main", "agent/shared", "agent/shared"] * 2
        for path in paths.values():
            (self.repo / path).write_text("shared edit\n", encoding="utf-8")
        barrier = threading.Barrier(len(branches))

        def submit(i):
            branch = branches[i]
            message = f"same change from {i}"
            barrier.wait(timeout=30)
            if i % 2:
                return self.mcp_commit({"project": self.project, "branch": branch, "base": self.base,
                                        "files": [paths[branch]], "message": message,
                                        "expectedHead": self.base, "ifChanged": True})
            return self.cli("commit", self.project, "-b", branch, "--base", self.base,
                            "--expect-head", self.base, "--if-changed", "-m", message, paths[branch])

        with ThreadPoolExecutor(max_workers=len(branches)) as workers:
            receipts = list(workers.map(submit, range(len(branches))))

        entries = self.cli("board", self.project)["entries"]
        self.assertEqual(len(entries), len(paths))
        for branch, path in paths.items():
            jobs = [(i, receipt) for i, receipt in enumerate(receipts) if branches[i] == branch]
            (owner, committed), = [(i, receipt) for i, receipt in jobs if receipt["sha"]]
            sha = self.git("rev-parse", branch)
            self.assertEqual(committed["sha"], sha)
            self.assertEqual(self.git("rev-list", self.base + ".." + branch).splitlines(), [sha])
            entry, = [note for note in entries if note["sha"] == sha]
            self.assertEqual((entry["goal"], entry["files"]), (f"same change from {owner}", [path]))
            for i, receipt in jobs:
                if i != owner:
                    self.assertEqual(receipt["status"], "no_changes")
                    self.assertIs(receipt["committed"], False)
                    self.assertIsNone(receipt["sha"])
                    self.assertIsNone(receipt["nextPreviewArguments"])
