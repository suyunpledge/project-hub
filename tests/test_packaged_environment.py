"""Native/portable parity and boundaries for the Windows distribution."""
import hashlib
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest

from hub import agent_profiles, core, environment, manage, status_native
from installer import runtimes


def test_external_cache_is_read_only_and_content_addressed(tmp_path):
    cache, shared = tmp_path / "cache", tmp_path / "external"
    shared.mkdir()
    release = {"url": "https://example.invalid/tool.zip", "sha256": hashlib.sha256(b"ok").hexdigest()}
    tool = shared / "tool.zip"
    tool.write_bytes(b"wrong")
    with pytest.raises(SystemExit):
        runtimes.fetch(release, cache, [shared], False)
    assert tool.read_bytes() == b"wrong"
    cache.mkdir()
    (cache / "tool.zip").write_bytes(b"ok")
    assert runtimes.fetch(release, cache, [shared], False).parent == cache
    tool.write_bytes(b"ok")
    assert runtimes.fetch(release, cache, [shared], False) == tool


def test_private_launcher_keeps_project_and_workflow_arguments(tmp_path):
    (tmp_path / "HubCli.exe").touch()
    with patch.object(core, "ROOT", tmp_path), patch.object(core, "INSTALLED", True):
        command = agent_profiles.WORKFLOW.command()
        assert core.worker_command("hub.search") == [sys.executable, "-E", "-s", "-S", "-B", "-m", "hub.search"]
        assert core.worker_command("hub.network_commit")[-2:] == ["-m", "hub.network_commit"]
    assert core.worker_command("hub.network_commit") == [sys.executable, "-m", "hub.network_commit"]
    assert command == [str(tmp_path / "HubCli.exe"), "--data", str(core.DATA_DIR.resolve()), "mcp", "--workflow"]
    assert agent_profiles.WORKFLOW.command()[0] == sys.executable


def test_native_scanner_optional_for_source_and_missing_dll(tmp_path):
    status_native.scanner.cache_clear()
    try:
        with patch.object(status_native, "LIBRARY", tmp_path / "missing.dll"):
            assert status_native.scanner() is None
            assert core._status_page(b" M file\0" * 10000, offset=9998, limit=15)[1] == 10000
            assert environment.report()["nativeStatus"] is False
    finally:
        status_native.scanner.cache_clear()


def test_ts_project_prefers_own_compiler(tmp_path):
    (tmp_path / "tsconfig.json").write_text("{}")
    with patch.object(shutil, "which", return_value="tsc"):
        assert core.detect(str(tmp_path))["check"] == "tsc --noEmit"
        local = tmp_path / "node_modules/.bin" / ("tsc.cmd" if core.WIN else "tsc")
        local.parent.mkdir(parents=True)
        local.touch()
        assert "node_modules/.bin/tsc" in core.detect(str(tmp_path))["check"].replace("\\", "/")
        (tmp_path / "package.json").write_text('{"scripts":{"typecheck":"test"}}')
        assert core.detect(str(tmp_path))["check"] == "npm run typecheck"


def test_overview_ignores_unicode_separators_inside_paths():
    lines = [b"# branch.oid (initial)", b"# branch.head main", b"# branch.upstream origin/main",
             b"# branch.ab +8 -4", "1 .M N... a b c d e src/\u2028name".encode(), b"? \"proj/a\\nb\""]
    for trailing in (b"\n", b""):
        row = {"path": "."}
        with patch.object(core, "_run_git", side_effect=[
            subprocess.CompletedProcess([], 0, stdout=b"\n".join(lines) + trailing),
            subprocess.CompletedProcess([], 0, stdout=b""),
        ]):
            manage._read_overview_status(row)
        assert (row["branch"], row["changes"], row["ahead"], row["behind"]) == ("main", 2, 8, 4)


@pytest.mark.skipif(os.name != "nt" or not shutil.which("gcc"), reason="Windows x64 native build")
def test_native_windows_equivalent_to_python_for_git_pages():
    # Run the DLL in a subprocess so Windows releases it before temp cleanup.
    with tempfile.TemporaryDirectory() as tmp:
        dll = Path(tmp) / "status.dll"
        runtimes.compile_native(core.ROOT / "installer/native/status.c", dll)
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(dll)], cwd=core.ROOT,
                              env={**os.environ, "PYTHONPATH": str(core.ROOT)}, capture_output=True, timeout=40)
        assert proc.returncode == 0, proc.stderr


def _exercise_pages(dll):
    rng = random.Random(8325)
    records = [b"?? a b\0", b" M file\nx\0", b"CC new\0prev\0", b" R xx\0yy\0", b"C  z\0\0",
               "R  改名文件\0旧名\0".encode(), b"!! \xff\0", b"X\0", b"\0", b"D  foobar\0"]
    header = b"## main...origin/main\0"
    scan = status_native.bind(dll)
    for tail in [b"R  last\0", b"C  file\0orig", b" M unterminated", b" M ok\0", b"", b"X"]:
        raw = header + b"".join(rng.choices(records, k=14000)) + tail
        items, total = core._status_page(raw, start=len(header))
        with patch.object(status_native, "scanner", return_value=scan):
            for offset in (0, 31, total - 2, total - 1, total, 10**38):
                for limit in (0, 1, 15, 200, 4096, 4097):
                    assert core._status_page(raw, start=len(header), offset=offset, limit=limit) == (
                        items[offset:offset + limit], total)


if __name__ == "__main__":
    _exercise_pages(sys.argv[1])
