"""Verify selection and historical revision paging in an actual desktop browser."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import core, server

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


def edge_available():
    return any((Path(os.environ[key]) / "Microsoft/Edge/Application/msedge.exe").is_file()
               for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if key in os.environ)


@unittest.skipUnless(sync_playwright and edge_available(), "requires Microsoft Edge and Playwright")
class LargeHistoryUiTests(unittest.TestCase):
    def test_selected_paths_and_pinned_history_survive_paging(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo, data = root / "repo", root / "data"
        repo.mkdir()
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "hub.json"))
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                                                 "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
                                                 "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid"}))
        def git(*args, data=None):
            return subprocess.check_output(["git", "-C", str(repo), *args], input=data, timeout=30).decode().strip()
        git("init", "-qb", "main")
        history = []
        for i in range(93):
            title = f"seed {i}".encode()
            history.append(b"commit refs/heads/main\ncommitter QA <qa@example.invalid> 1000000000 +0000\n"
                           + f"data {len(title)}\n".encode() + title + b"\n\n")
        git("fast-import", "--quiet", data=b"".join(history))
        paths = [f"change-{i:03}.txt" for i in range(401)]
        for name in paths:
            (repo / name).write_bytes(b"content\n")
        (repo / paths[0]).write_bytes(b"preview line\n" * 9000 + b"LAST_PATCH_LINE\n")
        project = core.add_project(str(repo))
        app, url = server.start(0)
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.set_default_timeout(10000)
            page.goto(url + "#" + project["id"] + ":changes")
            checks = page.locator("#chg-list input[type=checkbox]")
            expect(page.locator("#chg-range")).to_have_text("1–200 / 401")
            expect(checks).to_have_count(200)
            check = lambda name: page.locator(f'#chg-list input[data-path="{name}"]')
            page.locator("#chg-all").uncheck()
            check(paths[0]).check()
            page.locator("#chg-list .path").first.click()
            expect(page.locator("#chg-diff")).to_contain_text("显示开头部分")
            expect(page.locator("#chg-diff")).not_to_contain_text("LAST_PATCH_LINE")
            page.locator("#chg-next").click()
            check(paths[203]).check()
            page.locator("#chg-next").click()
            expect(checks).to_have_count(1)
            check(paths[400]).check()
            (repo / "unrelated.txt").write_bytes(b"other agent\n")
            page.locator("#btn-refresh-chg").click()
            expect(page.locator("#chg-range")).to_have_text("401–402 / 402")
            expect(check("unrelated.txt")).not_to_be_checked()
            page.locator("#chg-prev").click()
            expect(check(paths[203])).to_be_checked()
            page.locator("#chg-prev").click()
            expect(check(paths[0])).to_be_checked()
            expect(page.locator("#chg-sel-count")).to_contain_text("3/402")
            page.locator("#cm-msg").fill("selected across three pages")
            with page.expect_response(lambda r: r.url.endswith("/commit") and r.request.method == "POST") as submitted:
                page.locator("#commit-form button[type=submit]").click()
            self.assertTrue(submitted.value.ok, submitted.value.text())
            self.assertEqual(git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines(),
                             [paths[i] for i in (0, 203, 400)])
            expect(page.locator("#chg-sel-count")).to_contain_text("399/399")
            actual = git("rev-list", "HEAD").splitlines()
            self.assertEqual(len(actual), 94)
            page.locator('#tabs [data-tab="history"]').click()
            rows = page.locator("#hist-list [data-sha]")
            expect(rows).to_have_count(80)
            expect(page.locator("#hist-detail")).to_contain_text("显示开头部分")
            expect(page.locator("#hist-detail")).not_to_contain_text("LAST_PATCH_LINE")
            def visible_shas():
                return rows.evaluate_all("(items) => items.map(item => item.dataset.sha)")
            self.assertEqual(visible_shas(), actual[:80])
            git("commit", "--allow-empty", "-qm", "new while reading history")
            page.locator("#hist-next").click()
            expect(rows).to_have_count(14)
            self.assertEqual(visible_shas(), actual[80:])
            expect(page.locator("#hist-next")).to_be_disabled()
            page.locator("#hist-prev").click()
            expect(rows).to_have_count(80)
            self.assertEqual(visible_shas(), actual[:80])
            self.assertEqual(errors, [])
            browser.close()
