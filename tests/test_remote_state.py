"""Check live destinations without refreshing the checkout's cached upstream."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import tomllib

from hub import (
    agent_plugin,
    core,
    github,
    local_agents,
    manage,
    mcp_server,
    push_review,
    remote_state,
    server,
)

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


class RemoteFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "workspace"
        self.repo.mkdir()
        self.data = self.root / "data"
        self.enterContext(patch.object(core, "DATA_DIR", self.data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", self.data / "hub.json"))
        self.enterContext(patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GITHUB_TOKEN": "", "GH_TOKEN": "",
            "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
            "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid",
        }))
        self.git("init", "-qb", "main")
        self.git("commit", "-qm", "base", "--allow-empty")
        self.base = self.git("rev-parse", "HEAD")
        self.remote = self.root / "public.git"
        self.git("init", "--bare", "-qb", "main", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-qu", "origin", "main")
        self.project = core.add_project(str(self.repo))
        self.ref = "id:" + self.project["id"]

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", "-C", str(cwd or self.repo), *args],
                                       encoding="utf-8", timeout=20).strip()

    def diverge(self):
        self.git("clone", "-q", "--bare", str(self.remote), "../other.git")
        self.git("remote", "set-url", "--push", "origin", "../other.git")
        other = self.root / "other.git"
        tip = self.git("commit-tree", "main^{tree}", "-p", "main", "-m", "remote only", cwd=other)
        self.git("update-ref", "refs/heads/main", tip, cwd=other)
        self.git("commit", "-qm", "local only", "--allow-empty")
        return tip


class RemoteStateTests(RemoteFixture):
    def test_remote_precedence_uses_one_config_read_and_exact_branch_case(self):
        branch = "Build/Release.v2"
        for remote in ("fetch", "mirror", "publish"):
            self.git("remote", "add", remote, "../" + remote + ".git")
        self.git("config", f"branch.{branch}.remote", "fetch")
        self.git("config", "remote.pushDefault", "mirror")
        self.git("config", f"branch.{branch}.pushRemote", "fetch")
        self.git("config", "--add", f"branch.{branch}.pushRemote", "publish")
        path = self.project["path"]
        with patch.object(core, "_run_git", wraps=core._run_git) as commands:
            self.assertEqual(core.resolve_push_remote(path, branch, None)[1], "publish")
            self.assertEqual(sum(c.args[1] == "config" for c in commands.call_args_list), 1)
        self.assertEqual(core.resolve_push_remote(path, branch.lower(), None)[1], "mirror")
        self.assertEqual(core.resolve_push_remote(path, branch, "origin")[1], "origin")
        self.git("config", "--unset-all", f"branch.{branch}.pushRemote")
        self.git("config", "--unset", "remote.pushDefault")
        self.assertEqual(core.resolve_push_remote(path, branch, None)[1], "fetch")
        with patch.object(core, "_run_git", wraps=core._run_git) as commands:
            core.validate_push_refs(path, branch, branch)
            self.assertEqual(commands.call_count, 1)
        with self.assertRaises(core.HubError) as failure:
            core.validate_push_refs(path, branch, "bad..ref")
        self.assertEqual(failure.exception.details["code"], "invalid_branch")

    def test_equal_mirror_tips_share_only_successful_comparisons(self):
        self.git("clone", "--bare", "-q", str(self.remote), "../mirror.git")
        for address in (str(self.remote), "../mirror.git"):
            self.git("remote", "set-url", "--add", "--push", "origin", address)
        self.git("commit", "-qm", "new", "--allow-empty")
        with patch.object(remote_state, "_compare", wraps=remote_state._compare) as compare:
            result = remote_state.inspect(self.project)
            self.assertEqual([r["ahead"] for r in result["destinations"]], [1, 1])
            self.assertEqual(compare.call_count, 1)
        good = {"status": "ahead", "ahead": 1, "behind": 0}
        with patch.object(remote_state, "_compare", side_effect=[ValueError("unreadable"), good]):
            result = remote_state.inspect(self.project)
            self.assertEqual([r["status"] for r in result["destinations"]], ["unknown", "ahead"])
            self.assertNotIn("nextPreviewArguments", result)

    def test_divergence_uses_push_url_and_leaves_no_objects_or_refs(self):
        tip = self.diverge()
        fetch_head = self.repo / ".git/FETCH_HEAD"
        fetch_head.write_bytes(b"keep\n")
        refs = self.git("show-ref")
        with patch.object(remote_state, "inspect", side_effect=AssertionError("default must stay local")):
            cached, = manage.overview()["projects"]
        self.assertEqual((cached["trackingSource"], cached["ahead"], cached["behind"]), ("local", 1, 0))
        live = mcp_server._call("hub_overview", {"verifyAhead": True})
        self.assertEqual(live["summary"]["diverged"], 1)
        self.assertEqual(live["summary"]["remoteVerified"], 1)
        row, = live["projects"]
        self.assertEqual((row["ahead"], row["behind"]), (1, 0))
        direct = mcp_server._call("hub_remote_status", {"project": self.ref})
        http = server.api_post("/api/projects/" + self.project["id"] + "/remote-status", {})
        cli = json.loads(subprocess.check_output(
            [sys.executable, str(core.ROOT / "hub.py"), "--data", str(self.data), "remote-status", self.ref, "--json"],
            timeout=25))
        for check in (row["remoteCheck"], direct, http, cli):
            self.assertNotIn("nextPreviewArguments", check)
            self.assertTrue(check["verified"])
            self.assertEqual(check["status"], "diverged")
            target, = check["destinations"]
            self.assertEqual((target["remoteTip"], target["ahead"], target["behind"]), (tip, 1, 1))
            self.assertIn("other.git", target["url"])
        self.assertEqual(self.git("show-ref"), refs)
        self.assertEqual(fetch_head.read_bytes(), b"keep\n")
        self.assertNotEqual(core._run_git(self.repo, "cat-file", "-e", tip).returncode, 0)

    def test_mixed_offline_missing_and_duplicate_destinations(self):
        self.git("remote", "set-url", "--push", "origin", str(self.remote))
        self.git("init", "--bare", "-q", "../empty.git")
        for url in ("../empty.git", "../offline.git", "../offline.git"):
            self.git("remote", "set-url", "--add", "--push", "origin", url)
        check = remote_state.inspect(self.project)
        self.assertEqual(check["status"], "mixed")
        self.assertFalse(check["verified"])
        self.assertEqual([r["status"] for r in check["destinations"]], ["synced", "new_branch", "unknown"])
        self.assertNotIn("nextPreviewArguments", check)
        self.assertIn("error", check["destinations"][-1])

    def test_target_change_blocks_handoff_and_moving_branch_discards_results(self):
        self.git("commit", "-qm", "new", "--allow-empty")
        plan = remote_state.inspect(self.project)["nextPreviewArguments"]
        self.git("remote", "set-url", "--push", "origin", "../changed.git")
        with self.assertRaises(core.HubError) as failed:
            mcp_server._call("hub_push", plan)
        self.assertEqual(failed.exception.details["code"], "destination_mismatch")

        def move(*args, **kwargs):
            self.git("commit", "-qm", "moved again", "--allow-empty")
            return self.base, None

        with patch.object(remote_state, "read_tip", side_effect=move), self.assertRaises(core.HubError) as stale:
            remote_state.inspect(self.project)
        self.assertEqual(stale.exception.details["code"], "remote_check_stale")

    def test_deadline_and_pool_limit_are_reported_as_unknown(self):
        self.git("commit", "-qm", "new", "--allow-empty")
        with patch.object(remote_state, "_read", side_effect=subprocess.TimeoutExpired("git", 1)):
            result = remote_state.inspect(self.project)
        self.assertFalse(result["verified"])
        self.assertIn("超时", result["destinations"][0]["error"])
        with patch.object(remote_state._slots, "acquire", return_value=False):
            overview = manage.overview(verify_ahead=True)
        self.assertEqual(overview["summary"]["remoteUnknown"], 1)
        self.assertEqual(overview["projects"][0]["remoteCheck"]["status"], "unknown")
        with core.git_environment({}, deadline=0), self.assertRaises(core.HubError) as timeout:
            remote_state.inspect(self.project)
        self.assertEqual(timeout.exception.details["code"], "remote_check_timeout")
        self.assertEqual(remote_state.inspect(self.project)["status"], "ahead")

    def test_ambiguous_and_invalid_remote_report_same_choices_as_preview(self):
        self.git("remote", "rename", "origin", "preview")
        self.git("config", "--unset", "branch.main.remote")
        self.git("remote", "add", "release", "https://user:secret@example.invalid/test?key=secret")
        for value, code in ((None, "remote_required"), ("typo", "unknown_remote")):
            with self.assertRaises(core.HubError) as check:
                remote_state.inspect(self.project, remote=value)
            with self.assertRaises(core.HubError) as preview:
                core.push_project(self.project, None, value, None, True)
            self.assertEqual(check.exception.details["code"], code)
            choices = check.exception.details["availableRemotes"]
            self.assertEqual(choices, preview.exception.details["availableRemotes"])
            self.assertNotIn("secret", str(choices))


class WorkflowTests(RemoteFixture):
    def test_cli_repeating_sha_and_fingerprint_never_masks_changed_push_url(self):
        def run(*args, expected=0):
            result = subprocess.run([sys.executable, str(core.ROOT / "hub.py"), "--data", str(self.data),
                                     "push", self.ref, "--json", *args], timeout=25, capture_output=True, check=False)
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            return json.loads(result.stdout)

        self.git("commit", "-qm", "new", "--allow-empty")
        sha = self.git("rev-parse", "main")
        preview = run("--dry-run", "--expect-sha", sha)
        self.git("remote", "set-url", "--push", "origin", "../another.git")
        failed = run("--preview-id", preview["previewId"], "--expect-sha", sha,
                     "--expect-destination", preview["destinationFingerprint"], expected=2)
        self.assertEqual((failed["code"], failed["changes"]), ("preview_stale", ["push_urls"]))
        self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), self.base)
        self.git("remote", "set-url", "--push", "origin", str(self.remote))
        retry = run("--dry-run", "--expect-sha", sha)
        done = run("--preview-id", retry["previewId"], "--expect-sha", sha,
                   "--expect-destination", retry["destinationFingerprint"])
        self.assertEqual((done["status"], done["closedBy"]), ("pushed", "cli"))
        self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), sha)

    def test_generated_workflow_server_full_handoff(self):
        catalog = Path(agent_plugin.prepare()["marketplacePath"])
        workflow = Path(agent_plugin.prepare(workflow=True)["marketplacePath"])
        self.assertNotEqual(catalog, workflow)
        plugin = workflow / "plugins" / agent_plugin.WORKFLOW
        self.assertTrue((plugin / "skills/push-project/SKILL.md").is_file())
        launch = json.loads((plugin / ".mcp.json").read_bytes())["mcpServers"][agent_plugin.WORKFLOW]
        snippets = server.api_get("/api/mcp-config", {"workflow": ["1"]})
        self.assertEqual(tomllib.loads(snippets["codex"])["mcp_servers"][agent_plugin.WORKFLOW], launch)
        self.assertEqual(json.loads(snippets["json"])["mcpServers"][agent_plugin.WORKFLOW], launch)
        with subprocess.Popen([launch["command"], *launch["args"]], cwd=self.root, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, encoding="utf-8") as proc:
            def request(method, **params):
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params}) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            def call(name, **kwargs):
                result = request("tools/call", name=name, arguments=kwargs)["result"]
                self.assertFalse(result["isError"], result)
                return result["structuredContent"]

            try:
                self.assertIn("hub_remote_status", request("initialize")["result"]["instructions"])
                names = {t["name"] for t in request("tools/list")["result"]["tools"]}
                self.assertIn("hub_commit", names)
                for tool in ("hub_run", "github_publish_project", "hub_sync", "github_create_repo"):
                    self.assertNotIn(tool, names)
                    self.assertEqual(request("tools/call", name=tool)["error"]["code"], -32602)
                denied = request("tools/call", name="hub_push", arguments={"project": self.ref})["result"]
                self.assertEqual(denied["structuredContent"]["code"], "preview_id_required")
                ref = call("hub_search", query=self.project["name"])["items"][0]["ref"]
                call("hub_organize", projects=[ref], group="QA", addTags=["workflow"])
                self.assertEqual(call("hub_search", group="QA", tags=["workflow"])["items"][0]["ref"], ref)
                head = call("hub_status", project=ref)["headSha"]
                (self.repo / "change.txt").write_text("test", encoding="utf-8")
                commit = call("hub_commit", project=ref, files=["change.txt"], goal="verify workflow",
                              message="test", branch="main", expectedHead=head, requestId="workflow-qa-001")
                check = call("hub_remote_status", project=ref)
                self.assertEqual(check["status"], "ahead")
                preview = call("hub_push", **commit["nextPreviewArguments"])
                self.assertEqual(preview["preflight"]["boardGoal"], "verify workflow")
                self.assertEqual(preview["previewSource"], "mcp")
                self.assertEqual(preview["destinationFingerprint"], check["nextPreviewArguments"]["expectedDestination"])
                for guard, code in (({"expectedSha": head}, "unexpected_local_sha"),
                                    ({"expectedDestination": "0" * 64}, "destination_mismatch")):
                    failed = request("tools/call", name="hub_push", arguments={**preview["pushArguments"], **guard})
                    self.assertEqual(failed["result"]["structuredContent"].get("code"), code, failed)
                self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), head)
                done = call("hub_push", **preview["pushArguments"], expectedSha=commit["sha"],
                            expectedDestination=preview["destinationFingerprint"])
                receipt = call("hub_push_review", **preview["reviewArguments"])
                self.assertEqual((receipt["status"], receipt["closedBy"], receipt["attemptCount"]), ("pushed", "mcp", 1))
                self.assertEqual(receipt["closedAt"], done["closedAt"])
                history = call("hub_push_history", project=ref, limit=1)
                self.assertEqual(history["history"], server.api_get(
                    "/api/projects/" + self.project["id"] + "/push-history", {})["history"])
                self.assertEqual(history["history"][0]["closedAt"], receipt["closedAt"])
                self.assertEqual(history["activePreviews"], [])
                self.assertEqual(call("hub_remote_status", project=ref)["status"], "synced")
            finally:
                proc.stdin.close()
                proc.wait(timeout=10)

    def test_workflow_install_is_targeted_and_preserves_catalog(self):
        home = self.root / "home"
        target = home / ".workbuddy/mcp.json"
        other = home / ".cursor/mcp.json"
        for path in (target, other):
            path.parent.mkdir(parents=True)
            path.write_bytes(b'{"mcpServers":{}}')

        def connect(**opts):
            return local_agents.connect(home=home, roaming=home, local=home, hermes=home, **opts)

        connect(install=True)
        before = other.read_bytes()
        with self.assertRaises(core.HubError):
            connect(workflow=True, install=True)
        for install, expected in ((False, "available"), (True, "installed"), (True, "configured")):
            row, = connect(workflow=True, install=install, agent="WorkBuddy")
            self.assertEqual(row["status"], expected)
            self.assertEqual(other.read_bytes(), before)
        entries = json.loads(target.read_bytes())["mcpServers"]
        self.assertEqual(entries[local_agents.NAME]["args"][-1], "--catalog-only")
        self.assertEqual(entries[agent_plugin.WORKFLOW]["args"][-1], "--workflow")

    def test_cli_and_mcp_preflight_route_different_permissions(self):
        self.git("commit", "-qm", "new", "--allow-empty")
        with patch.object(github, "push_auth_info", side_effect=lambda _: {"agentPushAllowed": False}):
            cli = core.push_project(self.project, None, None, None, True)
            agent = mcp_server._call("hub_push", {"project": self.ref, "dryRun": True})
        self.assertEqual(cli["preflight"]["nextAction"], "confirm_or_review")
        self.assertFalse(cli["preflight"]["authorization"]["requiresReview"])
        self.assertEqual(agent["preflight"]["nextAction"], "request_human_review")
        self.assertTrue(agent["preflight"]["authorization"]["requiresReview"])
        done = server.api_post("/api/projects/" + self.project["id"] + "/confirm-push",
                               {"previewId": agent["previewId"]})
        self.assertEqual((done["previewSource"], done["closedBy"]), ("mcp", "review"))
        self.assertEqual(done["lastAttemptSource"], "review")

    def test_tls_pre_hook_retry_and_lost_receipt_do_not_resend(self):
        url = "https://example.invalid/repo.git"
        error = b"fatal: unable to access 'https://example.invalid/': schannel: failed to receive handshake"
        options = remote_state.tls_options(url, error)
        self.assertIn("http.version=HTTP/1.1", options)
        self.assertNotIn("sslverify", str(options).lower())
        self.assertFalse(remote_state.tls_options("ssh://example.invalid", error))
        self.assertFalse(remote_state.tls_options(url, error + b" certificate not trusted"))
        self.git("commit", "-qm", "new", "--allow-empty")
        preview = core.push_project(self.project, None, None, None, True)
        git = core._run_git
        sends = []

        def transport(path, *args, **kwargs):
            if "push" not in args:
                return git(path, *args, **kwargs)
            sends.append(args)
            if len(sends) == 1:  # handshake failed before any hook or write
                return subprocess.CompletedProcess(args, 128, b"", error)
            self.assertIn("http.version=HTTP/1.1", args)
            result = git(path, *args, **kwargs)
            self.assertEqual(result.returncode, 0, result.stderr)
            return subprocess.CompletedProcess(args, 128, b"", error)  # remote updated, reply lost

        with patch.object(core, "_run_git", side_effect=transport), patch.object(remote_state, "tls_options", return_value=options):
            with self.assertRaises(core.HubError) as lost:
                mcp_server._call("hub_push", preview["pushArguments"])
            self.assertEqual(lost.exception.details["code"], "push_outcome_unknown")
            self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), preview["sha"])
            retry = lost.exception.details["retryArguments"]
            self.assertEqual(retry, {"project": self.ref, "previewId": preview["previewId"]})
            done = mcp_server._call("hub_push", retry)
        self.assertTrue(done["recovered"])
        self.assertEqual(len(sends), 2)
        receipt = push_review.read(self.project, preview["previewId"], status_only=True)
        self.assertEqual(receipt["attemptCount"], 1)
        self.assertEqual(receipt["lastFailureCode"], "push_outcome_unknown")
        self.assertTrue(receipt["transportRetried"])


@unittest.skipUnless(sync_playwright and any(
    (Path(os.environ[key]) / "Microsoft/Edge/Application/msedge.exe").is_file()
    for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if key in os.environ
), "requires Microsoft Edge and Playwright")
class RemoteStateUiTests(RemoteFixture):
    def open_page(self):
        app, url = server.start(0)
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(channel="msedge", headless=True)
        self.addCleanup(browser.close)
        page = browser.new_page(viewport={"width": 1366, "height": 820})
        page.set_default_timeout(12000)
        page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async t => window.copied=t}})")
        self.errors = []
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        return page, url

    def test_review_lists_other_active_branches_and_closes_exact_id(self):
        self.git("commit", "-qm", "new", "--allow-empty")
        self.git("branch", "release")
        main = mcp_server._call("hub_push", {"project": self.ref, "branch": "main", "dryRun": True})
        release = core.push_project(self.project, "release", None, None, True)
        page, url = self.open_page()
        page.set_viewport_size({"width": 320, "height": 700})
        page.goto(url)
        banner = page.locator("#agent-push-banner")
        expect(banner).to_be_visible()
        self.assertLess(banner.bounding_box()["height"], 150)
        self.assertGreater(page.locator("#home").bounding_box()["height"], 400)
        expect(page.locator("[data-apb-open]")).to_be_in_viewport()
        page.set_viewport_size({"width": 1366, "height": 820})
        hero = page.locator("#review-body .rv-hero")
        file_page, resume_tree = core.file_page, threading.Event()

        def delayed_tree(*args):
            resume_tree.wait(20)
            return file_page(*args)

        # Opening a review must not depend on enumeration of the source tree.
        with patch.object(core, "file_page", side_effect=delayed_tree):
            try:
                page.goto(url + release["reviewFragment"])
                hero.wait_for()
                expect(hero).to_contain_text("命令行 预演")
                expect(hero).to_contain_text(release["previewId"][:12])
            finally:
                resume_tree.set()
        self.assertGreaterEqual(hero.evaluate("el => parseFloat(getComputedStyle(el).paddingLeft)"), 12)
        page.locator(f'[data-hist-token="{main["previewId"]}"]').click()
        expect(hero).to_contain_text("MCP Agent 预演")
        page.locator("#review-confirm").click()
        expect(hero).to_contain_text("已尝试 1 次")
        expect(hero).to_contain_text("审核页")
        history = mcp_server._call("hub_push_history", {"project": self.ref})
        active, = history["activePreviews"]
        self.assertEqual((active["previewId"], active["previewSource"]), (release["previewId"], "cli"))
        self.assertEqual((history["history"][0]["previewId"], history["history"][0]["closedBy"]),
                         (main["previewId"], "review"))
        self.assertFalse(self.errors, self.errors)

    def test_overview_filter_refresh_and_workflow_config(self):
        self.diverge()
        page, url = self.open_page()
        page.goto(url)
        cell = page.locator(".remote-cell")
        expect(cell).to_contain_text("核实远端")
        page.locator("#home-verify").click()
        page.locator('[data-filter="ahead"]').click()
        expect(cell).to_contain_text("已分叉 ↑1 ↓1")
        expect(page.locator("#home-verification")).to_contain_text("1 个存在分叉")
        # A scheduled refresh must preserve the dated check and focused filter
        # when local state is unchanged, unlike an explicit manual refresh below.
        ahead = page.locator('[data-filter="ahead"]')
        ahead.focus()
        page.evaluate("() => loadHome(true)")
        expect(ahead).to_be_focused()
        expect(cell).to_contain_text("已分叉 ↑1 ↓1")
        expect(cell).to_contain_text("上次核实")
        page.set_viewport_size({"width": 390, "height": 844})
        self.assertTrue(page.locator("#home-table").evaluate("t=>t.scrollWidth<=t.clientWidth"))
        page.set_viewport_size({"width": 1366, "height": 820})
        self.git("remote", "set-url", "--push", "origin", "../offline.git")
        page.locator("[data-verify]").click()
        expect(cell).to_contain_text("未核实")
        expect(cell).not_to_contain_text("已分叉")

        # Simulate the response arriving after a new local snapshot was loaded.
        started, release = threading.Event(), threading.Event()

        def slow(*args, **kwargs):
            started.set()
            release.wait(20)
            return self.base, None

        with patch.object(remote_state, "read_tip", side_effect=slow):
            # Wait for dispatch before blocking the test thread on the Git worker.
            with page.expect_request("**/remote-status"):
                page.locator("[data-verify]").click()
            try:
                expect(cell).to_contain_text("核实中")
                self.assertTrue(started.wait(12))
                page.locator("#home-refresh").click()
                expect(page.locator("#home-verification")).to_be_hidden(timeout=12000)
            finally:
                with page.expect_response("**/remote-status"):
                    release.set()
        page.locator("#btn-agent").click()
        page.locator("[data-copy-workflow]").click()
        page.wait_for_function("!!window.copied")
        copied = json.loads(page.evaluate("window.copied"))["mcpServers"][agent_plugin.WORKFLOW]
        self.assertEqual(copied["args"][-2:], ["mcp", "--workflow"])
        self.assertIn(str(self.data.resolve()), copied["args"])
        expect(cell).not_to_contain_text("领先")
        self.assertFalse(self.errors, self.errors)

    def test_responsive_navigation_search_and_workspace(self):
        page, url = self.open_page()
        page.emulate_media(reduced_motion="reduce")
        link = page.locator("#home-table .project-link")
        overview, resume = manage.overview, threading.Event()

        def delayed_overview(group):
            resume.wait(15)
            return overview(group)

        with patch.object(manage, "overview", side_effect=delayed_overview):
            try:
                page.goto(url)
                link.wait_for()
                expect(link).to_have_text("workspace")
                expect(page.locator(".st-cell")).to_have_text("状态待读取")
                expect(page.locator('[data-filter="ahead"]')).to_be_disabled()
                link.focus()
            finally:
                resume.set()
            expect(page.locator("#home-refresh")).to_be_enabled(timeout=12000)
        expect(link).to_be_focused()
        expect(page.locator(".st-cell")).to_contain_text("干净")
        expect(page.locator('[data-filter="ahead"]')).to_be_enabled()
        self.assertEqual(page.locator("#home").evaluate("el => getComputedStyle(el, '::after').animationName"), "none")
        page.locator("#home-sort").select_option("group")
        page.locator("#home-query").fill("not-a-match")
        expect(page.locator("#home-count")).to_have_text("0")
        page.locator("#home-query").fill("main")
        expect(page.locator("#home-count")).to_have_text("1")

        def check_widths(selectors):
            overflow = page.locator(selectors).evaluate_all(
                "nodes => nodes.filter(n => n.scrollWidth > n.clientWidth + 1).map(n => n.id || n.className)"
            )
            self.assertEqual(overflow, [])

        page.set_viewport_size({"width": 320, "height": 700})
        check_widths("body, #home, .list-tools, .home-cards, .home-table-wrap")
        page.locator("#open-nav").click()
        expect(page.locator("#close-nav")).to_be_focused()
        self.assertTrue(page.locator("#main").evaluate("el => el.inert"))
        toggle = page.locator(".group-toggle").first
        toggle.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(page.locator(".proj-item")).to_be_hidden()
        toggle.press("Space")
        expect(page.locator(".proj-item")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("#open-nav")).to_be_focused()
        page.locator("#mobile-search").click()
        page.locator('[data-mode="code"]').click()
        expect(page.locator("#pal-opts")).to_be_visible()
        check_widths(".palette-box, .palette-input, .pal-opts")
        page.keyboard.press("Tab")
        expect(page.locator('[data-mode="projects"]')).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Escape")
        expect(page.locator("#mobile-search")).to_be_focused()
        link.press("Enter")
        expect(page.locator("#project")).to_be_visible()
        for width in [320, 390, 768, 1024, 1085, 1366]:
            page.set_viewport_size({"width": width, "height": 820})
            check_widths("body, #project, .actions, .tabs, .stats, #tab-source")
        expect(page.locator("#sidebar")).to_be_visible()
        expect(page.locator("#open-nav")).to_be_hidden()
        self.assertFalse(self.errors, self.errors)
