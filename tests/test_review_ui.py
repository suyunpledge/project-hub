"""End-to-end coverage for revision-pinned review and project-scoped handoff views."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import board, core, server

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


def edge_available():
    return any((Path(os.environ[key]) / "Microsoft/Edge/Application/msedge.exe").is_file()
               for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if key in os.environ)


@unittest.skipUnless(sync_playwright and edge_available(), "requires Microsoft Edge and Playwright")
class ReviewUiTests(unittest.TestCase):
    def test_preview_and_board_links_open_the_recorded_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.exercise_review(root)

    def exercise_review(self, root):
        repo, other, data = root / "alpha", root / "beta", root / "data"
        repo.mkdir()
        other.mkdir()
        with patch.object(core, "DATA_DIR", data), patch.object(core, "REGISTRY_FILE", data / "hub.json"), \
                patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                                        "GIT_AUTHOR_NAME": "Tester", "GIT_COMMITTER_NAME": "Tester",
                                        "GIT_AUTHOR_EMAIL": "qa@example.invalid", "GIT_COMMITTER_EMAIL": "qa@example.invalid"}):
            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args], timeout=15, encoding="utf-8").strip()

            p = core.add_project(str(repo))
            other_project = core.add_project(str(other))
            git("init", "-qb", "main")
            name = "changes.txt"
            (repo / name).write_text("main only\n")
            (repo / "deleted.txt").write_text("removed in review\n")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("init", "--bare", "-q", str(root / "remote.git"))
            git("remote", "add", "origin", str(root / "remote.git"))
            git("push", "-q", "origin", "main")
            git("switch", "-qc", "feature")
            (repo / name).write_text("first\nreviewed text\n")
            (repo / "deleted.txt").unlink()
            sha = board.commit(p, "feature", "reviewed commit", goal="记录特定版本")["sha"]
            git("switch", "-q", "main")

            app, url = server.start(0)
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(channel="msedge", headless=True)
                    page = browser.new_page()
                    page.set_default_timeout(10000)
                    errors = []
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    page.goto(url + "#" + p["id"] + ":push")
                    body = page.locator("#review-body")
                    expect(body).to_contain_text("暂无待审核")
                    preview = core.push_project(p, "feature", "origin", "main", True)
                    expect(body.locator("#review-confirm")).to_be_visible()
                    # Move the reviewed branch while the human is reading its old preview.
                    git("switch", "-q", "feature")
                    (repo / name).write_text("first\nlater branch tip\n")
                    git("commit", "-qam", "later commit")
                    new_tip = git("rev-parse", "HEAD")
                    git("switch", "-q", "main")
                    body.locator(".rv-files-details summary").click()
                    body.locator('[data-rv-file="changes.txt"]').click()
                    expect(page.locator("#src-ref")).to_have_value(sha)
                    expect(page.locator("#viewer")).to_contain_text("reviewed text")
                    pinned = url + preview["reviewFragment"]
                    page.goto(pinned)
                    body.locator(".rv-files-details summary").click()
                    body.locator('[data-rv-file="deleted.txt"]').click()
                    expect(page.locator("#src-ref")).to_have_value(base)
                    expect(page.locator("#viewer")).to_contain_text("removed in review")
                    with self.assertRaises(core.HubError):
                        core.push_project(p, "feature", "origin", "main", False, preview["previewId"])
                    page.goto(pinned)
                    body.locator('[data-loc-path="changes.txt"]').click()
                    expect(page.locator("#src-ref")).to_have_value(new_tip)
                    expect(page.locator("#viewer tr.hl")).to_contain_text("later branch tip")

                    page.locator('#tabs [data-tab="board"]').click()
                    expect(page.locator("#board-body")).to_contain_text("记录特定版本")
                    page.locator("[data-bsha]").first.click()
                    expect(page.locator("#hist-detail h4")).to_contain_text("reviewed commit")
                    expect(page.locator("#hist-ref")).to_have_value(sha)
                    page.locator('#tabs [data-tab="board"]').click()
                    page.locator('[data-bfile="changes.txt"]').click()
                    expect(page.locator("#viewer")).to_contain_text("reviewed text")
                    expect(page.locator("#src-ref")).to_have_value(sha)
                    board.path_for(other_project).write_text("invalid note", encoding="utf-8")
                    page.goto(url + "#" + other_project["id"] + ":board")
                    expect(page.locator("#board-body")).to_contain_text("无法读取")
                    expect(page.locator("#board-body")).not_to_contain_text("记录特定版本")
                    expect(page.locator("#board-copy-path")).to_be_hidden()
                    # A tracking branch may have a different name and a distinct push URL.
                    git("push", "-q", "origin", "feature:release")
                    git("remote", "add", "mirror", str(root / "remote.git"))
                    git("remote", "set-url", "--add", "--push", "mirror", str(root / "unused.git"))
                    git("fetch", "-q", "mirror")
                    git("branch", "--set-upstream-to", "mirror/release", "main")
                    page.goto(url + "#" + p["id"] + ":source")
                    page.once("dialog", lambda prompt: prompt.accept())
                    with page.expect_response(lambda response: response.url.endswith("/sync")) as sync:
                        page.locator("#btn-sync").click()
                    self.assertTrue(sync.value.ok, sync.value.text())
                    self.assertEqual(git("rev-parse", "main"), new_tip)
                    page.locator("#btn-settings").click()
                    name_input = page.locator('#dlg [name="name"]')
                    updated_name = "已更新名称"
                    name_input.fill(updated_name)
                    name_input.press("Enter")
                    expect(page.locator("#p-name")).to_have_text(updated_name)
                    self.assertEqual(errors, [])
                    browser.close()
            finally:
                app.shutdown()
                app.server_close()
