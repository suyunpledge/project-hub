import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import core, search


class SourceSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = []
        for name in ("plain", "git"):
            folder = self.root / name
            folder.mkdir()
            self.projects.append({"id": name, "name": name, "path": str(folder)})
            (folder / ".github").mkdir()
            (folder / ".github/check.py").write_text("前缀 RUN42\n", encoding="utf-8-sig")
            (folder / "中文.md").write_text("前缀 RUN24\r\n第二行 run\n", encoding="gbk")
            (folder / "wide.md").write_text("前缀 RUN12\r\n前缀运行\n", encoding="utf-16")
            (folder / "plain.txt").write_text("runner\nrun_app\n中run\n RUN \n", encoding="utf-8")
            (folder / "image.bin").write_bytes(b"\x00PNG\nRUN77")
        subprocess.run(["git", "init", "-q", str(self.root / "git")], check=True)
        (self.root / "git/.gitignore").write_text("ignored.py\n")
        (self.root / "git/ignored.py").write_text("RUN33\n")
        self.registry = {"projects": self.projects, "groups": []}

    def grep(self, pattern, **kwargs):
        with patch.object(core, "load_catalog", return_value=self.registry):
            return search.grep(pattern, kwargs.pop("projects", ["id:git", "plain", "id:plain"]), **kwargs)

    def test_encodings_globs_and_character_columns(self):
        got = self.grep(r"run\d+", regex=True, globs=["*.py", "*.md"])
        self.assertEqual((got["projects"], got["matched"], got["total"]), (2, 2, 6), got)
        for result in got["results"]:
            self.assertEqual(sorted((h["file"], h["line"], h["col"]) for h in result["hits"]),
                             [(".github/check.py", 1, 4), ("wide.md", 1, 4), ("中文.md", 1, 4)])
            self.assertFalse(result["truncated"])
        for pattern, col in [("前缀", 1), ("RUN12", 4), ("RUN24", 4), ("run42", 4)]:
            got = self.grep(pattern)
            self.assertEqual(got["matched"], 2, got)
            self.assertTrue(all(h["col"] == col for r in got["results"] for h in r["hits"]))
        got = self.grep("RUN", globs=["**/*.md"])
        self.assertEqual(got["total"], 6, got)
        legacy = self.grep(r"run[[:digit:]]+", regex=True)
        self.assertEqual(legacy["total"], 6, legacy)

    def test_directory_globs_include_zero_and_multiple_levels(self):
        files = {"root.py", "src/app.py", "src/lib/nested.py", "src/lib/more/deep.py", "other/app.py"}
        for p in self.projects:
            for rel in files:
                path = Path(p["path"]) / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("glob probe")
        src_files = {f for f in files if f.startswith("src/")}
        for glob, expected in (("*.py", files), ("**/*.py", files), (r"src\**\*.py", src_files),
                               ("src/*.py", {"src/app.py"})):
            with self.subTest(glob=glob):
                got = self.grep("glob probe", globs=[glob])
                self.assertEqual(got["matched"], 2, got)
                for result in got["results"]:
                    self.assertEqual({h["file"] for h in result["hits"]}, expected)

    def test_word_matching_and_truthful_limit(self):
        for pattern, regex in (("run", False), ("(?i)run|missing", True)):
            got = self.grep(pattern, regex=regex, whole_word=True, globs=["*.txt"], max_hits=1)
            self.assertEqual(got["total"], 2, got)
            for r in got["results"]:
                self.assertEqual((r["hits"][0]["line"], r["hits"][0]["col"], r["truncated"]), (4, 2, False))
        got = self.grep("run", globs=["*.txt"], max_hits=1)
        self.assertTrue(all(r["truncated"] for r in got["results"]))
        self.assertEqual(self.grep("run", ignore_case=False, whole_word=True, globs=["*.txt"])["total"], 0)

    def test_non_git_large_file_and_match_beyond_excerpt(self):
        path = self.root / "plain/long.txt"
        with path.open("wb") as f:
            f.write(b"prefix\n" * (core.MAX_READ // 7 + 1))
            f.write(b" " * 720 + b"deep-match\n")
        with patch.object(core, "MAX_FILES", 1):
            got = self.grep("deep-match", projects=["plain"])
        hit = got["results"][0]["hits"][0]
        self.assertEqual((hit["file"], hit["col"]), ("long.txt", 721))
        self.assertIn("deep-match", hit["text"])

    def test_regex_timeout_is_reported_per_project(self):
        with patch.object(search, "SEARCH_TIMEOUT", 0.05):
            (self.root / "plain/slow.txt").write_text("a" * 200 + "!")
            got = self.grep(r"^(a+)+$", projects=["plain"], globs=["slow.txt"], regex=True)
        self.assertIn("超时", got["results"][0]["error"])
        self.assertEqual(self.grep("run42")["total"], 2)

    def test_plain_folder_without_git(self):
        with patch.object(subprocess, "run", side_effect=FileNotFoundError):
            got = self.grep("run42", projects=["plain"])
        self.assertEqual(got["total"], 1)
