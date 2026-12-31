"""Read-only evidence for direct Git, Hub commits, worktrees and release tags."""
import json
import os
import subprocess
import sys
import threading
from unittest.mock import patch

import pytest

from hub import activity, agent_profiles, board, core, git_requests, manage, mcp_server, push_lock, remote_state, server


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], encoding="utf-8", timeout=15).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(key, "Test Agent")
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "qa@example.invalid")
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_WORK_TREE", "GIT_DIR", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setattr(core, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(core, "REGISTRY_FILE", tmp_path / "data/hub.json")
    root = tmp_path / "legacy"
    root.mkdir()
    git(root, "init", "-qb", "main")
    (root / "README.md").write_text("# Revon · 桌面应用\n", encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "initial")
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(remote))
    git(root, "remote", "add", "origin", str(remote))
    return root, remote, core.add_project(str(root))


def release_worktree(root):
    wt = root.parent / "临时 发布"
    git(root, "worktree", "add", "--detach", "-q", str(wt), "HEAD")
    (wt / "release.txt").write_text("release artifact\n", encoding="utf-8")
    git(wt, "add", "release.txt")
    git(wt, "commit", "-qm", "发布构建 <img src=x onerror=alert(1)>")
    sha = git(wt, "rev-parse", "HEAD")
    git(wt, "tag", "desktop-v1")
    git(wt, "tag", "-a", "annotated", "-m", "first")
    return wt, sha


def test_detached_activity_cli_http_mcp_and_global_dedup(repo):
    root, remote, project = repo
    wt, sha = release_worktree(root)
    sub = core.add_project(str(wt))
    git(root, "branch", "desktop-v1", "main")
    git(root, "push", "-q", "origin", "refs/tags/desktop-v1")
    snapshot = core.REGISTRY_FILE.read_bytes()
    refs = git(root, "show-ref")
    p = "id:" + project["id"]
    with patch.object(remote_state, "read_tips", side_effect=AssertionError("no automatic network checks")):
        one = mcp_server._call("hub_activity", {"project": p})
        summary = mcp_server._call("hub_info", {"project": p, "includeActivity": True})["recentActivity"]
        assert summary["commits"][0]["sha"] == sha
        assert summary["commits"][0]["atCheckoutHead"] is False
        assert summary["commits"][0]["checkoutSha"] == git(root, "rev-parse", "HEAD")
        assert "desktop-v1" in summary["commits"][0]["tags"] and not summary["remoteChecked"]
        assert "receipts" not in summary["commits"][0] and "notes" not in summary["commits"][0]
        api = server.api_get("/api/projects/" + project["id"] + "/activity", {})
        combined = mcp_server._call("hub_activity", {"allProjects": True})
        assert combined["repositoryCount"] == 1 and not combined["remoteChecked"]
        assert len(combined["commits"]) == 2
        for data in (one, api, combined, activity.recent(sub)):
            assert data["commits"][0]["sha"] == sha
            matches = [r for r in data["commits"] if r["sha"] == sha]
            assert len(matches) == 1
            event = matches[0]
            assert event["source"] == "git" and not event["receipts"] and not event["notes"]
            assert event["boardRecordArguments"]["sha"] == sha
            assert event["atCheckoutHead"] == (data.get("project") == sub["id"])
            assert not event["branches"] and not event["branchLogs"] and event["headLogs"]
            assert len(event["worktrees"]) == 1 and os.path.samefile(event["worktrees"][0]["path"], wt)
            assert not event["pushedTrackingRefs"]
            assert event["subject"].startswith("发布构建")
            tags = {t["name"]: t for t in event["tags"]}
            assert set(tags) == {"annotated", "desktop-v1"}
            assert tags["annotated"]["object"] != sha and tags["desktop-v1"]["object"] == sha
        for args in [[p], ["--all"]]:
            raw = subprocess.check_output([sys.executable, str(core.ROOT / "hub.py"), "--data", str(core.DATA_DIR),
                                           "activity", *args, "--json"], timeout=30)
            assert sha in [r["sha"] for r in json.loads(raw)["commits"]]
    assert "hub_activity" in agent_profiles.WORKFLOW.tools
    assert "hub_activity" not in agent_profiles.CATALOG.tools
    assert git(root, "show-ref") == refs and core.REGISTRY_FILE.read_bytes() == snapshot
    assert git(remote, "rev-parse", "refs/tags/desktop-v1") == sha
    assert git(root, "rev-parse", "main") != sha


def test_colliding_tag_and_branch_and_unborn_history(repo):
    root, _, project = repo
    old = git(root, "rev-parse", "HEAD")
    git(root, "tag", "main")
    git(root, "commit", "-qm", "new branch tip", "--allow-empty")
    info = core.git_info(str(root))
    branch = next(v for v in info["branches"] if v["name"] == "main")
    assert branch["revision"] == "refs/heads/main" and branch["fullSha"] != old
    assert core.git_log_page(str(root), branch["revision"], 1, 0)["commits"][0]["sha"] == info["headSha"]
    git(root, "switch", "-q", "--detach", old)
    info = core.git_info(str(root))
    assert info["detached"] and info["detachedCommit"]["fullSha"] == old
    assert info["detachedCommit"]["subject"] == "initial"
    unborn = root.parent / "empty"
    git(root, "init", "-qb", "main", str(unborn))
    assert activity.recent(core.add_project(str(unborn)))["commits"] == []
    assert project["id"] == "legacy"


def test_hub_handoff_from_sibling_including_superseded_receipt(repo):
    root, _, project = repo
    wt = root.parent / "linked"
    git(root, "worktree", "add", "-qb", "agent/task", str(wt))
    sub = core.add_project(str(wt))
    (wt / "task.txt").write_text("one\n")
    c = board.commit(sub, "agent/task", "commit once", ["task.txt"], goal="任务目标", request_id="req-001")
    args = dict(branch="agent/task", remote="origin", target="release", dry_run=True, preview_id=None)
    first = core.push_project(sub, **args)
    last = core.push_project(sub, **args)
    key = last["previewId"]
    row = next(r for r in activity.recent(project)["commits"] if r["sha"] == c["sha"])
    assert row["notes"] == [{"goal": "任务目标", "fileCount": 1, "project": sub["id"]}]
    assert row["source"] == "hub" and row["branchLogs"] == ["agent/task"]
    assert {r["previewId"]: r["status"] for r in row["receipts"]} == {
        key: "pending", first["previewId"]: "superseded"}
    assert all(r["project"] == sub["id"] and "pushUrls" not in r for r in row["receipts"])
    assert core.push_project(sub, None, None, None, False, key)["status"] == "pushed"
    data = activity.catalog()
    row = next(r for r in data["commits"] if r["sha"] == c["sha"])
    assert row["project"] == project["id"] and row["source"] == "hub"
    assert row["receipts"][0]["status"] == "pushed" and row["receipts"][0]["previewId"] == key
    assert "origin/release" in row["pushedTrackingRefs"]
    assert len([r for r in data["commits"] if r["sha"] == c["sha"]]) == 1


def test_new_branch_hub_commit_and_native_board_note_are_distinct(repo):
    root, _, project = repo
    note_sha = git(root, "rev-parse", "HEAD")
    board.record(project, note_sha, "补记")
    (root / "task.txt").write_text("work\n")
    new = board.commit(project, "other", "not checked out", ["task.txt"], request_id="req")
    data = activity.recent(project)
    rows = {r["sha"]: r for r in data["commits"]}
    assert rows[new["sha"]]["source"] == "hub"
    assert rows[note_sha]["source"] == "git" and rows[note_sha]["notes"][0]["goal"] == "补记"
    assert git(root, "branch", "--show-current") == "main"
    with push_lock.acquire(board.path_for(project).with_suffix(".lock"), wait=False):
        result = activity.recent(project)
        assert result["warnings"] and all(not row["notes"] for row in result["commits"])
    assert not activity.recent(project)["warnings"]


def test_local_activity_skips_foreign_and_network_and_never_reads_unchanged_branches_as_new(repo):
    root, _, project = repo
    git(root, "checkout", "-qb", "tmp")
    git(root, "checkout", "-q", "main")
    git(root, "branch", "alias")
    plain = root.parent / "docs"
    plain.mkdir()
    doc = core.add_project(str(plain))
    with core.transaction() as reg:
        reg["projects"].extend([dict(project, id="share", path="//offline/server", networkWorktree=True),
                                dict(project, id="gone", path=str(root.parent / "missing"))])
    with patch.object(core, "_run_git", wraps=core._run_git) as calls:
        result = activity.catalog()
    assert not any("offline" in str(c.args[0]) for c in calls.call_args_list)
    assert {x["project"]: x["reason"] for x in result["skipped"]} == {
        "share": "network", "gone": "missing", doc["id"]: "not_git"}
    assert len(result["commits"]) == 1
    assert "alias" in result["commits"][0]["branches"] and "alias" not in result["commits"][0]["branchLogs"]
    with patch.object(activity, "_CATALOG_SLOT", threading.BoundedSemaphore(1)):
        activity._CATALOG_SLOT.acquire()
        with pytest.raises(core.HubError, match="汇总"):
            activity.catalog()
    for args in ({}, {"project": project["id"], "allProjects": True}, {"allProjects": "yes"},
                 {"project": project["id"], "limit": True}, {"allProjects": True, "limit": 101}):
        with pytest.raises(core.HubError):
            mcp_server._call("hub_activity", args)


def test_legacy_boards_do_not_probe_unrelated_checkouts_or_share_after_move(repo):
    root, _, project = repo
    wt = root.parent / "linked"
    git(root, "worktree", "add", "-qb", "feature", str(wt))
    linked = core.add_project(str(wt))
    board.record(project, git(root, "rev-parse", "HEAD"), "handoff")
    with core.transaction() as reg:
        for row in reg["projects"]:
            row.pop("gitCommonDir", None)
        reg["projects"].extend(dict(project, id=f"old-{i}", path=str(root.parent / f"other-{i}"))
                               for i in range(120))
    with patch.object(core, "_run_git", wraps=core._run_git) as calls:
        assert board.recent(linked)[0]["goal"] == "handoff"
    assert calls.call_count <= 3
    assert {c.args[0] for c in calls.call_args_list} == {linked["path"], project["path"]}
    separate = root.parent / "separate"
    git(root, "init", "-qb", "main", str(separate))
    moved = manage.relocate(linked["id"], str(separate))
    assert board.recent(moved) == []


def test_reused_worktree_path_does_not_leak_board_or_push_receipts(repo):
    root, _, project = repo
    wt = root.parent / "reused"
    git(root, "worktree", "add", "-qb", "linked", str(wt))
    saved = core.add_project(str(wt))
    sha = git(root, "rev-parse", "HEAD")
    board.record(saved, sha, "old linked checkout")
    with core.transaction() as reg:
        reg["pushPreviewHistory"] = {saved["id"]: [{"sha": sha, "status": "pushed", "previewId": "old"}]}
    assert board.recent(project)[0]["goal"] == "old linked checkout"
    assert activity.recent(project)["commits"][0]["receipts"][0]["previewId"] == "old"
    wt.rename(root.parent / "moved")
    git(root, "init", "-q", str(wt))
    assert board.recent(project) == []
    assert board.find_entry(project, sha) is None
    row = activity.recent(project)["commits"][0]
    assert not row["receipts"] and not row["notes"]


def test_annotated_tag_and_per_push_url_status_do_not_move_refs(repo):
    root, remote, project = repo
    _, sha = release_worktree(root)
    git(root, "push", "-q", "origin", "refs/tags/annotated")
    tag_oid = git(root, "rev-parse", "refs/tags/annotated")
    changed = root.parent / "changed.git"
    missing = root.parent / "missing.git"
    git(root, "clone", "-q", "--bare", str(remote), str(changed))
    git(root, "init", "-q", "--bare", str(missing))
    git(changed, "tag", "-fa", "annotated", sha, "-m", "other tag with same commit")
    for dest in [remote, changed, missing, root.parent / "offline.git"]:
        git(root, "remote", "set-url", "--add", "--push", "origin", str(dest))
    row = next(c for c in activity.recent(project)["commits"] if c["sha"] == sha)
    args = next(t["checkArguments"] for t in row["tags"] if t["name"] == "annotated")
    original = git(root, "show-ref")
    registry = core.REGISTRY_FILE.read_bytes()
    result = mcp_server._call("hub_remote_status", args)
    assert not result["verified"] and result["status"] == "mixed"
    assert result["tagObject"] == tag_oid and result["sha"] == sha
    assert "nextPreviewArguments" not in result
    assert [r["status"] for r in result["destinations"]] == ["synced", "tag_changed", "missing_tag", "unknown"]
    assert result["destinations"][1]["remoteTip"] == git(changed, "rev-parse", "refs/tags/annotated")
    assert git(root, "show-ref") == original and core.REGISTRY_FILE.read_bytes() == registry
    assert not (root / ".git/FETCH_HEAD").exists()
    assert {r["status"] for r in server.api_post("/api/projects/legacy/remote-status", args)["destinations"]} == {
        "synced", "tag_changed", "missing_tag", "unknown"}


def test_moved_tag_stale_proof_or_changed_destination_never_claims_success(repo):
    root, _, project = repo
    _, sha = release_worktree(root)
    row = next(c for c in activity.recent(project)["commits"] if c["sha"] == sha)
    args = next(t["checkArguments"] for t in row["tags"] if t["name"] == "annotated")
    git(root, "tag", "-fa", "annotated", sha, "-m", "updated annotation")
    with patch.object(remote_state, "read_tips", side_effect=AssertionError), pytest.raises(core.HubError) as stale:
        git_requests.remote_status(project, args)
    assert stale.value.details["code"] == "remote_check_stale"

    def change(path, urls, ref, **kwargs):
        git(root, "remote", "set-url", "--push", "origin", "new.git")
        return {urls[0]: (sha, None)}

    with patch.object(remote_state, "read_tips", side_effect=change), pytest.raises(core.HubError) as stale:
        remote_state.inspect(project, tag="desktop-v1")
    assert stale.value.details["code"] == "remote_check_stale"
    git(root, "remote", "add", "mirror", "other.git")
    with pytest.raises(core.HubError) as needed:
        remote_state.inspect(project, tag="desktop-v1")
    assert needed.value.details["code"] == "remote_required"
    for args in ({"tag": "desktop-v1", "branch": "main"}, {"tag": "bad..ref"}, {"tag": "refs/tags/x"},
                 {"tag": None}, {"expectedTagObject": sha}, {"tag": "abc", "expectedSha": None}):
        with pytest.raises(core.HubError):
            git_requests.remote_status(project, args)
    with pytest.raises(core.HubError) as bad:
        core.validate_push_refs(str(root), "main", "refs/tags/desktop-v1")
    assert bad.value.details["code"] == "tag_is_not_branch"


def test_remote_errors_do_not_leak_credentials():
    for text, label in (("schannel: failed to receive handshake", "TLS"), ("SSL certificate problem", "证书"),
                        ("authentication failed", "认证"), ("could not resolve host", "解析"), ("timed out", "超时")):
        detail = (text + " https://user:secret@example.invalid/?token=secret").encode()
        msg = remote_state._read_error(detail)
        assert label in msg and "secret" not in msg


def test_tag_verification_cli_exit_codes_and_race(repo):
    root, remote, project = repo
    sha = git(root, "rev-parse", "HEAD")
    git(root, "tag", "main")
    argv = [sys.executable, str(core.ROOT / "hub.py"), "--data", str(core.DATA_DIR),
            "remote-status", project["id"], "--tag", "main", "--remote", "origin",
            "--expect-sha", sha, "--expect-tag-object", sha, "--json"]

    def check(code, status):
        result = subprocess.run(argv, capture_output=True, timeout=25)
        assert result.returncode == code
        report = json.loads(result.stdout)
        assert report["status"] == status and report["matches"] == (code == 0)
        assert report["verified"] == (code != 2)

    git(root, "push", "-q", "origin", "refs/heads/main:refs/heads/main")
    check(1, "missing_tag")
    git(root, "push", "-q", "origin", "refs/tags/main:refs/tags/main")
    check(0, "synced")

    def replace_local(*args, **kwargs):
        git(root, "tag", "-fa", "main", sha, "-m", "new annotation")
        return sha, None

    with patch.object(remote_state, "read_tip", side_effect=replace_local), pytest.raises(core.HubError) as stale:
        remote_state.inspect(project, tag="main")
    assert stale.value.details["code"] == "remote_check_stale"
    assert git(remote, "rev-parse", "refs/tags/main") == sha
    git(root, "tag", "-f", "main", sha)
    git(root, "remote", "set-url", "--push", "origin", "missing-test-target.git")
    check(2, "unknown")


def test_read_only_activity_uses_existing_board_index_and_never_repairs_a_damaged_one(repo, monkeypatch):
    root, _, project = repo
    sha = git(root, "rev-parse", "HEAD")
    monkeypatch.setattr(board, "_INDEX_THRESHOLD", 1)
    board.record(project, sha, "indexed")
    assert board.read(project)["entries"][0]["goal"] == "indexed"
    cache = board.path_for(project).with_suffix(".sqlite3")
    snapshot = cache.read_bytes()
    assert activity.recent(project)["commits"][0]["notes"][0]["goal"] == "indexed"
    assert cache.read_bytes() == snapshot
    cache.write_bytes(b"broken metadata")
    partial = activity.recent(project)
    assert partial["warnings"] and not partial["commits"][0]["notes"]
    assert "boardRecordArguments" not in partial["commits"][0]
    assert cache.read_bytes() == b"broken metadata"


def test_activity_navigation_real_mirrors_and_tag_recheck(repo):
    from pathlib import Path
    pw = pytest.importorskip("playwright.sync_api")
    if not any((Path(os.environ[k]) / "Microsoft/Edge/Application/msedge.exe").is_file()
               for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA") if k in os.environ):
        pytest.skip("requires Microsoft Edge")

    root, remote, project = repo
    wt, sha = release_worktree(root)
    git(root, "push", "-q", "origin", "refs/tags/desktop-v1")
    missing = root.parent / "unpublished.git"
    git(root, "init", "--bare", "-q", str(missing))
    for dest in [remote, missing]:
        git(root, "remote", "set-url", "--add", "--push", "origin", str(dest))
    git(root, "remote", "add", "second", str(missing))
    other = core.add_project(str(wt))
    (root / "tasks.py").write_text("print('hello')\n", encoding="utf-8")
    committed = board.commit(project, "main", "交接到审核页", ["tasks.py"], goal="运行离线安装验证")
    preview = core.push_project(project, "main", "origin", "main", True, None)
    app, url = server.start(0)
    try:
        with pw.sync_playwright() as driver:
            browser = driver.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 1360, "height": 850})
            page.set_default_timeout(18_000)
            errors, requests = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("request", lambda req: requests.append(req.post_data_json)
                    if req.method == "POST" and req.url.endswith("/remote-status") else None)
            page.goto(url)
            expect = pw.expect
            page.locator("#home-query").fill("Revon")
            expect(page.locator("#home-table tr[data-id=legacy]")).to_be_visible(timeout=15000)
            expect(page.locator("#home-table tr[data-id=legacy]")).to_contain_text("Revon · legacy")
            page.locator("#btn-filter").click()
            page.locator("#search").fill("Revon")
            expect(page.locator("#groups .proj-item[data-id=legacy]")).to_contain_text("Revon · legacy")
            page.locator("#search").press("Escape")
            page.locator("#btn-agent").click()
            help_text = page.locator("#agent-help-pre").text_content()
            assert str(core.DATA_DIR.resolve()).replace("'", "''") in help_text
            assert "activity --all" in help_text and "--expect-tag-object" in help_text
            page.locator("#dlg button[data-dlg-cancel]").first.click()
            # Static assets can refresh before a long-running source server restarts.
            page.evaluate("delete S.cfg.cliCommand")
            page.locator("#btn-agent").click()
            expect(page.locator("#agent-help-pre")).to_have_text(help_text)
            page.locator("#dlg button[data-dlg-cancel]").first.click()
            page.locator("#home-activity").click()
            card = page.locator('#activity-list [data-sha="' + sha + '"]')
            expect(card).to_have_count(1, timeout=16000)
            expect(card).to_contain_text("发布构建")
            expect(page.locator("#activity-list img")).to_have_count(0)
            for width in (320, 390, 768, 1360):
                page.set_viewport_size({"width": width, "height": 850})
                assert page.locator("#activity-dialog").evaluate("(d) => d.scrollWidth <= d.clientWidth + 1")
            card.click()
            panel = page.locator("#hist-detail")
            expect(panel).to_contain_text(sha)
            expect(panel).to_contain_text("工作树记录")
            expect(panel).to_contain_text("与这笔提交不同")
            expect(panel.locator("img")).to_have_count(0)
            assert not requests
            tag = panel.locator(".trail-tag").filter(has_text="desktop-v1")
            verify = tag.get_by_role("button", name="核实远端")
            expect(verify).to_be_disabled()
            tag.locator("select").select_option("origin")
            verify.click()
            expect(tag).to_contain_text("标签一致", timeout=20000)
            expect(tag).to_contain_text("远端没有此标签")
            assert requests[0]["expectedSha"] == sha and requests[0]["expectedTagObject"] == sha
            assert requests[0]["remote"] == "origin"
            panel.locator(".trail-diff").click()
            expect(panel).to_contain_text("release artifact")
            for width in (320, 390, 768, 1360):
                page.set_viewport_size({"width": width, "height": 850})
                assert panel.locator(".trail-detail").evaluate("(d) => d.scrollWidth <= d.clientWidth + 1")
            git(root, "tag", "-f", "desktop-v1", "main")
            verify.click()
            expect(tag).to_contain_text("标签已变化")
            expect(tag).not_to_contain_text("标签一致")
            panel.get_by_role("button", name="补记留言").click()
            page.locator("#dlg textarea").fill("发布标签 · 保留分支不变")
            page.locator("#dlg-ok").click()
            expect(panel).to_contain_text("发布标签 · 保留分支不变", timeout=15000)
            assert board.find_entry(project, sha)["files"] == ["release.txt"]
            assert git(root, "branch", "--show-current") == "main"
            page.reload()
            expect(panel).to_contain_text(sha, timeout=18000)
            page.locator('#hist-list [data-sha="' + committed["sha"] + '"]').click()
            expect(panel).to_contain_text("运行离线安装验证")
            link = panel.locator("a.rv-copy-chip")
            assert link.get_attribute("href") == "#legacy:push:" + preview["previewId"]
            link.click()
            expect(page.locator("#tab-push")).to_be_visible()
            page.goto(url + "#" + other["id"] + ":history")
            expect(page.locator("#hist-ref")).to_have_value("HEAD", timeout=15000)
            expect(page.locator("#branch-switch")).to_have_value("(detached)")
            expect(page.locator("#p-stats")).to_contain_text("发布构建")
            expect(page.locator("#hist-list .commit-row").first).to_have_attribute("data-sha", sha)
            page.locator("#hist-activity").click()
            expect(page.locator("#hist-scope")).to_be_visible()
            page.locator("#hist-activity").click()
            expect(page.locator("#hist-ref")).to_be_visible()
            assert len(requests) == 2 and not errors
            browser.close()
    finally:
        app.shutdown()
        app.server_close()
