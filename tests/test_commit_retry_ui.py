"""A dropped HTTP confirmation must retain the original commit intent across a reload."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hub import board, core, server

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


def _edge_installed():
    return any((Path(os.environ[key]) / "Microsoft/Edge/Application/msedge.exe").is_file()
               for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if key in os.environ)


class CommitResponseTests(unittest.TestCase):
    def test_dropped_http_reply_does_not_reclassify_a_completed_operation(self):
        for failure in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            for headers in (True, False):
                with self.subTest(failure=failure, headers=headers):
                    handler = object.__new__(server.Handler)
                    handler.headers = {"Host": "127.0.0.1"}
                    handler.send_response = Mock()
                    handler.send_header = Mock()
                    handler.end_headers = Mock(side_effect=failure if headers else None)
                    handler.wfile = Mock()
                    handler.wfile.write.side_effect = failure
                    submit = Mock(return_value={"committed": True})
                    handler._guard(submit)
                    submit.assert_called_once()
                    handler.send_response.assert_called_once_with(200)
                    self.assertTrue(handler.close_connection)


@unittest.skipUnless(sync_playwright and _edge_installed(), "requires Microsoft Edge and Playwright")
class CommitRetryUiTests(unittest.TestCase):
    def test_fresh_git_identity_cancel_then_explicit_commit(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        repo = root / "clean"
        repo.mkdir()
        self.enterContext(patch.object(core, "DATA_DIR", root / "data"))
        self.enterContext(patch.object(core, "REGISTRY_FILE", root / "data/hub.json"))
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}))
        for key in tuple(os.environ):
            if key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_")) or key == "EMAIL":
                del os.environ[key]
        core.git(str(repo), "init", "-qb", "main")
        core.git(str(repo), "config", "user.useConfigOnly", "true")
        (repo / "first.txt").write_text("first\n", encoding="utf-8")
        project = core.add_project(str(repo))
        app, url = server.start(0)
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        with sync_playwright() as driver:
            browser = driver.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            page.set_default_timeout(20_000)
            intents = []
            page.on("request", lambda req: intents.append(req.post_data_json)
                    if req.method == "POST" and req.url.endswith("/commit") else None)
            page.goto(url + "#" + project["id"] + ":changes")
            expect(page.locator('#chg-list [data-path="first.txt"]')).to_be_checked()
            page.locator("#cm-msg").fill("first commit")
            submit = page.locator("#commit-form button[type=submit]")
            submit.click()
            modal = page.locator("#dlg")
            expect(modal).to_be_visible(timeout=20_000)
            expect(modal).to_contain_text("填写本次提交的身份")
            expect(modal).to_contain_text("main")
            modal.get_by_role("button", name="取消").click()
            expect(page.locator("#retry-commit")).to_be_hidden()
            expect(page.locator("#cm-msg")).to_have_value("first commit")
            self.assertFalse((repo / ".git/index").exists())
            self.assertFalse(core.git(str(repo), "for-each-ref"))
            submit.click()
            expect(modal).to_be_visible(timeout=20_000)
            for width in (390, 768, 1280):
                page.set_viewport_size({"width": width, "height": 800})
                self.assertTrue(modal.evaluate("(d) => d.scrollWidth <= d.clientWidth && d.offsetWidth <= innerWidth"))
            modal.locator('[name="authorName"]').fill("测试用户")
            modal.locator('[name="authorEmail"]').fill("test@example.invalid")
            modal.get_by_role("button", name="确认身份并提交").click()
            expect(page.locator("#cm-msg")).to_have_value("", timeout=30_000)
            self.assertEqual(len(intents), 3)
            self.assertEqual(len({i["requestId"] for i in intents}), 3)
            self.assertEqual(intents[-1]["files"], ["first.txt"])
            self.assertEqual(core.git(str(repo), "log", "--format=%an <%ae> %ce").strip(),
                             "测试用户 <test@example.invalid> test@example.invalid")
            self.assertFalse(core.git(str(repo), "config", "user.name", check=False))
            self.assertEqual(len(board.read(project)["entries"]), 1)
            browser.close()

    def test_lost_receipt_reloads_and_resends_only_original_intent(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        repo = root / "app"
        repo.mkdir()
        self.enterContext(patch.object(core, "DATA_DIR", root / "data"))
        self.enterContext(patch.object(core, "REGISTRY_FILE", root / "data/hub.json"))
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                                                   "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
                                                   "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid"}))
        core.git(str(repo), "init", "-qb", "main")
        core.git(str(repo), "commit", "--allow-empty", "-qm", "base")
        base = core.git(str(repo), "rev-parse", "HEAD").strip()
        (repo / "feature.txt").write_text("reviewed\n", encoding="utf-8")
        project = core.add_project(str(repo))
        app, url = server.start(0)
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        with sync_playwright() as driver:
            browser = driver.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            page.set_default_timeout(15_000)
            intent, receipts, errors = [], [], []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            def intercept(route):
                if route.request.method != "POST":
                    return route.continue_()
                intent.append(route.request.post_data_json)
                if len(intent) == 3:
                    return route.fulfill(status=409, json={"code": "commit_outcome_unknown", "requiresReview": True,
                        "error": "目标分支已移动", "candidateSha": base, "actualHead": sha,
                        "hint": "请核对当前历史。", "requestId": intent[-1]["requestId"]})
                if len(intent) in (4, 5):
                    pending = len(intent) == 4
                    return route.fulfill(json={"status": "committed", "committed": True, "sha": sha, "branch": "main",
                        "requestReceiptPending": pending, "replayed": not pending,
                        "board": {"recorded": not pending, "pending": pending, "message": "留言登记待核实"}})
                if len(intent) == 6:
                    return route.fulfill(status=409, json={"code": "commit_outcome_unknown", "requiresReview": True,
                        "reason": "git_lock_exists", "error": "Git 无法创建已存在的锁文件 main.lock。"})
                if len(intent) == 7:
                    return route.fulfill(status=409, json={"code": "commit_outcome_unknown", "requiresReview": False,
                        "reason": "reflog_not_current", "error": "请等待共享盘的分支和引用日志一致，再用原编号重试。",
                        "actualHead": base, "visibleReflogHead": sha, "retryWithSameRequestId": True})
                response = route.fetch(timeout=60_000)
                receipts.append(response.json())
                if len(receipts) == 1:
                    # Git and the board have already been written by the actual server.
                    return route.abort("connectionreset")
                route.fulfill(response=response)

            page.route("**/api/projects/*/commit", intercept)
            page.goto(url + "#" + project["id"] + ":changes")
            expect(page.locator('#chg-list [data-path="feature.txt"]')).to_be_checked()
            page.locator("#cm-msg").fill("my feature")
            page.locator("#cm-goal").fill("keep reviewed scope")
            failed_commit = lambda req: req.url.endswith("/commit") and req.method == "POST"
            with page.expect_event("requestfailed", predicate=failed_commit, timeout=60_000):
                page.locator("#commit-form button[type=submit]").click()
            retry = page.get_by_role("button", name="用原编号重试上次提交")
            expect(retry).to_be_enabled()
            expect(retry).to_be_visible()
            page.reload()
            expect(retry).to_be_visible()
            expect(page.locator("#chg-list")).to_contain_text("工作区干净")
            self.assertEqual(len(receipts), 1)
            sha = receipts[0]["sha"]
            self.assertEqual(sha, core.git(str(repo), "rev-parse", "HEAD").strip())
            self.assertIn(intent[0]["requestId"], retry.get_attribute("title"))

            (repo / "unrelated.txt").write_text("other agent\n", encoding="utf-8")
            page.locator("#btn-refresh-chg").click()
            page.locator('#chg-list [data-path="unrelated.txt"]').uncheck()
            page.locator("#cm-msg").fill("draft for another task")
            with page.expect_response(lambda r: failed_commit(r.request), timeout=60_000):
                retry.click()
            expect(retry).to_be_hidden()
            expect(page.locator("#cm-msg")).to_have_value("draft for another task")
            self.assertEqual(intent, [intent[0], intent[0]])
            self.assertEqual(intent[0]["files"], ["feature.txt"])
            self.assertTrue(receipts[1]["replayed"])
            self.assertEqual(receipts[1]["sha"], sha)
            self.assertEqual(core.git(str(repo), "rev-list", base + "..main").splitlines(), [sha])
            self.assertEqual(core.git(str(repo), "status", "--porcelain").strip(), "?? unrelated.txt")
            note, = board.read(project)["entries"]
            self.assertEqual((note["sha"], note["files"], note["goal"]), (sha, ["feature.txt"], "keep reviewed scope"))
            with self.subTest("a review stop survives reload and can be closed without sending another commit"):
                page.locator('#chg-list [data-path="unrelated.txt"]').check()
                page.locator("#commit-form button[type=submit]").click()
                review = page.locator("#commit-review-reason")
                expect(review).to_contain_text(base)
                expect(review).to_contain_text(sha)
                page.reload()
                expect(review).to_contain_text("目标分支已移动")
                page.get_by_role("button", name="已核对，结束本次重试").click()
                expect(review).to_be_hidden()
                expect(retry).to_be_hidden()
                self.assertEqual(len(intent), 3)
                self.assertEqual(core.git(str(repo), "rev-parse", "HEAD").strip(), sha)
            with self.subTest("confirmed SHA remains visible while only the receipt is pending"):
                page.locator('#chg-list [data-path="unrelated.txt"]').check()
                page.locator("#cm-msg").fill("check confirmed receipt")
                page.locator("#commit-form button[type=submit]").click()
                expect(review).to_contain_text("已确认提交 " + sha)
                page.reload()
                expect(review).to_contain_text(sha)
                retry.click()
                expect(retry).to_be_hidden()
                expect(review).to_be_hidden()
                self.assertEqual(intent[3], intent[4])
            with self.subTest("waiting for SMB visibility replaces the old lock warning on the same request"):
                page.locator('#chg-list [data-path="unrelated.txt"]').check()
                page.locator("#cm-msg").fill("recover from lock")
                page.locator("#commit-form button[type=submit]").click()
                expect(review).to_contain_text("main.lock")
                retry.click()
                expect(review).to_contain_text("引用日志 " + sha)
                expect(review).not_to_contain_text("main.lock")
                page.reload()
                expect(review).to_contain_text("当前分支 " + base)
                expect(page.get_by_role("button", name="已核对，结束本次重试")).to_be_hidden()
                retry.click()
                expect(retry).to_be_hidden()
                expect(review).to_be_hidden()
                self.assertEqual(intent[5:], [intent[5]] * 3)
            self.assertEqual(errors, [])
            browser.close()
