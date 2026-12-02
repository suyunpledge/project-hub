import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import core, server


class ScaleRuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = {"id": "scale", "path": temp.name, "run": f'"{sys.executable}" build.py'}

    def start(self, source):
        (self.root / "build.py").write_text(source, encoding="utf-8")
        run = core.Run(self.project, self.project["run"])
        self.addCleanup(run.stop)
        return run

    def test_error_survives_warning_flood_and_desktop_poll_is_bounded(self):
        run = self.start("print('first.c:9:1: error: missing symbol')\n"
                         "for i in range(24000): print(f'src/a.cs({i+1},3): warning W000: harmless')\n"
                         "print('last.c:7:1: error: after flood')\n")
        self.assertTrue(run.finished.wait(20))
        with patch.object(server, "_project", return_value=self.project), patch.dict(server.RUNS, scale=run):
            query = {"id": [run.id], "from": ["0"], "tail": ["500"]}
            endpoint = "/api/projects/scale/run"
            result = server.api_get(endpoint, query)
            self.assertEqual((result["code"], result["state"], result["next"]), (0, "failed", 24002))
            self.assertEqual((result["from"], len(result["lines"])), (23502, 500))
            self.assertLessEqual(len(result["problems"]), core._LogDiagnostics.LIMIT)
            self.assertEqual(result["omittedProblems"], 24002 - len(result["problems"]))
            self.assertEqual([p["file"] for p in result["problems"] if p["severity"] == "error"],
                             ["first.c", "last.c"])
            query.update({"from": [str(result["next"])], "problemsVersion": [str(result["problemsVersion"])]})
            unchanged = server.api_get(endpoint, query)
            self.assertEqual(unchanged["lines"], [])
            self.assertNotIn("problems", unchanged)
            self.assertLess(len(json.dumps(unchanged)), 1024)
            query["id"] = ["previous-run"]
            self.assertEqual(server.api_get(endpoint, query)["problems"], result["problems"])

    def test_long_unterminated_output_is_visible_while_process_is_waiting(self):
        run = self.start("import time\nfrom pathlib import Path\n"
                         "print('x'*100000, end='', flush=True)\n"
                         "while not Path('resume').exists(): time.sleep(0.02)\n"
                         "print()\nprint('done')\n")
        deadline = time.monotonic() + 6
        while not run.output()["lines"] and time.monotonic() < deadline:
            time.sleep(0.02)
        initial = run.output()
        self.assertTrue(initial["running"])
        self.assertEqual(initial["next"], 1)
        self.assertIn("已截断", initial["lines"][0]["t"])
        (self.root / "resume").touch()
        self.assertTrue(run.finished.wait(8))
        self.assertEqual(run.output(1)["lines"], [{"t": "done", "err": False}])

    def test_full_check_and_watcher_cover_files_beyond_the_browser_limit(self):
        for i in range(12):
            (self.root / f"a{i}.txt").touch()
        (self.root / "y.json").write_text(json.dumps("generated" * 512), encoding="utf-8")
        (self.root / "z.json").write_text('{"invalid": }', encoding="utf-8")
        with patch.object(core, "MAX_FILES", 4), patch.object(core, "MAX_READ", 256):
            self.assertNotIn("z.json", core.list_files(str(self.root)))
            full = core.full_check(self.project, with_command=False)
            self.assertIs(full["ok"], False)
            self.assertEqual([p["file"] for p in full["problems"]], ["z.json"])
            self.assertEqual(full["files"], 1)
            self.assertIn("跳过 1", full["note"])
            watcher = core.Watcher(self.project)
            self.addCleanup(watcher.stop)
            deadline = time.monotonic() + 8
            while not watcher.snapshot()["version"] and time.monotonic() < deadline:
                time.sleep(0.03)
            current = watcher.snapshot()
            self.assertEqual((current["state"], current["files"], current["skipped"]), ("watching", 1, 1))
            self.assertEqual(current["problems"][0]["file"], "z.json")
            self.assertNotIn("problems", watcher.snapshot(current["version"]))

    def test_ruff_batches_bound_windows_argument_length_for_long_filenames(self):
        files = [f"目录/{'long name ' * 18}{i}.py" for i in range(505)]
        chunks = list(core._ruff_batches(files))
        self.assertEqual([name for chunk in chunks for name in chunk], files)
        self.assertGreater(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(sum(len(subprocess.list2cmdline([name]).encode("utf-16-le")) // 2 + 1
                                     for name in chunk), 24000)
