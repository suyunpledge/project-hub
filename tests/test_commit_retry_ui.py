"""A dropped HTTP confirmation must retain the original commit intent across a reload."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import board, core, server

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


def _edge_installed():
    return any((Path(os.environ[key]) / "Microsoft/Edge/Application/msedge.exe").is_file()
               for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if key in os.environ)


@unittest.skipUnless(sync_playwright and _edge_installed(), "requires Microsoft Edge and Playwright")
class CommitRetryUiTests(unittest.TestCase):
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
