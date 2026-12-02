import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import core, manage, server


class RefreshTests(unittest.TestCase):
    def test_overview_isolates_failures_and_keeps_other_projects_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = {name: Path(tmp) / name for name in ("ok", "timeout", "nonrepo", "broken")}
            projects = []
            for name, path in paths.items():
                path.mkdir()
                projects.append({"id": name, "name": name, "path": str(path), "group": "default"})
            # An actual corrupt index, an ordinary non-Git folder, and a controlled timeout.
            for key in ("ok", "broken"):
                core.git(str(paths[key]), "init", "-qb", "main")
            (paths["broken"] / ".git/index").write_bytes(b"bad index")
            with self.assertRaisesRegex(core.HubError, "无法读取工作区状态"):
                core.git_info(str(paths["broken"]))
            core.git(str(paths["ok"]), "remote", "add", "release", "https://example.invalid/release")
            real = core._run_git

            def probe(path, *args, **kwargs):
                if path == str(paths["timeout"]):
                    raise subprocess.TimeoutExpired(args, kwargs["timeout"])
                return real(path, *args, **kwargs)

            with patch.object(core, "load_catalog", return_value={"projects": projects}), patch.object(core, "_run_git", probe):
                view = manage.overview()
                rows = {row["id"]: row for row in view["projects"]}
                self.assertIn("超时", rows["timeout"]["statusError"])
                self.assertIn("状态", rows["broken"]["statusError"])
                self.assertEqual((view["summary"]["unavailable"], view["summary"]["notGit"], view["summary"]["noRemote"]), (2, 1, 0))
                self.assertEqual(rows["ok"]["remote"], "https://example.invalid/release")
                core.git(str(paths["ok"]), "remote", "add", "origin", "https://example.invalid/primary")
                self.assertEqual(manage._quick_status(rows["ok"])["remote"], "https://example.invalid/primary")

    def test_catalog_is_independent_and_observes_another_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            with patch.object(core, "DATA_DIR", data), patch.object(core, "REGISTRY_FILE", data / "hub.json"):
                self.assertEqual(core.load_catalog()["projects"], [])
                p = core.add_project(str(root))
                with core.transaction() as reg:
                    reg["pushPreviewHistory"] = {p["id"]: [{"previewId": "archived"}]}
                with patch.object(core, "load_registry", wraps=core.load_registry) as load:
                    row = server.api_get("/api/registry", {})["projects"][0]
                    self.assertTrue(row["exists"])
                    row["name"] = "modified in caller"
                    self.assertNotIn("exists", core.find_project(p["id"]))
                    self.assertEqual(core.find_project(p["id"])["name"], p["name"])
                    self.assertNotIn("pushPreviewHistory", core.load_catalog())
                    self.assertEqual(load.call_count, 1)
                subprocess.run([sys.executable, str(core.ROOT / "hub.py"), "--data", str(data), "set",
                                p["id"], "description", "updated externally"], check=True, capture_output=True)
                self.assertEqual(core.find_project(p["id"])["description"], "updated externally")
                self.assertEqual(core.load_registry()["pushPreviewHistory"][p["id"]][0]["previewId"], "archived")

    def test_live_status_rename_tracking_detached_and_unborn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            with patch.dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull):
                def git(*args):
                    return core.git(str(root), *args).strip()

                git("init", "-qb", "main")
                git("config", "user.name", "QA")
                git("config", "user.email", "qa@example.invalid")
                git("config", "core.abbrev", "12")
                unborn = core.git_info(str(root))
                self.assertEqual((unborn["branch"], unborn["head"]), ("main", ""))
                (root / "old.txt").write_text("base")
                git("add", ".")
                git("commit", "-qm", "base")
                git("switch", "-qc", "upstream")
                git("commit", "--allow-empty", "-qm", "other")
                git("switch", "-q", "main")
                git("branch", "--set-upstream-to=upstream")
                git("commit", "--allow-empty", "-qm", "local")
                git("tag", "main")  # Ambiguous short ref, but branch must still be named main.
                git("mv", "old.txt", "新 文件.txt")
                head = git("rev-parse", "--short", "HEAD")
                with patch("subprocess.run", wraps=subprocess.run) as runs:
                    info = core.git_info(str(root))
                    self.assertEqual(runs.call_count, 3)
                self.assertEqual((info["branch"], info["head"], info["ahead"], info["behind"]),
                                 ("main", head, 1, 1))
                self.assertEqual([(row["path"], row["orig"]) for row in info["changes"]], [("新 文件.txt", "old.txt")])
                git("switch", "--detach", "-q", head)
                detached = core.git_info(str(root))
                self.assertEqual((detached["branch"], detached["head"], detached["ahead"], detached["behind"]),
                                 ("(detached)", head, 0, 0))
