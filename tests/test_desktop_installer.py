"""Desktop deep links and per-user installation in an isolated program directory."""
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from hub import desktop


class DesktopLinkTests(unittest.TestCase):
    def test_review_link_reuses_active_instance_on_fallback_port(self):
        with patch.object(desktop.core, "active_hub_url", return_value="http://127.0.0.1:43811/"), \
                patch.object(desktop.server, "start") as start, patch.object(desktop, "open_window") as window:
            desktop.main(8790, "#demo:push:review-id")
        start.assert_not_called()
        window.assert_called_once_with("http://127.0.0.1:43811/#demo:push:review-id")


@unittest.skipUnless(os.name == "nt", "Windows setup uses the .NET Framework compiler")
class InstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from installer import build
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        root = Path(cls.temp.name)
        cls.setup = root / "Setup.exe"
        archive = root / "payload.zip"
        with zipfile.ZipFile(archive, "w") as payload:
            for name in ["app/hub.py", "app/HubCli.exe", "runtime/python.exe", "runtime/pythonw.exe",
                         "runtime/git/cmd/git.exe", "runtime/git/usr/bin/sh.exe", "runtime/node/node.exe",
                         "runtime/node/npm.cmd", "runtime/typescript/bin/tsc.cmd", "runtime/typescript/lib/tsc.js",
                         "runtime/versions.json", "ProjectHub.exe", "hub.cmd", "Uninstall.exe"]:
                payload.writestr(name, "new")
        # Exercise the same cancellation and install path the WinForms worker calls.
        runner = root / "CancelSetup.cs"
        runner.write_text('''
using System;
using System.Threading;
static class CancelSetup {
    static int Main(string[] args) {
        var source = new CancellationTokenSource();
        try {
            Setup.Install(args[0], false, false, false, (pct, msg) => {
                if (pct >= 8) source.Cancel();
            }, false, source.Token);
        } catch (OperationCanceledException) { return 0; }
        return 1;
    }
}''', encoding="utf-8")
        cls.cancel = root / "Cancel.exe"
        args = [build.csc(), "/nologo", "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll",
                "/r:System.IO.Compression.dll", "/r:System.IO.Compression.FileSystem.dll",
                f"/resource:{archive},payload.zip"]
        sources = [str(build.HERE / "Setup.cs"), str(build.HERE / "RuntimeHost.cs")]
        subprocess.run(args + [f"/out:{cls.setup}", *sources], check=True)
        subprocess.run(args + [f"/out:{cls.cancel}", "/main:CancelSetup", *sources, str(runner)], check=True)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=self.temp.name)
        self.addCleanup(temp.cleanup)
        self.dest = Path(temp.name) / "程序 目录"

    def setup_command(self, *extra):
        return subprocess.run([str(self.setup), "/S", f"/D={self.dest}", "/NOPATH", "/NOSHORTCUTS", "/NOREG", *extra],
                              capture_output=True, timeout=20)

    def test_install_update_rollback_cancel_and_uninstall(self):
        self.setup_command().check_returncode()
        script = self.dest / "app/hub.py"
        script.write_text("old")
        note = self.dest / "personal-note.txt"
        note.write_text("keep")
        subprocess.run([str(self.cancel), str(self.dest)], check=True, timeout=20)
        self.assertEqual(script.read_text(), "old")
        with (self.dest / "ProjectHub.exe").open("rb"):
            self.assertNotEqual(self.setup_command().returncode, 0)
            self.assertNotEqual(self.setup_command("/uninstall").returncode, 0)
        self.assertEqual(script.read_text(), "old")
        self.setup_command().check_returncode()
        self.assertEqual(script.read_text(), "new")
        self.setup_command("/uninstall").check_returncode()
        self.assertEqual(list(self.dest.iterdir()), [note])
        self.assertEqual(note.read_text(), "keep")

    def test_nonempty_unrelated_target_is_preserved(self):
        self.dest.mkdir()
        note = self.dest / "keep.txt"
        note.write_text("keep")
        self.assertNotEqual(self.setup_command().returncode, 0)
        self.assertNotEqual(self.setup_command("/uninstall").returncode, 0)
        self.assertEqual(list(self.dest.iterdir()), [note])
