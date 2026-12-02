"""Large source trees and assets remain reachable through the normal project API."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hub import core, server

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


class LargeFileBrowserTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        data = self.root / "data"
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "hub.json"))
        self.enterContext(patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Tests", "GIT_COMMITTER_NAME": "Tests",
            "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }))
        self.git("init", "-qb", "main")
        self.project = core.add_project(str(self.repo))
        self.api = "/api/projects/" + self.project["id"]

    def git(self, *args, data=b""):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], input=data, timeout=20).strip()

    def large_tree(self):
        oid = self.git("hash-object", "-w", "--stdin", data=b"line\n" * 99999 + b"last line")
        entries = b"".join(b"100644 blob " + oid + f"\tfile-{i:05d}.txt\n".encode() for i in range(20017))
        tree = self.git("mktree", data=entries).decode()
        snapshot = self.git("commit-tree", tree, "-m", "snapshot").decode()
        self.git("update-ref", "refs/heads/snapshot", snapshot)

    def test_filter_and_page_reach_past_the_legacy_file_limit(self):
        self.large_tree()
        request = {"ref": ["snapshot"], "view": ["page"], "limit": ["10"]}
        legacy = server.api_get(self.api + "/files", {"ref": ["snapshot"]})
        self.assertEqual(len(legacy), core.MAX_FILES)
        self.assertNotIn("file-20016.txt", legacy)
        page = server.api_get(self.api + "/files", {**request, "offset": ["20010"]})
        self.assertEqual(page["files"], [f"file-{i:05d}.txt" for i in range(20010, 20017)])
        self.assertIsNone(page["nextOffset"])
        hit = server.api_get(self.api + "/files", {**request, "q": ["FILE-20016"]})
        self.assertEqual(hit["files"], ["file-20016.txt"])
        self.assertTrue(server.api_get(self.api + "/file", {"ref": ["snapshot"], "path": hit["files"]})["content"].endswith("last line"))

    def test_working_tree_scope_and_branch_move_during_preview(self):
        source = self.repo / "source.txt"
        source.write_bytes(b"old")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("branch", "snapshot")
        source.write_bytes(b"new")
        self.git("commit", "-qam", "new")
        (self.repo / ".gitignore").write_text("ignored/\n")
        (self.repo / "ignored").mkdir()
        (self.repo / "ignored" / "source.tmp").touch()
        (self.repo / "source-new.txt").touch()
        self.assertCountEqual(core.file_page(str(self.repo), query="source")["files"], ["source.txt", "source-new.txt"])
        original_git = core.git

        def move_after_size(path, *args, **kwargs):
            result = original_git(path, *args, **kwargs)
            if args[:2] == ("cat-file", "-s"):
                self.git("update-ref", "refs/heads/snapshot", "HEAD")
            return result

        with patch.object(core, "git", side_effect=move_after_size):
            self.assertEqual(core.read_file(str(self.repo), "source.txt", "snapshot")["content"], "old")

    def test_preview_streams_large_assets_with_bounded_writes(self):
        asset = self.repo / "movie.mp4"
        with asset.open("wb") as stream:
            stream.truncate(12 * 1024 * 1024)
        handler = Mock()
        total, largest = 0, 0

        def write(chunk):
            nonlocal total, largest
            total += len(chunk)
            largest = max(largest, len(chunk))

        handler.wfile.write = write
        server.Handler._static(handler, str(self.repo), asset.name)
        handler.send_response.assert_called_once_with(200)
        self.assertEqual(total, asset.stat().st_size)
        self.assertLessEqual(largest, 65536)
        text = self.repo / "large.html"
        text.write_bytes(b"x" * 65535 + "说明".encode("gbk"))
        server.Handler._static(handler, str(self.repo), text.name)
        handler.send_header.assert_any_call("Content-Type", "text/html; charset=gbk")

    @unittest.skipUnless(sync_playwright and any(
        (Path(os.environ[key]) / "Microsoft/Edge/Application/msedge.exe").is_file()
        for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if key in os.environ
    ), "requires Edge and Playwright")
    def test_browser_pages_tree_and_source_and_locates_a_late_line(self):
        self.large_tree()
        app, url = server.start(0)
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page()
                page.set_default_timeout(10000)
                page.goto(url + "#" + self.project["id"] + ":source")
                page.locator("#src-ref").select_option("snapshot")
                expect(page.locator("#tree .tnode")).to_have_count(300)
                # A peer moves the branch after the first page rendered. The rest
                # of this view, including the source itself, uses the displayed revision.
                empty = self.git("mktree").decode()
                moved = self.git("commit-tree", empty, "-m", "moved").decode()
                self.git("update-ref", "refs/heads/snapshot", moved)
                page.locator("#file-next").click()
                expect(page.locator("#file-range")).to_contain_text("301–600")
                page.locator("#src-filter").fill("file-20016")
                row = page.locator("#tree .tnode")
                expect(row).to_have_count(1)
                row.click()
                expect(page.locator("#viewer tr")).to_have_count(500)
                page.locator("#viewer").get_by_text("下一页").click()
                expect(page.locator("#viewer tr .ln").first).to_have_text("501")
                page.evaluate("openFile('file-20016.txt', 100000)")
                expect(page.locator("#viewer tr.hl")).to_contain_text("last line")
                expect(page.locator("#viewer tr")).to_have_count(500)
                browser.close()
        finally:
            app.shutdown()
            app.server_close()
