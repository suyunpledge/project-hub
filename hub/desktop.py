"""Project Hub as a desktop app.

Starts the local server in-process and shows the UI in its own window:

1. pywebview, if installed (``pip install pywebview``) — native WebView2 window;
2. otherwise Microsoft Edge / Chrome in ``--app`` mode with a dedicated profile — a standalone
   window without tabs or address bar, whose lifetime is tied to this process;
3. otherwise the default browser.

Closing the window stops the server and any processes started from the Run tab.
If an instance is already running, a second launch just opens another window onto it.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from . import core, server

ICON = Path(__file__).parent / "static" / "icon.ico"


def _find_browser() -> str | None:
    candidates = [
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
    ]
    for c in candidates:
        p = os.path.expandvars(c)
        if os.path.isfile(p):
            return p
    return shutil.which("msedge") or shutil.which("chrome") or shutil.which("chromium")


def _enable_win_dpi_and_dark() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def open_window(url: str) -> None:
    """Show ``url`` in an app window and block until it is closed."""
    _enable_win_dpi_and_dark()
    try:
        import webview  # type: ignore
    except ImportError:
        webview = None
    if webview:
        webview.create_window("Project Hub · 本机项目仓库", url, width=1480, height=920, min_size=(1020, 640),
                              background_color="#050814", text_select=True)
        webview.start()
        return
    browser = _find_browser()
    if browser:
        profile = core.DATA_DIR / "desktop-profile"
        profile.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([
            browser, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1480,920",
            "--no-first-run", "--no-default-browser-check",
            "--disable-features=Translate,msEdgeSidebarV2,msHubApps,EdgeCollections",
            "--disable-sync", "--disable-extensions",
        ])
        proc.wait()
        return
    import webbrowser
    webbrowser.open(url)
    print("没有找到 Edge/Chrome，已用默认浏览器打开；关闭此窗口（Ctrl+C）退出。", flush=True)
    threading.Event().wait()


def _log_to_file() -> None:
    # Under pythonw there is no console: keep a log for troubleshooting.
    if sys.stdout is None or sys.stderr is None:
        core.DATA_DIR.mkdir(parents=True, exist_ok=True)
        fh = open(core.DATA_DIR / "desktop.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = fh


def _with_fragment(url: str, fragment: str) -> str:
    frag = (fragment or "").strip()
    if not frag:
        return url
    return url.rstrip("/") + "/#" + frag.lstrip("#")


def main(port: int = 8790, fragment: str = "") -> None:
    _log_to_file()
    url = core.active_hub_url()
    if url:  # already running: just open another window onto it
        open_window(_with_fragment(url, fragment))
        return
    try:
        httpd, url = server.start(port)
    except OSError:  # port taken by something else
        httpd, url = server.start(0)
    server.write_endpoint(url)
    print(f"Project Hub desktop: {url}", flush=True)
    try:
        open_window(_with_fragment(url, fragment))
    finally:
        server.clear_endpoint(url)
        httpd.shutdown()
        httpd.server_close()
        server.shutdown()


def install_shortcuts() -> list[str]:
    """Create Desktop and Start-menu shortcuts (Windows) that launch the app without a console."""
    if os.name != "nt":
        raise core.HubError("快捷方式目前只支持 Windows")
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pyw if pyw.exists() else sys.executable)
    script = str(core.ROOT / "hub.py")
    args = f'"{script}" desktop'
    if core.INSTALLED and (core.ROOT.parent / "ProjectHub.exe").is_file():
        exe = str(core.ROOT.parent / "ProjectHub.exe")
        args = ""
    made = []
    ps_lines = []
    for folder in ("Desktop", "Programs"):
        ps_lines.append(
            f"$d=[Environment]::GetFolderPath('{folder}');"
            f"$p=Join-Path $d 'Project Hub.lnk';"
            "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($p);"
            "$s.TargetPath=$env:HUB_LINK_TARGET;$s.Arguments=[string]$env:HUB_LINK_ARGS;"
            "$s.WorkingDirectory=$env:HUB_LINK_ROOT;$s.IconLocation=$env:HUB_LINK_ICON;"
            "$s.Description='本机项目仓库';$s.Save();Write-Output $p"
        )
    for line in ps_lines:
        env = {**os.environ, "HUB_LINK_TARGET": exe, "HUB_LINK_ARGS": args,
               "HUB_LINK_ROOT": str(core.ROOT), "HUB_LINK_ICON": str(ICON) + ",0"}
        r = subprocess.run(["powershell", "-NoProfile", "-Command", line], env=env, capture_output=True)
        if r.returncode:
            raise core.HubError(r.stderr.decode("utf-8", "replace") or r.stdout.decode("gbk", "replace"))
        made.append(r.stdout.decode("utf-8", "replace").strip() or r.stdout.decode("gbk", "replace").strip())
    return made
