"""First commit on a machine without an existing Git profile."""
import os

import pytest

from hub import board, core, git_requests


@pytest.fixture
def fresh_project(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CONFIG_")) or key == "EMAIL":
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty.gitconfig"))
    monkeypatch.setattr(core, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(core, "REGISTRY_FILE", tmp_path / "data/hub.json")
    path = tmp_path / "new project"
    path.mkdir()
    core.git(str(path), "init", "-qb", "main")
    # Make the missing identity deterministic on hosts with a real mail domain.
    core.git(str(path), "config", "user.useConfigOnly", "true")
    (path / "first.txt").write_text("first\n", encoding="utf-8")
    return path, core.add_project(str(path))


@pytest.mark.parametrize("branch", ["main", "agent/test"])
def test_identity_prompt_precedes_staging_and_one_off_retry_is_idempotent(fresh_project, branch):
    path, project = fresh_project
    repo = str(path)
    (path / "other.txt").write_text("staged by another agent\n", encoding="utf-8")
    core.git(repo, "add", "other.txt")
    index = path / ".git/index"
    before = index.read_bytes()
    config = (path / ".git/config").read_bytes()
    attempt = dict(branch=branch, files=["first.txt"], message="first", requestId="without-id")
    with pytest.raises(core.HubError) as caught:
        git_requests.commit(project, attempt)
    details = caught.value.details
    assert details["code"] == "git_identity_required" and details["committed"] is False
    assert "--author" in details["hint"] and details["requestId"] == attempt["requestId"]
    assert index.read_bytes() == before
    assert not core.git(repo, "for-each-ref")
    assert not board.read(project)["entries"]

    request = dict(attempt, author="离线 测试 <local@example.invalid>", requestId="with-id")
    result = git_requests.commit(project, request)
    assert result["committed"] and result["board"]["recorded"]
    replay = git_requests.commit(project, request)
    assert replay["sha"] == result["sha"] and replay["replayed"]
    expected = request["author"]
    assert core.git(repo, "log", "-1", "--format=%an <%ae>%n%cn <%ce>", branch).splitlines() == [expected, expected]
    assert core.git(repo, "ls-tree", "--name-only", branch).splitlines() == ["first.txt"]
    assert core.git(repo, "diff", "--cached", "--name-only").splitlines() == ["other.txt"]
    assert len(board.read(project)["entries"]) == 1
    assert config == (path / ".git/config").read_bytes()
    assert not (path.parent / "empty.gitconfig").exists()
    (path / "first.txt").write_text("next\n", encoding="utf-8")
    with pytest.raises(core.HubError) as again:
        git_requests.commit(project, dict(attempt, requestId="another-id"))
    assert again.value.details["code"] == "git_identity_required"


def test_explicit_author_preserves_existing_committer_and_replay(fresh_project):
    path, project = fresh_project
    repo = str(path)
    core.git(repo, "config", "user.name", "Local QA")
    core.git(repo, "config", "user.email", "qa@example.invalid")
    request = dict(branch="main", files=["first.txt"], message="commit", requestId="configured",
                   author="Selected <selected@example.invalid>")
    first = git_requests.commit(project, request)
    assert core.git(repo, "log", "-1", "--format=%an <%ae>%n%cn <%ce>").splitlines() == [
        request["author"], "Local QA <qa@example.invalid>"]
    core.git(repo, "config", "--unset", "user.email")
    replay = git_requests.commit(project, request)
    assert replay["sha"] == first["sha"] and replay["replayed"]


def test_invalid_author_never_touches_index(fresh_project):
    path, project = fresh_project
    for bad in (" ", "user", "<user@example.invalid>", "bad\nname <mail>", "test <a b>", 1):
        with pytest.raises(core.HubError) as error:
            board.commit(project, "main", "bad", ["first.txt"], author=bad)
        assert error.value.details["code"] == "invalid_commit_author"
        assert not (path / ".git/index").exists()
