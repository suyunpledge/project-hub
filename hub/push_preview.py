"""Observe the old object ID from Git's actual push advertisement, including on dry runs."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote


def destination_plan(snapshot: dict) -> list[dict]:
    return [{"url": url, "base": tip,
             "action": "skip" if tip == snapshot["sha"] else "update" if tip else "create"}
            for url, tip in zip(snapshot["pushUrls"], snapshot["tips"])]


def audit(snapshot: dict) -> dict:
    """Expose only persistent, non-secret fields, including on legacy receipts."""
    fields = ("createdAt", "previewSource", "attemptCount", "lastAttemptAt",
              "lastAttemptSource", "lastFailureCode", "closedAt", "closedBy", "transportRetried")
    return {key: snapshot[key] for key in fields if key in snapshot}


def handoff(snapshot: dict) -> dict:
    from . import core
    pid, token = snapshot["project"], snapshot["previewId"]
    fragment = f"#{quote(pid, safe='')}:push:{token}"
    base_url = core.active_hub_url()
    return {"reviewFragment": fragment,
            "reviewUrl": base_url + fragment if base_url else None,
            "desktopArguments": ["desktop", "--open", fragment],
            "reviewArguments": {"project": "id:" + pid, "previewId": token, "statusOnly": True},
            "pushArguments": {"project": "id:" + pid, "branch": snapshot["branch"],
                              "remote": snapshot["remote"], "to": snapshot["target"], "previewId": token}}


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _shell_path(path: Path) -> str:
    return shlex.quote(path.absolute().as_posix())


@contextmanager
def observe(original_hooks: Path, snapshot: dict, expected_tips: list | None):
    """Install a per-command pre-push observer and forward the user's existing hooks."""
    with tempfile.TemporaryDirectory(prefix="hub-push-") as tmp:
        directory = Path(tmp)
        hooks = directory / "hooks"
        hooks.mkdir()
        settings = directory / "expected.json"
        settings.write_text(json.dumps({**snapshot, "tips": expected_tips}), "utf-8")
        updates = _shell_path(directory / "updates")
        observer = (f"MSYS2_ARG_CONV_EXCL='*' {_shell_path(Path(sys.executable))} -I -S -B {_shell_path(Path(__file__))} "
                    f"{_shell_path(settings)} \"$2\"")
        check = f"{observer} < {updates} || exit 1\n"
        originals = original_hooks.iterdir() if original_hooks.is_dir() else ()
        scripts = {p.name: f"exec {_shell_path(p)} \"$@\"\n" for p in originals
                   if p.is_file() and not p.name.endswith(".sample") and os.access(p, os.X_OK)}
        hook_result = directory / "hook-result"
        result_path = _shell_path(hook_result)
        check_urls = ""
        if len(snapshot["pushUrls"]) == 1:
            # Git may have cached the transport's URL before repository config changed.
            # Compare the complete current list, including newly appended push URLs.
            remote = shlex.quote(snapshot["remote"])
            check_urls = (
                f'urls=$(git remote get-url --push --all -- {remote}) && test "$urls" = "$2" || '
                f'{{ echo push_urls > {result_path}; exit 1; }}\n'
            )
        script = f"cat > {updates} || exit 1\n" + check_urls + check
        if "pre-push" in scripts:
            if "configuredUrlHashes" in snapshot:
                check_urls = f"{observer} --config-only || exit 1\n"
            delegate = _shell_path(original_hooks / "pre-push")
            branch_ref = shlex.quote("refs/heads/" + snapshot["branch"])
            script += (
                f'{delegate} "$@" < {updates}\nhook_exit=$?\n'
                f'{check_urls}'
                f'test "$hook_exit" = 0 || {{ echo rejected > {result_path}; exit 1; }}\n'
                f'head=$(git rev-parse --verify --quiet {branch_ref})\n'
                f'test "$head" = {shlex.quote(snapshot["sha"])} || {{ echo local_sha > {result_path}; exit 1; }}\n'
            )
        scripts["pre-push"] = script
        for name, script in scripts.items():
            hook = hooks / name
            hook.write_bytes(("#!/bin/sh\n" + script).encode("utf-8"))
            hook.chmod(0o700)
        yield ["-c", "core.hooksPath=" + hooks.as_posix()], directory / "observed.jsonl", hook_result


def _check(settings: Path, url: str, *, config_only=False) -> int:
    snapshot = json.loads(settings.read_text("utf-8"))
    expected_urls = snapshot.get("configuredUrlHashes")
    if expected_urls is not None:
        # Git passes its -c options to hooks. Undo only the options added by
        # this push so the read sees the actual list, in its original order.
        env = os.environ.copy()
        original = env.pop("HUB_ORIGINAL_GIT_PARAMETERS", "")
        if original:
            env["GIT_CONFIG_PARAMETERS"] = original
        else:
            env.pop("GIT_CONFIG_PARAMETERS", None)
        actual = subprocess.run(["git", "remote", "get-url", "--push", "--all", "--", snapshot["remote"]],
                                env=env, capture_output=True)
        if actual.returncode or [url_hash(u) for u in actual.stdout.decode("utf-8", "replace").splitlines()] != expected_urls:
            settings.with_name("hook-result").write_text("push_urls\n", encoding="utf-8")
            return 1
    if config_only:
        return 0
    log = settings.with_name("observed.jsonl")
    index = len(log.read_text("utf-8").splitlines()) if log.exists() else 0
    changes = []
    if index >= len(snapshot["urlHashes"]) or url_hash(url) != snapshot["urlHashes"][index]:
        changes.append("push_urls")
    sha = snapshot["sha"]
    # Empty input covers both an up-to-date ref and one Git has rejected locally.
    # Git's porcelain result distinguishes them after the hook returns.
    has_update = False
    tip = None
    for line in sys.stdin.buffer:
        has_update = True
        _, new, ref, old = line.decode("utf-8").rstrip("\n").split(" ")
        if new != sha or ref != "refs/heads/" + snapshot["target"]:
            changes.append("target")
        tip = old if old.strip("0") else None
    if snapshot["tips"] is not None:
        if index >= len(snapshot["tips"]) or (has_update and tip != snapshot["tips"][index]):
            changes.append("remote_tip")
    head = subprocess.run(["git", "rev-parse", "--verify", "refs/heads/" + snapshot["branch"]],
                          capture_output=True)
    if head.stdout.strip() != sha.encode("ascii"):
        changes.append("local_sha")
    with log.open("a", encoding="utf-8") as out:
        out.write(json.dumps({"tip": tip, "changes": changes}) + "\n")
    return int(bool(changes))


if __name__ == "__main__":
    sys.exit(_check(Path(sys.argv[1]), sys.argv[2], config_only=sys.argv[3:] == ["--config-only"]))
