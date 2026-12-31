"""GitHub authorization / publish, MCP server, search ranking, management and edge cases.

GitHub itself is replaced by a local mock API; pushes to https://github.com/... are redirected to
local bare repositories with ``url.<path>.pushInsteadOf``, so nothing touches the network.
"""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from hub import core, github, manage, mcp_server, search, server

TOKEN = "ghp_" + "a1b2c3d4e5" * 4


class MockGitHub(BaseHTTPRequestHandler):
    repos: dict = {}
    root: Path = Path()

    def log_message(self, *a):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-OAuth-Scopes", "repo")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"message": "Bad credentials"})
            return False
        return True

    def do_GET(self):
        if not self._authorized():
            return
        if self.path == "/user":
            return self._send(200, {"login": "tester", "name": "Test"})
        name = self.path.rsplit("/", 1)[-1]
        if self.path.startswith("/repos/tester/") and name in self.repos:
            return self._send(200, self.repos[name])
        self._send(404, {"message": "Not Found"})

    def do_POST(self):
        if not self._authorized():
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        name = body["name"]
        if name in self.repos:
            return self._send(422, {"message": "Repository creation failed.",
                                    "errors": [{"message": "name already exists on this account"}]})
        subprocess.run(["git", "init", "-q", "--bare", str(self.root / f"{name}.git")], check=True)
        repo = {"full_name": f"tester/{name}", "html_url": f"https://github.com/tester/{name}",
                "clone_url": f"https://github.com/tester/{name}.git", "private": body["private"],
                "default_branch": "main"}
        self.repos[name] = repo
        self._send(201, repo)


class GitHubMcpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patches = [patch.object(core, "DATA_DIR", self.root / "data"),
                   patch.object(core, "REGISTRY_FILE", self.root / "data" / "hub.json"),
                   patch.dict(os.environ, {"GITHUB_TOKEN": "", "GH_TOKEN": ""})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        remotes = self.root / "remotes"
        remotes.mkdir()
        MockGitHub.repos, MockGitHub.root = {}, remotes
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockGitHub)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        p = patch.object(github, "API", f"http://127.0.0.1:{httpd.server_port}")
        p.start()
        self.addCleanup(p.stop)

    def make_project(self, name="演示项目", commit=True):
        path = self.root / name
        path.mkdir()
        core.git(str(path), "init", "-q", "-b", "main")
        core.git(str(path), "config", "user.email", "t@example.com")
        core.git(str(path), "config", "user.name", "T")
        # pushes to github.com/tester/* land in local bare repos
        core.git(str(path), "config", f"url.{(self.root / 'remotes').as_posix()}/.pushInsteadOf",
                 "https://github.com/tester/")
        if commit:
            (path / "app.py").write_text("print('hi')\n", "utf-8")
            core.git(str(path), "add", "-A")
            core.git(str(path), "commit", "-qm", "init")
        return core.add_project(str(path))

    # ------------------------------------------------------------ authorization
    def test_requires_authorization_and_grants(self):
        with self.assertRaises(core.HubError) as e:
            github.create_repo("demo")
        self.assertEqual(e.exception.details["code"], "github_not_connected")
        with self.assertRaises(core.HubError) as e:
            github.connect("token", "not a token")
        github.connect("token", TOKEN, {"createRepo": False})
        raw = (core.DATA_DIR / "github.json").read_text("utf-8")
        self.assertNotIn(TOKEN, raw, "token must not be stored in plain text")
        st = github.status()
        self.assertTrue(st["ok"])
        self.assertEqual(st["login"], "tester")
        with self.assertRaises(core.HubError) as e:
            github.create_repo("demo")
        self.assertEqual(e.exception.details["code"], "github_not_granted")
        github.set_grants({"createRepo": True})
        self.assertEqual(github.create_repo("demo")["fullName"], "tester/demo")
        with self.assertRaises(core.HubError) as e:
            github.create_repo("demo")
        self.assertEqual(e.exception.details["code"], "github_repo_exists")
        github.disconnect()
        self.assertFalse(github.status()["connected"])

    def test_bad_token_is_rejected_before_saving(self):
        with self.assertRaises(core.HubError) as e:
            github.connect("token", "ghp_" + "z" * 36)
        self.assertEqual(e.exception.details["code"], "github_unauthorized")
        self.assertFalse((core.DATA_DIR / "github.json").exists())

    # ------------------------------------------------------------ publish
    def test_publish_creates_repo_pushes_and_is_rerunnable(self):
        p = self.make_project()
        github.connect("token", TOKEN)
        r = github.publish(p["id"], repo_name="demo-app")
        self.assertTrue(r["created"])
        self.assertEqual(r["repo"], "tester/demo-app")
        head = core.git(p["path"], "rev-parse", "HEAD").strip()
        bare = str(self.root / "remotes" / "demo-app.git")
        self.assertEqual(core.git(bare, "rev-parse", "main").strip(), head)
        self.assertTrue(r["upstreamSet"])
        self.assertEqual(core.git(p["path"], "config", "branch.main.remote").strip(), "origin")
        self.assertFalse(MockGitHub.repos["demo-app"]["private"] is False)  # private by default
        # second run: remote reused, new commit pushed, no second repo
        (Path(p["path"]) / "b.txt").write_text("x", "utf-8")
        core.commit_to_branch(p["path"], "", "add b", ["b.txt"])
        r2 = github.publish(p["id"])
        self.assertFalse(r2["created"])
        self.assertEqual(core.git(bare, "rev-parse", "main").strip(), core.git(p["path"], "rev-parse", "HEAD").strip())

    def test_publish_edge_cases(self):
        github.connect("token", TOKEN)
        empty = self.make_project("空仓库", commit=False)
        with self.assertRaises(core.HubError) as e:
            github.publish(empty["id"])
        self.assertEqual(e.exception.details["code"], "no_commits")
        p = self.make_project("别处")
        core.git(p["path"], "remote", "add", "origin", "https://gitlab.example.com/x/y.git")
        with self.assertRaises(core.HubError) as e:
            github.publish(p["id"])
        self.assertEqual(e.exception.details["code"], "remote_taken")
        with self.assertRaises(core.HubError):
            github.create_repo("bad name!")

    # ------------------------------------------------------------ MCP
    def call(self, name, args=None):
        reply = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": name, "arguments": args or {}}})
        res = reply["result"]
        return res["isError"], json.loads(res["content"][0]["text"])

    def test_mcp_protocol_and_grants(self):
        init = mcp_server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                  "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        self.assertIsNone(mcp_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        tools = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        self.assertIn("github_publish_project", {t["name"] for t in tools})
        trace = next(t for t in tools if t["name"] == "hub_activity")
        self.assertTrue(trace["annotations"]["readOnlyHint"])
        self.assertFalse(trace["annotations"]["openWorldHint"])
        unknown = mcp_server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope"}})
        self.assertEqual(unknown["error"]["code"], -32602)
        p = self.make_project()
        github.connect("token", TOKEN, {"push": False})
        err, activity = self.call("hub_activity", {"project": "id:" + p["id"]})
        self.assertFalse(err, activity)
        self.assertFalse(activity["remoteChecked"])
        self.assertNotIn(TOKEN, json.dumps(activity))
        err, body = self.call("github_publish_project", {"project": p["ref"] if "ref" in p else p["id"]})
        self.assertTrue(err)
        self.assertEqual(body["code"], "github_not_granted")
        github.set_grants({"push": True})
        err, body = self.call("github_publish_project", {"project": p["id"], "repoName": "via-mcp"})
        self.assertFalse(err, body)
        self.assertEqual(body["repo"], "tester/via-mcp")
        err, body = self.call("hub_commit", {"project": p["id"], "message": "x"})
        self.assertTrue(err)  # nothing to commit -> clean error, server keeps running
        err, body = self.call("hub_search", {"query": "演示"})
        self.assertFalse(err)
        self.assertEqual(body["items"][0]["id"], p["id"]) if isinstance(body, dict) and "items" in body else \
            self.assertEqual(body[0]["id"], p["id"])

    # ------------------------------------------------------------ search & management
    def test_ranking_fuzzy_and_grep(self):
        a = self.make_project("tool")
        b = self.make_project("my-tool-kit")
        c = self.make_project("other")
        core.update_project(c["id"], {"description": "a tool for others"})
        ids = [r["id"] for r in search.search_projects("tool")]
        self.assertEqual(ids[0], a["id"], "exact name match ranks first")
        self.assertEqual(set(ids), {a["id"], b["id"], c["id"]})
        fuzzy = search.search_projects("mtk")
        self.assertEqual([r["id"] for r in fuzzy], [b["id"]])
        self.assertTrue(fuzzy[0]["fuzzy"])
        self.assertEqual(search.search_projects("zzzz"), [])
        (Path(a["path"]) / "notes.md").write_text("needle here\n", "utf-8")
        g = search.grep("NEEDLE")
        self.assertEqual(g["total"], 1)
        self.assertEqual(g["results"][0]["hits"][0]["file"], "notes.md")
        with self.assertRaises(core.HubError):
            search.grep("(", regex=True)

    def test_management_and_registry_recovery(self):
        a = self.make_project("alpha")
        b = self.make_project("beta")
        manage.batch([a["id"], b["id"]], group="后端", add_tags=["服务"], pinned=True)
        reg = core.load_registry()
        self.assertTrue(all(p["pinned"] and p["tags"] == ["服务"] for p in reg["projects"]))
        ov = manage.overview()
        self.assertEqual(ov["summary"]["projects"], 2)
        moved = self.root / "alpha-moved"
        os.replace(a["path"], moved)
        self.assertEqual(manage.prune()["missing"][0]["id"], a["id"])
        manage.relocate(a["id"], str(moved))
        self.assertEqual(manage.prune()["missing"], [])
        with self.assertRaises(core.HubError):
            manage.relocate(a["id"], b["path"])  # already registered
        # a crash leaves broken JSON: the backup takes over
        core.REGISTRY_FILE.write_text("{not json", "utf-8")
        self.assertEqual(len(core.load_registry()["projects"]), 2)
        with self.assertRaises(core.HubError):
            core.update_project(a["id"], {"name": "  "})
        with self.assertRaises(core.HubError):
            core.update_project(a["id"], {"run": 42})

    def test_unused_preview_expires(self):
        p = self.make_project("推送")
        bare = self.root / "remotes" / "plain.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        core.git(p["path"], "remote", "add", "origin", str(bare))
        superseded = core.push_project(p, None, None, None, True)["previewId"]
        old = core.push_project(p, None, None, None, True)["previewId"]
        with self.assertRaises(core.HubError) as e:
            core.push_project(p, None, None, None, False)
        self.assertEqual(e.exception.details["code"], "preview_id_required")
        with patch.object(core, "PREVIEW_TTL", -1):
            before = core.load_registry()
            with patch.object(core, "save_registry", side_effect=AssertionError("archived operation tried to write")):
                for action in ("confirm-push", "decline-push"):
                    with self.assertRaises(core.HubError) as conflict:
                        server.api_post(f"/api/projects/{p['id']}/{action}", {"previewId": superseded})
                    self.assertEqual(conflict.exception.details["supersededBy"], old)
            self.assertEqual(core.load_registry(), before)
            self.assertEqual(server.api_get(f"/api/projects/{p['id']}/push-review", {})["status"], "empty")
            self.assertEqual(mcp_server._call("hub_push_review", {"project": p["id"], "previewId": old})["status"],
                             "expired")
            r = core.push_project(p, None, None, None, False)
            self.assertTrue(r["upstreamSet"])
            with self.assertRaises(core.HubError) as e:
                core.push_project(p, None, None, None, False, old)
            self.assertEqual(e.exception.details.get("reason"), "expired")

    def test_agent_to_human_push_review(self):
        project = self.make_project("审核")
        pid, path = project["id"], project["path"]
        old_sha = core.git(path, "rev-parse", "HEAD").strip()
        repos = [str(self.root / f"{name}.git") for name in ("mirror", "next")]
        for repo in repos:
            core.git(path, "init", "--bare", repo)
        core.git(path, "remote", "add", "release", repos[0])
        for repo in repos:
            core.git(path, "remote", "set-url", "--add", "--push", "release", repo)
        core.git(path, "push", repos[0], "HEAD:refs/heads/live")
        core.git(path, "switch", "-c", "topic")
        Path(path, "extra.txt").write_text("new", encoding="utf-8")
        core.git(path, "add", ".")
        core.git(path, "commit", "-qm", "add extra")
        core.git(path, "switch", "main")
        Path(path, "untracked").write_text("private draft", encoding="utf-8")
        args = {"project": "id:" + pid, "dryRun": True, "branch": "topic", "remote": "release", "to": "live"}
        err, missing = self.call("hub_push", {**args, "dryRun": False, "previewId": None})
        self.assertTrue(err)
        self.assertEqual(missing["code"], "preview_id_required")
        self.assertEqual(core.git(repos[0], "rev-parse", "refs/heads/live").strip(), old_sha)
        preview = mcp_server._call("hub_push", {**args, "expectedSha": core.git(path, "rev-parse", "topic").strip()})
        read = {"project": args["project"], "previewId": preview["previewId"]}
        for extra, code in [({"dryRun": "false"}, "invalid_push_mode"), ({"previewId": None}, "preview_id_required"),
                            ({"previewId": preview["previewId"]}, "push_mode_conflict"),
                            ({"expectedSha": None}, "invalid_expected_sha"), ({"expectedSha": "HEAD"}, "invalid_expected_sha"),
                            ({"expectedSha": old_sha}, "unexpected_local_sha")]:
            err, details = self.call("hub_push", {**args, **extra})
            self.assertTrue(err)
            self.assertEqual(details["code"], code)
        with patch("hub.push_review._compare", side_effect=AssertionError("status poll computed diffs")):
            light = mcp_server._call("hub_push_review", preview["reviewArguments"])
            self.assertEqual((light["previewId"], light["status"]), (preview["previewId"], "pending"))
            self.assertNotIn("comparisons", light)
        review = mcp_server._call("hub_push_review", read)
        self.assertEqual(review["pushArguments"], {k: v for k, v in {**args, **read}.items() if k != "dryRun"})
        self.assertTrue(review["reviewFragment"].endswith(":push:" + read["previewId"]))
        self.assertEqual([c["commitCount"] for c in review["comparisons"]], [1, 2])
        self.assertEqual([c["fileCount"] for c in review["comparisons"]], [1, 2])
        self.assertEqual([d["action"] for d in review["destinations"]], ["update", "create"])
        self.assertEqual(review["comparisons"][0]["files"][0]["path"], "extra.txt")
        self.assertEqual(review["comparisons"][0]["base"], old_sha)
        self.assertEqual(review["comparisons"][0]["commits"][0]["subject"], "add extra")
        endpoint = f"/api/projects/{pid}/confirm-push"
        second = mcp_server._call("hub_push", args)
        for token, code in [(None, "preview_id_required"), (preview["previewId"], "preview_stale")]:
            with self.assertRaises(core.HubError) as err:
                server.api_post(endpoint, {"previewId": token})
            self.assertEqual(err.exception.details["code"], code)
        self.assertEqual(mcp_server._call("hub_push_review", read)["status"], "superseded")
        self.assertEqual(core.git(repos[0], "rev-parse", "refs/heads/live").strip(), old_sha)
        got = server.api_post(endpoint, {"previewId": second["previewId"]})
        for repo in repos:
            self.assertEqual(core.git(repo, "rev-parse", "refs/heads/live").strip(), got["sha"])
        receipt = mcp_server._call("hub_push_review", {**read, "previewId": second["previewId"]})
        self.assertEqual(receipt["status"], "pushed")
        with self.assertRaises(core.HubError) as err:
            mcp_server._call("hub_push", second["pushArguments"])
        self.assertEqual(err.exception.details["code"], "preview_already_pushed")

        third = mcp_server._call("hub_push", args)
        read["previewId"] = third["previewId"]
        self.assertEqual([d["action"] for d in mcp_server._call("hub_push_review", read)["destinations"]],
                         ["skip", "skip"])
        review_note = "请先补充发布说明"
        server.api_post(f"/api/projects/{pid}/decline-push", {**read, "reviewNote": review_note})
        with self.assertRaises(core.HubError) as err:
            mcp_server._call("hub_push", third["pushArguments"])
        self.assertEqual(err.exception.details["code"], "preview_declined")
        self.assertEqual(mcp_server._call("hub_push_review", read)["reviewNote"], review_note)

        # An interrupted push needs its receipt reconciled before anybody can discard it.
        last = mcp_server._call("hub_push", args)
        read["previewId"] = last["previewId"]
        with core.transaction() as reg:
            entry = reg["pushPreviews"][pid]
            snaps = [entry] if "previewId" in entry else list(entry.values())
            for snap in snaps:
                if isinstance(snap, dict) and snap.get("previewId") == last["previewId"]:
                    snap["attempted"] = True
        with self.assertRaises(core.HubError) as err:
            server.api_post(f"/api/projects/{pid}/decline-push", read)
        self.assertEqual(err.exception.details["code"], "push_outcome_unknown")
        review = mcp_server._call("hub_push_review", read)
        self.assertEqual(review["status"], "reconcile")
        self.assertEqual(review["delivery"]["destinations"], err.exception.details["destinations"])
        self.assertEqual([d["status"] for d in review["delivery"]["destinations"]], ["unknown", "unknown"])

    def test_declined_repair_after_following_preview_chain(self):
        project = self.make_project("补推审核")
        pid, path = project["id"], project["path"]
        sha = core.git(path, "rev-parse", "HEAD").strip()
        mirrors = [self.root / f"{name}.git" for name in ("A", "B", "C")]
        core.git(path, "remote", "add", "release", str(mirrors[0]))
        for mirror in mirrors:
            core.git(path, "init", "--bare", str(mirror))
            core.git(path, "remote", "set-url", "--add", "--push", "release", str(mirror))
            if mirror != mirrors[2]:
                core.git(path, "push", str(mirror), "HEAD:refs/heads/live")
            hook = mirror / "hooks" / "post-receive"
            hook.write_bytes(b"#!/bin/sh\ncat >> writes\n")
            hook.chmod(0o700)

        args = {"project": "id:" + pid, "remote": "release", "to": "live", "dryRun": True}
        def review(token):
            return mcp_server._call("hub_push_review", {"project": args["project"], "previewId": token})

        first, middle, latest = [mcp_server._call("hub_push", args)["previewId"] for _ in range(3)]
        self.assertEqual(review(first)["supersededBy"], middle)
        self.assertEqual(review(middle)["supersededBy"], latest)
        plan = review(latest)["destinations"]
        self.assertEqual([r["action"] for r in plan], ["skip", "skip", "create"])
        note = "请复核 C 的版本。\n工单  <RC-7> & 发布记录"
        token = {"previewId": latest}
        endpoint = f"/api/projects/{pid}/"
        receipt = server.api_post(endpoint + "decline-push", {**token, "reviewNote": note})

        def assert_stale_confirmation():
            with self.assertRaises(core.HubError) as conflict:
                server.api_post(endpoint + "confirm-push", token)
            self.assertEqual(conflict.exception.details, {**receipt, "code": "preview_declined"})
            self.assertEqual(review(latest), receipt)
            self.assertEqual(core.git(str(mirrors[2]), "for-each-ref", "refs/heads/live"), "")
            self.assertTrue(all(not (m / "writes").exists() for m in mirrors))

        assert_stale_confirmation()
        self.assertEqual(receipt["reviewNote"], note)
        self.assertEqual(receipt["destinations"], plan)
        self.assertEqual(receipt["replacesPreviewId"], middle)
        fresh = mcp_server._call("hub_push", args)
        self.assertNotEqual(fresh["previewId"], latest)
        assert_stale_confirmation()
        # A second reviewer submits a different draft from the old tab after the new dry run.
        before = core.load_registry()
        with self.assertRaises(core.HubError) as duplicate:
            server.api_post(endpoint + "decline-push", {**token, "reviewNote": "第二位审核人的另一条意见"})
        self.assertEqual(duplicate.exception.details, {**receipt, "code": "preview_declined"})
        self.assertEqual(core.load_registry(), before)
        self.assertEqual(review(latest)["reviewNote"], note)
        pending = review(fresh["previewId"])
        self.assertEqual((pending["status"], pending["destinations"]), ("pending", plan))
        self.assertNotIn("reviewNote", pending)
        self.assertTrue(all(not (m / "writes").exists() for m in mirrors))
        done = mcp_server._call("hub_push", fresh["pushArguments"])
        self.assertEqual([r["status"] for r in done["destinations"]], ["at_target", "at_target", "pushed"])
        self.assertNotIn("reviewNote", done)
        self.assertEqual(review(latest), receipt)
        self.assertTrue(all(not (m / "writes").exists() for m in mirrors[:2]))
        self.assertEqual((mirrors[2] / "writes").read_text().splitlines(),
                         [f"{'0' * len(sha)} {sha} refs/heads/live"])

    def test_decline_races_formal_push_for_same_preview(self):
        project = self.make_project("竞态")
        pid, path = project["id"], project["path"]
        remote = str(self.root / "race.git")
        core.git(path, "init", "--bare", remote)
        core.git(path, "remote", "add", "origin", remote)
        hook = Path(remote, "hooks", "post-receive")
        hook.write_bytes(b"#!/bin/sh\ncat >> writes\n")
        hook.chmod(0o700)
        writes = Path(remote, "writes")
        endpoint = f"/api/projects/{pid}"
        http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        address = f"http://127.0.0.1:{http.server_port}/api/projects/{quote(pid)}"
        for winner in ("declined", "pushed"):
            with self.subTest(winner=winner):
                preview = core.push_project(project, "main", "origin", winner, True)
                token = preview["previewId"]
                read = {"project": "id:" + pid, "previewId": token}
                body = {"previewId": token, "reviewNote": "先补测试"}
                reached, contended, release = threading.Event(), threading.Event(), threading.Event()
                # Pause the winner while holding the project lock but outside a registry transaction.
                checkpoint = "_pending_preview" if winner == "declined" else "_finish_push"
                original_checkpoint = getattr(core, checkpoint)
                original_open = core.push_lock._open_locked

                def hold_winner(*args, **kwargs):
                    reached.set()
                    if not release.wait(10):
                        raise AssertionError("test receipt barrier timed out")
                    return original_checkpoint(*args, **kwargs)

                def open_lock(lock_path):
                    try:
                        return original_open(lock_path)
                    except OSError:
                        contended.set()
                        raise

                def agent():
                    return mcp_server.handle({"id": 1, "method": "tools/call", "params": {
                        "name": "hub_push", "arguments": preview["pushArguments"]}})["result"]["structuredContent"]

                def reviewer():
                    request = Request(address + "/decline-push", data=json.dumps(body).encode(),
                                      headers={"X-Hub": "1", "Content-Type": "application/json"})
                    try:
                        response = urlopen(request, timeout=12)
                    except HTTPError as error:
                        response = error
                    with response:
                        self.assertEqual(response.status, 200 if winner == "declined" else 409)
                        return json.load(response)

                with patch.object(core, checkpoint, hold_winner), patch.object(core.push_lock, "_open_locked", open_lock), \
                        ThreadPoolExecutor(max_workers=2) as pool:
                    try:
                        if winner == "declined":
                            review_result = pool.submit(reviewer)
                        else:
                            push_result = pool.submit(agent)
                        self.assertTrue(reached.wait(10))
                        if winner == "declined":
                            push_result = pool.submit(agent)
                        else:
                            review_result = pool.submit(reviewer)
                        self.assertTrue(contended.wait(5), "second action did not contend for the project lock")
                        during = server.api_get(endpoint + "/push-review", {"previewId": [token], "statusOnly": ["1"]})
                        self.assertEqual(during["status"], "pending" if winner == "declined" else "reconcile")
                        self.assertNotIn("comparisons", during)
                        ref = core.git(remote, "for-each-ref", "--format=%(objectname)", f"refs/heads/{winner}").strip()
                        self.assertEqual(ref, preview["sha"] if winner == "pushed" else "")
                    finally:
                        release.set()
                    results = push_result.result(), review_result.result()
                web = server.api_get(endpoint + "/push-review", {"previewId": [token]})
                self.assertEqual(mcp_server._call("hub_push_review", read), web)
                self.assertEqual(server.api_get(endpoint + "/push-review", {"previewId": [token], "statusOnly": ["1"]}),
                                 web)
                self.assertEqual(web["status"], winner)
                for result in results:
                    self.assertEqual({key: result.get(key) for key in web}, web)
                history = core.load_registry()["pushPreviewHistory"][pid]
                self.assertEqual([r["status"] for r in history if r["previewId"] == token], [winner])
                if winner == "declined":
                    self.assertEqual(results[0]["code"], "preview_declined")
                    self.assertEqual(web["reviewNote"], body["reviewNote"])
                    self.assertFalse(writes.exists())
                    self.assertEqual(core.git(remote, "for-each-ref"), "")
                else:
                    self.assertEqual(results[1]["code"], "preview_already_pushed")
                    self.assertNotIn("reviewNote", web)
                    self.assertEqual(core.git(remote, "rev-parse", f"refs/heads/{winner}").strip(), web["sha"])
                    self.assertEqual(len(writes.read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
