"""Large historical boards remain editable JSONL across independent Hub processes."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from hub import board, core, push_review


class LargeBoardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(core, "DATA_DIR", self.root / "data"))
        self.project = {"id": "large", "path": str(self.root)}
        self.log = board.ensure(self.project)

    def test_legacy_git_history_is_indexed_once_with_exact_append(self):
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        def git(*args, data=None):
            return subprocess.check_output(["git", "-C", str(self.root), *args], input=data, env=env, timeout=60)
        git("init", "-qb", "main")
        records = []
        for i in range(3001):
            title = f"change {i}".encode()
            records.append(b"commit refs/heads/main\ncommitter QA <qa@example.invalid> 1000000000 +0000\n"
                           + f"data {len(title)}\n".encode() + title + b"\nM 100644 inline source.txt\n"
                           + f"data {len(title)}\n".encode() + title + b"\n")
        git("fast-import", "--quiet", data=b"".join(records))
        shas = git("log", "--reverse", "--format=%H").decode().splitlines()
        entries = [{"sha": sha, "goal": f"历史目标 {i}", "files": ["source.txt"]}
                   for i, sha in enumerate(shas[:-1])]
        history = b"\r\n".join(json.dumps(e, ensure_ascii=False).encode() for e in entries)
        self.assertGreater(len(history), board._INDEX_THRESHOLD)
        self.log.write_bytes(history)  # Older hand-edited board lacks a final newline.
        self.assertEqual(push_review.board_goal(self.project, shas[0]), {"boardGoal": "历史目标 0"})
        inode = self.log.stat().st_ino
        with patch.object(board.json, "loads", wraps=json.loads) as parse:
            note = board.record(self.project, shas[-1], "本次提交")
            self.assertTrue(note["recorded"])
            self.assertEqual(push_review.board_goal(self.project, shas[-1]), {"boardGoal": "本次提交"})
            self.assertEqual([e["sha"] for e in board.read(self.project)["entries"]], shas[-20:])
            self.assertLess(parse.call_count, 35)
        final = self.log.read_bytes()
        self.assertEqual(inode, self.log.stat().st_ino)
        self.assertEqual(final[:len(history) + 1], history + b"\n")
        self.assertEqual(json.loads(final[len(history) + 1:])["files"], ["source.txt"])
        self.assertTrue(board.record(self.project, shas[0], "duplicate")["recorded"])
        self.assertEqual(final, self.log.read_bytes())

    def test_external_edits_and_damaged_cache_preserve_jsonl(self):
        self.enterContext(patch.object(board, "_INDEX_THRESHOLD", 1))
        sha = "1" * 40
        self.log.write_text(json.dumps({"sha": sha, "goal": "old"}) + "\n", encoding="utf-8")
        self.assertEqual(board.find_entry(self.project, sha)["goal"], "old")
        fresh = self.log.with_suffix(".new")
        fresh.write_text("broken json\n" + json.dumps({"sha": sha, "goal": "edited"}) + "\n", encoding="utf-8")
        os.replace(fresh, self.log)
        damaged = self.log.read_bytes()
        self.log.with_suffix(".sqlite3").write_bytes(b"invalid index")
        self.assertEqual(push_review.board_goal(self.project, sha), {"boardGoal": "edited"})
        with self.assertRaises(core.HubError):
            board._append(self.project, {"sha": "2" * 40, "goal": "new"})
        self.assertEqual(self.log.read_bytes(), damaged)
        self.log.write_bytes(damaged.split(b"\n", 1)[1])
        self.assertTrue(board._append(self.project, {"sha": "2" * 40, "goal": "new"})["recorded"])
        self.assertEqual([r["goal"] for r in board.read(self.project)["entries"]], ["edited", "new"])

    def test_external_append_during_record_keeps_both_notes(self):
        self.enterContext(patch.object(board, "_INDEX_THRESHOLD", 1))
        self.log.write_bytes(b'{"sha":"first","goal":"keep"}\n')
        sha = "3" * 40
        open_file = Path.open
        @contextmanager
        def open_with_edit(path, *args, **kwargs):
            with open_file(path, *args, **kwargs) as stream:
                if path == self.log and args == ("a+b",):
                    write = stream.write
                    def append_at_same_time(data):
                        with open_file(path, "ab") as editor:
                            editor.write(b'{"sha":"external","goal":"added by editor"}\n')
                        return write(data)
                    with patch.object(stream, "write", side_effect=append_at_same_time):
                        yield stream
                else:
                    yield stream
        with patch.object(Path, "open", open_with_edit):
            note = board._append(self.project, {"sha": sha, "goal": "hub"})
        self.assertTrue(note["recorded"])
        self.assertEqual([row["sha"] for row in board.read(self.project)["entries"]], ["first", "external", sha])
        self.assertEqual(push_review.board_goal(self.project, "external"), {"boardGoal": "added by editor"})

    def test_process_exit_before_during_and_after_writing_one_note(self):
        self.enterContext(patch.object(board, "_INDEX_THRESHOLD", 1))
        self.log.write_bytes(b'{"sha":"initial","goal":"preserve"}\n')
        script = """
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from hub import board, core
project, entry = json.loads(sys.argv[1]), json.loads(sys.argv[2])
core.DATA_DIR = Path(sys.argv[3])
board._INDEX_THRESHOLD = 1
path = board.path_for(project)
original = Path.open
class KillWriter:
    def __init__(self, fp):
        self.fp = fp
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.fp.close()
    def __getattr__(self, name):
        return getattr(self.fp, name)
    def write(self, data):
        n = {"empty": 0, "partial": len(data) // 2, "full": len(data)}[sys.argv[4]]
        self.fp.write(data[:n])
        self.fp.flush()
        os.fsync(self.fp.fileno())
        os._exit(73)
def open_file(p, mode="r", *args, **kwargs):
    fp = original(p, mode, *args, **kwargs)
    return KillWriter(fp) if p == path and mode == "a+b" else fp
with patch.object(Path, "open", open_file):
    board._append(project, entry)
"""
        expected = ["initial"]
        for i, phase in enumerate(("empty", "partial", "full"), 1):
            with self.subTest(phase=phase):
                sha = str(i) * 40
                entry = {"sha": sha, "goal": "跨进程恢复", "files": ["源代码.py"]}
                proc = subprocess.run([sys.executable, "-c", script, json.dumps(self.project), json.dumps(entry),
                                       str(core.DATA_DIR), phase], cwd=core.ROOT, capture_output=True, timeout=30)
                self.assertEqual(proc.returncode, 73, proc.stderr)
                expected.append(sha)
                self.assertEqual(push_review.board_goal(self.project, sha), {"boardGoal": entry["goal"]})
                board._append(self.project, {**entry, "goal": "duplicate"})
                self.assertEqual([e["sha"] for e in board.read(self.project)["entries"]], expected)
                self.assertEqual(json.loads(self.log.read_bytes().splitlines()[-1]), entry)
