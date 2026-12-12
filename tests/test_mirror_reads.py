"""The batch is read-only, bounded and local to one verification pass."""
import tempfile
import threading
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from hub import core, push_review, remote_state


class MirrorReadTests(unittest.TestCase):
    def test_order_duplicates_deadline_and_environment_isolation(self):
        calls = Counter()
        lock = threading.Lock()
        barrier = threading.Barrier(3, timeout=5)
        head, base = "a" * 40, "b" * 40
        urls = ["one", "two", "one", "offline"]
        ctx = {"sha": head, "target": "release", "pushUrls": urls}
        deadline = time.monotonic() + 15

        def observe(path, url, ref, *, timeout):
            env, limit = core.git_read_settings()
            self.assertEqual(env.get("TEST_CONTEXT"), "first")
            self.assertEqual(limit, deadline)
            self.assertEqual(ref, "refs/heads/release")
            self.assertTrue(0 < timeout <= 15)
            with lock:
                calls[url] += 1
            barrier.wait()
            if url == "offline":
                raise OSError("offline")
            return (head if url == "two" else base), None

        with patch.object(remote_state, "read_tip", side_effect=observe), \
                core.git_environment({"TEST_CONTEXT": "first"}, deadline=deadline):
            rows = core._read_destinations(".", urls, ctx, [base] * 4)
        self.assertEqual(calls, {"one": 1, "two": 1, "offline": 1})
        self.assertEqual([r["url"] for r in rows], urls)
        self.assertEqual([r["status"] for r in rows], ["pending", "changed", "pending", "unknown"])
        self.assertIsNot(rows[0], rows[2])

        def reread(*args, **kwargs):
            self.assertNotIn("TEST_CONTEXT", core.git_read_settings()[0])
            return head, None

        with patch.object(remote_state, "read_tip", side_effect=reread) as read:
            rows = core._read_destinations(".", urls, ctx, [base] * 4, recovering=True)
            self.assertEqual(read.call_count, 3)
            self.assertEqual([r["status"] for r in rows], ["at_target"] * 4)

    def test_two_requests_share_bound_and_do_not_consume_late_results(self):
        release, occupied = threading.Event(), threading.Event()
        active, peak = 0, 0
        lock = threading.Lock()

        def paused(*args, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(active, peak)
                if active == 4:
                    occupied.set()
            release.wait(10)
            with lock:
                active -= 1
            return "a" * 40, None

        with patch.object(remote_state, "read_tip", side_effect=paused), ThreadPoolExecutor(1) as pool:
            task = pool.submit(remote_state.read_tips, ".", list("ABCD"), "refs/heads/main", timeout=10)
            try:
                self.assertTrue(occupied.wait(5))
                late = remote_state.read_tips(".", ["E", "F"], "refs/heads/main", timeout=0.05)
            finally:
                release.set()
            self.assertTrue(all(tip and not error for tip, error in task.result(timeout=5).values()))
        self.assertEqual(peak, 4)
        self.assertEqual(list(late), ["E", "F"])
        self.assertTrue(all(not tip and "超时" in error for tip, error in late.values()))

    def test_wait_uses_exact_preview_even_with_newer_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            with patch.object(core, "DATA_DIR", data), patch.object(core, "REGISTRY_FILE", data / "hub.json"):
                project = {"id": "example", "path": tmp}
                with core.transaction() as reg:
                    reg["projects"] = [project]
                    for index, branch in enumerate(("main", "release")):
                        core._store_preview(reg, project["id"], branch, {
                            "project": project["id"], "previewId": f"token{index}", "branch": branch,
                            "target": branch, "remote": "origin", "sha": "a" * 40, "createdAt": time.time() + index,
                            "pushUrls": ["A"], "tips": [None],
                        })
                with patch.object(core, "load_registry", wraps=core.load_registry) as load, \
                        patch.object(push_review, "_read_once", wraps=push_review._read_once) as read:
                    current = push_review.read(project, "token0", status_only=True, wait_seconds=0.05)
                    self.assertEqual((current["branch"], current["status"]), ("main", "pending"))
                    self.assertEqual(read.call_count, 1)
                    self.assertEqual(core.active_preview_summary("example")["previewId"], "token1")
                    saved = core.active_preview_snapshot("example", "token0")
                    saved["tips"][0] = "mutated"
                    self.assertEqual(core.active_preview_snapshot("example", "token0")["tips"], [None])
                    self.assertEqual(load.call_count, 1)
                with core.transaction() as reg:
                    preview = reg["pushPreviews"]["example"]["main"]
                    core._record_preview(reg, {**preview, "reviewNote": "check again"}, "declined")
                    core._delete_preview(reg, "example", "main")
                closed = push_review.read(project, "token0", status_only=True)
                self.assertEqual((closed["status"], closed["reviewNote"]), ("declined", "check again"))
                self.assertEqual(push_review.read(project, "token1", status_only=True)["status"], "pending")
