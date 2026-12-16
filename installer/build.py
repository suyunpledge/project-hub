"""Build dist/ProjectHub-Setup-<version>.exe — a self-contained Windows installer.

    python installer/build.py --runtime-cache <another project's downloads>
    python installer/build.py --download  # download missing archives, verify every digest

The C# launchers and setup use .NET Framework. Only the build host needs a C compiler.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

if __package__:
    from . import runtimes
else:
    import runtimes

# CI consoles (GitHub Actions on Windows) default to cp1252, which cannot print Chinese.
for _stream in (sys.stdout, sys.stderr):
    if _stream and hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CACHE = HERE / "cache"
BUILD = HERE / "build"
DIST = ROOT / "dist"

APP_FILES = ["hub.py", "README.md", "AGENTS.md", "LICENSE"]


def version() -> str:
    text = (ROOT / "hub" / "__init__.py").read_text("utf-8")
    return re.search(r'__version__\s*=\s*"([^"]+)"', text)[1]


def csc() -> str:
    windir = os.environ.get("WINDIR", r"C:\Windows")
    for fw in ("Framework64", "Framework"):
        p = Path(windir) / "Microsoft.NET" / fw / "v4.0.30319" / "csc.exe"
        if p.exists():
            return str(p)
    sys.exit("找不到 .NET Framework 4 的 csc.exe（Windows 10/11 自带）")


def verify_signature(exe: Path, publisher: str) -> None:
    """Check the publisher of each pinned Windows runtime before executing it."""
    ps = ("$s=Get-AuthenticodeSignature -LiteralPath $env:HUB_SIGNATURE_FILE;"
          "Write-Output ($s.Status.ToString()+'|'+$s.SignerCertificate.Subject)")
    # Prefer PowerShell 7. Windows PowerShell started from pwsh (GitHub Actions) inherits pwsh's
    # PSModulePath and then cannot load its own Microsoft.PowerShell.Security module — clear it.
    shell = shutil.which("pwsh") or "powershell"
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    env["HUB_SIGNATURE_FILE"] = str(exe)
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", env=env)
    out = r.stdout.strip()
    status, _, subject = out.partition("|")
    if not status:
        sys.exit(f"{exe.name} 签名检查无法执行（{shell}）：{r.stderr.strip()[-800:] or '无输出'}")
    if status != "Valid" or subject.split(",")[0] != "CN=" + publisher:
        sys.exit(f"{exe.name} 签名无效：{out}")
    print(f"签名有效：{subject.split(',')[0]}")


def stage_app(dest: Path) -> None:
    shutil.copytree(ROOT / "hub", dest / "hub",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.dll"))
    for name in APP_FILES:
        if (ROOT / name).exists():
            shutil.copy2(ROOT / name, dest / name)


def compile_cs(source: Path, out: Path, *, target: str, icon: Path, resources=(), define=None) -> None:
    args = [csc(), "/nologo", "/platform:x64", "/optimize+", f"/target:{target}", f"/out:{out}", f"/win32icon:{icon}",
            "/r:System.dll", "/r:System.Drawing.dll", "/r:System.Windows.Forms.dll",
            "/r:System.IO.Compression.dll", "/r:System.IO.Compression.FileSystem.dll"]
    args += [f"/resource:{path},{name}" for path, name in resources]
    if define:
        args.append("/define:" + define)
    args.extend([str(source), str(HERE / "RuntimeHost.cs")])
    r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        sys.exit(f"编译 {source.name} 失败：\n{r.stdout}\n{r.stderr}")


def zip_dir(src: Path, out: Path) -> None:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(src.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(src).as_posix())


def smoke_test(payload, native):
    command = payload / "app" / "HubCli.exe"
    env = {**os.environ, "PROJECT_HUB_RUNTIME": "bundled", "PROJECT_HUB_NATIVE": "1",
           "PROJECT_HUB_DATA": str(payload.parent / "test-data"),
           "PATH": os.pathsep.join([os.environ["SystemRoot"], os.path.join(os.environ["SystemRoot"], "System32")])}
    for option in (["--help"], ["environment", "--json"]):
        r = subprocess.run([command, *option], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=45, env=env)
        if r.returncode or r.stderr:
            sys.exit(f"打包后的程序自检失败：\n{r.stdout}\n{r.stderr}")
        if option[0] == "--help":
            if any(cmd not in r.stdout for cmd in ("mcp", "push-review", "sync")):
                sys.exit("安装负载缺少必要命令。")
        else:
            report = json.loads(r.stdout)
            for name, release in runtimes.RELEASES.items():
                item = report["tools"][name]
                if item["source"] != "bundled" or item["version"] != release["version"]:
                    sys.exit(f"内置 {name} 自检失败：{item}")
            if report["nativeStatus"] != native:
                sys.exit("状态分页模块自检失败。")
            print("离线自检通过", {k: t["version"] for k, t in report["tools"].items() if t["source"] == "bundled"})


def assemble(work: Path, archives, native: bool) -> Path:
    ver = version()
    icon = ROOT / "hub" / "static" / "icon.ico"
    payload = work / "payload"
    runtime = payload / "runtime"
    app = payload / "app"
    runtimes.stage(archives, runtime)
    verify_signature(runtime / "python.exe", "Python Software Foundation")
    verify_signature(runtime / "git/cmd/git.exe", "Johannes Schindelin")
    verify_signature(runtime / "node/node.exe", "OpenJS Foundation")
    stage_app(app)
    (app / ".installed").write_text(ver, encoding="ascii")
    if native:
        runtimes.compile_native(HERE / "native/status.c", app / "hub/status-win-x64.dll")
    (payload / "hub.cmd").write_bytes(b'@echo off\r\n"%~dp0app\\HubCli.exe" %*\r\n@exit /b %errorlevel%\r\n')
    compile_cs(HERE / "Launcher.cs", app / "HubCli.exe", target="exe", define="HUB_CLI", icon=icon)
    compile_cs(HERE / "Launcher.cs", payload / "ProjectHub.exe", target="winexe", icon=icon)
    setup_src = work / "Setup.cs"
    setup_src.write_text(re.sub(r'Version = "[^"]+"', f'Version = "{ver}"',
                                (HERE / "Setup.cs").read_text("utf-8")), "utf-8")
    # A standalone uninstaller avoids keeping another copy of the entire payload.
    compile_cs(setup_src, payload / "Uninstall.exe", target="winexe", define="UNINSTALL", icon=icon)
    smoke_test(payload, native)
    archive = work / "payload.zip"
    zip_dir(payload, archive)
    out = work / f"ProjectHub-Setup-{ver}.exe"
    compile_cs(setup_src, out, target="winexe", icon=icon,
               resources=[(archive, "payload.zip"), (ROOT / "hub/static/icon.png", "logo.png")])
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--download", action="store_true", help="从清单的官方地址下载缺失的运行时")
    ap.add_argument("--runtime-cache", type=Path, action="append", default=[], help="只读复用其他工程的下载缓存，可重复")
    ap.add_argument("--no-native", action="store_true", help="不编译可选的 Git 状态分页加速模块")
    a = ap.parse_args()
    shared = [*a.runtime_cache, *(Path(x) for x in os.environ.get("PROJECT_HUB_RUNTIME_CACHE", "").split(os.pathsep) if x)]
    archives = {k: runtimes.fetch(v, CACHE, shared, a.download) for k, v in runtimes.RELEASES.items()}
    BUILD.mkdir(parents=True, exist_ok=True)
    DIST.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BUILD) as tmp:
        artifact = assemble(Path(tmp), archives, not a.no_native)
        digest = runtimes.sha256(artifact)
        out = DIST / artifact.name
        artifact.replace(out)
        (DIST / f"{out.name}.sha256").write_bytes(f"{digest}  {out.name}\n".encode())
    print(f"完成：{out}  ({out.stat().st_size / 1048576:.1f} MiB)\nSHA-256 {digest}")


def _fail(message: str) -> None:
    """Report a build failure; on GitHub Actions also as an annotation (readable without the logs)."""
    print(message, file=sys.stderr)
    if os.environ.get("GITHUB_ACTIONS"):
        text = message.replace("%", "%25").replace(chr(13), "%0D").replace(chr(10), "%0A")
        print(f"::error title=installer build::{text}", flush=True)
    raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0):
            _fail(str(e.code))
        raise
    except Exception:
        import traceback
        _fail(traceback.format_exc()[-3000:])
