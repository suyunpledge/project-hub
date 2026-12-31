"""Exercise the final Windows installer in an isolated, disposable user directory.

python installer/verify.py dist/ProjectHub-Setup-<version>.exe
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Timer


def require(ok, detail):
    if not ok:
        raise RuntimeError(str(detail)[:1200])


def verify(setup, tmp):
    app = tmp / "Project Hub 离线版"
    cli = app / "app" / "HubCli.exe"
    repo = tmp / "示例 工程"
    data = tmp / "registry"
    repo.mkdir()
    env = {**os.environ, "PROJECT_HUB_DATA": str(data), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "npm_config_offline": "true",
           "npm_config_cache": str(tmp / "npm-cache"), "npm_config_update_notifier": "false"}
    for name in ("PROJECT_HUB_RUNTIME", "PROJECT_HUB_NATIVE", "PROJECT_HUB_HOSTED", "NODE_OPTIONS", "PYTHONHOME", "PYTHONPATH",
                 "GIT_WORK_TREE", "GIT_DIR", "GIT_INDEX_FILE", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                 "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        env.pop(name, None)
    # Ignore machine registrations as well as PATH, but still exercise the
    # normal missing-tool selection rather than forcing packaged executables.
    windows = Path(os.environ["SystemRoot"])
    offline = {**env, "PATH": os.pathsep.join(map(str, [windows / "System32", windows])),
               "PROJECT_HUB_RUNTIME": "path"}
    switches = ["/S", "/D=" + str(app), "/NOPATH", "/NOSHORTCUTS", "/NOREG"]

    def run(*args, settings=offline, expected=0, **kwargs):
        result = subprocess.run(args, cwd=tmp, env=settings, capture_output=True, timeout=150,
                                creationflags=subprocess.CREATE_NO_WINDOW, **kwargs)
        require(result.returncode == expected,
                (Path(args[0]).name, args[1:3], result.returncode,
                 (result.stderr + result.stdout).decode("utf-8", "replace")[:850]))
        return result.stdout

    def hub(*args, **kwargs):
        return json.loads(run(cli, *args, "--json", **kwargs))

    run(setup, *switches)
    require((app / "app/hub/static/activity.js").is_file(), "missing activity view")
    require((app / "Uninstall.exe").stat().st_size < 1024 * 1024, "uninstall binary duplicated payload")
    detected = hub("environment", settings=env)["tools"]
    print("Auto:", {k: x["source"] for k, x in detected.items()})
    report = hub("environment")
    versions = json.loads((app / "runtime/versions.json").read_bytes())
    for key, pin in versions.items():
        item = report["tools"][key]
        require(item["source"] == "bundled" and item["version"] == pin["version"], item)
    require(report["nativeStatus"] == (app / "app/hub/status-win-x64.dll").exists(), report)
    disabled = hub("environment", settings={**offline, "PROJECT_HUB_NATIVE": "0"})
    require(not disabled["nativeStatus"], disabled)
    print("Fallback:", {k: x["version"] for k, x in report["tools"].items() if x["source"] == "bundled"})
    # Broken aliases earlier in PATH must not obscure working tools later on.
    invalid = tmp / "incomplete"
    invalid.mkdir()
    for name in ("python.exe", "git.exe", "node.exe", "tsc.cmd"):
        (invalid / name).write_bytes(b"invalid")
    mixed = {**offline, "PATH": os.pathsep.join([str(invalid), offline["PATH"]])}
    if detected["python"]["source"] == "local":
        mixed["PATH"] += ";" + str(Path(detected["python"]["path"]).parent)
    picked = hub("environment", settings=mixed)["tools"]
    require(picked["python"]["source"] == detected["python"]["source"] and
            all(picked[k]["source"] == "bundled" for k in ("node", "git", "typescript")), picked)
    cmd_output = run(windows / "System32/cmd.exe", "/d", "/c", app / "hub.cmd", "list", "--json")
    require(json.loads(cmd_output) == [], "CLI did not open the temporary registry")

    def git(*args):
        return run(app / "runtime/git/cmd/git.exe", "-C", repo, *args).decode("utf-8").strip()

    git("init", "-q", "-b", "main")
    git("config", "user.useConfigOnly", "true")
    sources = {
        "main.py": "from library import message\nprint(message)\n",
        "library.py": "message = 'python-sibling-ok'\n",
        "index.js": "console.log('node-ok')\n",
        "package.json": '{"scripts":{"smoke":"node index.js"}}',
        "tsconfig.json": '{"compilerOptions":{"strict":true},"files":["check.ts"]}',
        "check.ts": "const value: number = 42;\n",
        "README.md": "# NorthwindRocket\n",
        ".gitignore": "__pycache__/\n",
    }
    for name, content in sources.items():
        (repo / name).write_text(content, encoding="utf-8")
    project = hub("add", repo, "--name", "Offline Project")
    ref = "id:" + project["id"]
    product, = hub("find", "NorthwindRocket", "--strict")
    require(product["ref"] == ref and product["matchSource"] == "README.md", product)
    require(project["check"] == "tsc --noEmit", project)
    # Exercise the windowless launcher without opening a desktop window.
    run(app / "ProjectHub.exe", "tag", ref, "--add", "离线验证")
    require(hub("find", "--tag", "离线验证")[0]["id"] == project["id"], "desktop launcher arguments")
    for args, text in [((), "python-sibling-ok"), (("--cmd", "npm run smoke"), "node-ok")]:
        result = hub("run", ref, *args)
        require(text in [line["t"] for line in result["lines"]], result)
    require(hub("check", ref)["ok"], "JS, TS and Python checks")
    (repo / "check.ts").write_text("const value: number = 'bad';\n", encoding="utf-8")
    failed = hub("check", ref, expected=1)
    require(any(p["file"] == "check.ts" and p["line"] == 1 for p in failed["problems"]), failed)
    (repo / "check.ts").write_text(sources["check.ts"], encoding="utf-8")
    found = hub("grep", "python-sibling-.*", ref, "--regex")
    require(found["total"] == 1, found)
    print("CLI, desktop launcher, sibling imports, npm, TypeScript diagnostics and regex search passed")
    for directory, config, wrapper in [("ts project", "tsconfig.json", "node_modules/.bin/tsc.cmd"),
                                       ("gradle project", "build.gradle", "gradlew.bat")]:
        folder = tmp / directory
        script = folder / wrapper
        script.parent.mkdir(parents=True)
        (folder / config).write_text("{}", encoding="utf-8")
        script.write_bytes(b"@echo project-wrapper-ok\r\n")
        project_id = hub("add", folder)["id"]
        check = hub("check", "id:" + project_id)
        require("project-wrapper-ok" in check["output"], check)
    print("Project-specific TypeScript and Gradle wrappers passed")

    for which in ("a.git", "b.git"):
        remote = tmp / which
        git("init", "-q", "--bare", "-b", "main", remote)
        if which == "a.git":
            git("remote", "add", "origin", remote)
        git("remote", "set-url", "--add", "--push", "origin", remote)
    first = ["commit", ref, *sources, "-m", "Offline check", "-b", "main"]
    missing = hub(*first, "--request-id", "no-identity", expected=2)
    require(missing.get("code") == "git_identity_required" and missing.get("committed") is False, missing)
    require(not git("ls-files") and not git("for-each-ref"), "missing identity staged or committed files")
    supplied = [*first, "--author", "Hub Test <test@example.invalid>", "--request-id", "with-identity"]
    commit = hub(*supplied)
    require(commit["committed"] and commit["board"]["recorded"], commit)
    require(hub(*supplied).get("replayed") and git("rev-list", "--count", "main") == "1", "first commit replay")
    require(git("log", "-1", "--format=%ae %ce") == "test@example.invalid test@example.invalid", "first commit identity")
    require("user.name=" not in git("config", "--local", "--list"), "unexpected persistent identity")
    print("Missing Git identity, explicit first commit and replay passed")
    git("config", "user.name", "Hub Test")
    git("config", "user.email", "test@example.invalid")
    preview = hub("push", ref, "-b", "main", "--remote", "origin", "--to", "main",
                  "--dry-run", "--expect-sha", commit["sha"])
    require(len(preview["plan"]) == 2, preview)
    receipt = hub("push", ref, "--preview-id", preview["previewId"])
    require(receipt["status"] == "pushed" and receipt["attemptCount"] == 1, receipt)
    for remote in ("a.git", "b.git"):
        require(git("-C", tmp / remote, "rev-parse", "main") == commit["sha"], remote)
    require(hub("remote-status", ref)["status"] == "synced", "remote status")
    print("Private MinGit commit, board, preview, both local mirrors and receipt passed")

    git("tag", "-a", "offline-test", "-m", "offline release")
    git("push", tmp / "a.git", "refs/tags/offline-test")
    trace = hub("activity", "--all", "--limit", "5")
    latest = next(c for c in trace["commits"] if c["sha"] == commit["sha"])
    require(latest["source"] == "hub" and latest["receipts"][0]["previewId"] == preview["previewId"], latest)
    check = latest["tags"][0]["checkArguments"]
    tags = hub("remote-status", ref, "--tag", check["tag"], "--expect-sha", check["expectedSha"],
               "--expect-tag-object", check["expectedTagObject"], expected=1)
    require([d["status"] for d in tags["destinations"]] == ["synced", "missing_tag"], tags)
    require("nextPreviewArguments" not in tags and not tags["matches"], tags)
    print("Product name, activity and independent per-mirror tag verification passed")

    # Use a local fixture to exercise the same isolated worker and lost-reply
    # recovery code as network drives, without requiring a live share in CI.
    (repo / "worker.txt").write_text("worker\n", encoding="utf-8")
    worker_env = {**offline, "LOCALAPPDATA": str(tmp / "worker-data"),
                  "PATH": str(app / "runtime/git/cmd") + ";" + offline["PATH"]}
    worker = """
import sys
sys.path.insert(0, sys.argv[1])
from hub import core
raw = (b' M project/file.js\\0R  after\\0before\\0' * 4000)
page, count = core._status_page(raw, offset=7981, limit=12)
if count != 8000 or len(page) != 12 or page[0]['orig'] != 'before':
    raise RuntimeError('status page')
request = dict(project=core.find_project(sys.argv[2]), branch='main', message='worker check',
               files=['worker.txt'], request_id='installed-worker-001', expected_head=sys.argv[3])
receipt = core.network_commit(request)
replay = core.network_commit(request)
if not replay['replayed'] or replay['sha'] != receipt['sha']:
    raise RuntimeError('worker replay')
"""
    run(app / "runtime/python.exe", "-I", "-S", "-B", "-c", worker, app / "app", ref, commit["sha"],
        settings=worker_env)
    require(git("rev-list", "--count", "main") == "2", "installed worker duplicate")
    print("Status pagination and isolated worker replay passed")

    cfg = hub("mcp-config", "--workflow")
    launch = json.loads(cfg["json"])["mcpServers"]["project-hub-workflow"]
    require(Path(launch["command"]) == cli, launch)
    request = {"jsonrpc": "2.0", "method": "tools/list", "id": 1}
    legacy = run(app / "runtime/python.exe", app / "app/hub.py", "mcp", "--workflow",
                 input=json.dumps(request).encode() + b"\n")
    require("hub_push" in [t["name"] for t in json.loads(legacy)["result"]["tools"]], "legacy profile")
    with subprocess.Popen([launch["command"], *launch["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          cwd=tmp, env=env, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        try:
            timeout = Timer(30, proc.stdin.close)
            timeout.start()
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            proc.stdin.flush()
            names = [t["name"] for t in json.loads(proc.stdout.readline())["result"]["tools"]]
            timeout.cancel()
            require("hub_push" in names and "hub_activity" in names, names)
            run(setup, *switches, expected=1)
            run(setup, *switches, "/uninstall", expected=1)
        finally:
            timeout.cancel()
            proc.stdin.close()
            proc.wait(timeout=10)
    run(setup, *switches)
    require(any(row["id"] == project["id"] for row in hub("list")), "upgrade lost project")
    uninstaller = tmp / "uninstall-copy.exe"
    shutil.copyfile(app / "Uninstall.exe", uninstaller)
    run(uninstaller, "/uninstall", *switches)
    require(not app.exists() and (data / "hub.json").exists(), "uninstall or registry preservation")
    print("MCP handoff, active-use protection, upgrade, uninstall and retained data passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("installer", type=Path)
    package = parser.parse_args().installer.resolve()
    with package.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    require(Path(str(package) + ".sha256").read_text().split() == [digest, package.name], "checksum")
    with tempfile.TemporaryDirectory(prefix="hub-verify-") as directory:
        verify(package, Path(directory).resolve())
    print("Verified", package.name, digest)
