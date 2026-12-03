"""Bound network worktree operations without interrupting a live Git transaction."""
import errno
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from hub import board, core, network_commit, push_lock


class NetworkWriteLockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "checkout"
        self.repo.mkdir()
        data = self.root / "data"
        self.enterContext(patch.object(core, "DATA_DIR", data))
        self.enterContext(patch.object(core, "REGISTRY_FILE", data / "hub.json"))
        self.enterContext(patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "QA",
            "GIT_COMMITTER_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid", "GIT_COMMITTER_EMAIL": "qa@example.invalid",
            "PROJECT_HUB_NETWORK_COMMIT_TIMEOUT": "45",
            ("LOCALAPPDATA" if os.name == "nt" else "XDG_RUNTIME_DIR"): str(self.root / "worker-runtime"),
        }))
        self.git("init", "-qb", "main")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.project = core.add_project(str(self.repo))
        (self.repo / "first.txt").write_text("first\n", encoding="utf-8")
        self.args = {"project": self.project, "branch": "main", "message": "requested commit",
                     "files": ["first.txt"], "request_id": "connection-attempt-001", "expected_head": self.base}

    def git(self, *args):
        return core.git(str(self.repo), *args).strip()

    def test_classify_mount_without_reading_workspace(self):
        self.assertTrue(network_commit._windows_remote(r"\\storage\engineering\repo"))
        self.assertTrue(network_commit._windows_remote(r"\\?\UNC\storage\engineering\repo"))
        mounts = ["1 0 8:3 / / rw - ext4 /dev/sda1 rw\n",
                  "2 1 0:3 / /mnt/team\\040disk rw - cifs //server/share rw\n",
                  "3 2 0:4 / /mnt/team\\040disk/cache rw - tmpfs tmpfs rw\n"]
        self.assertTrue(network_commit._linux_remote("/mnt/team disk/repo", mounts))
        self.assertFalse(network_commit._linux_remote("/mnt/team disk/cache/work", mounts))
        self.assertFalse(network_commit._linux_remote("/mnt/team disk-old", mounts))

    def test_cifs_flock_eacces_is_contention_but_open_eacces_is_access_denied(self):
        import sys
        import types
        path = self.root / "cifs.lock"
        fake = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4)
        # Exercise the POSIX branch on Windows too, where CI usually runs.
        with patch.dict(sys.modules, {"fcntl": fake}), patch.object(push_lock, "os", types.SimpleNamespace(name="posix")):
            def refuse_lock(*args):
                raise PermissionError(errno.EACCES, "CIFS lock is busy")
            fake.flock = refuse_lock
            with self.assertRaises(push_lock.PushBusy):
                with push_lock.acquire(path, wait=False):
                    self.fail("competing protected write")
            with patch.object(type(path), "open", side_effect=PermissionError(errno.EACCES, "ACL denies open")):
                with self.assertRaises(PermissionError):
                    with push_lock.acquire(path, wait=False):
                        self.fail("denied open")

    def test_cifs_commit_policy_checks_metadata_and_data_cache_separately(self):
        root = "1 0 8:3 / / rw - ext4 /dev/sda1 rw"
        template = "2 1 0:3 / /share rw - cifs //server/share rw,username=private,{}"
        path = "/share/repo/.git"
        for options in ("cache=strict,actimeo=0,closetimeo=1", "cache=none,actimeo=0,nohandlecache",
                        "cache=strict,actimeo=1,closetimeo=0", "cache=strict,actimeo=0,acdirmax=2,nolease",
                        "cache=loose,actimeo=0,nolease", "cache=none,actimeo=0,nolease,nobrl"):
            with self.subTest(denied=options), self.assertRaises(network_commit.UnsafeCifsWrite) as blocked:
                network_commit._check_cifs_mount(path, [root, template.format(options)])
            details = blocked.exception.receipt("same-id", {"candidateSha": self.base}, False).details
            self.assertEqual((details["committed"], details["requiresReview"], details["candidateSha"]),
                             (None, True, self.base))
            self.assertNotIn("private", str(details))
        for options in ("cache=strict,actimeo=0,closetimeo=0", "cache=none,nolease,actimeo=0",
                        "cache=strict,acregmax=0,acdirmax=0,nolease"):
            with self.subTest(allowed=options):
                network_commit._check_cifs_mount(path, [root, template.format(options)])
        # A local Git metadata mount nested below the share has its own semantics.
        network_commit._check_cifs_mount(path, [root, template.format("cache=strict"),
                                                 "3 2 8:9 / /share/repo/.git rw - ext4 /dev/sdb1 rw"])

    def test_unsafe_metadata_blocks_new_refs_but_allows_known_receipt_lookup(self):
        metadata = self.root / "common-metadata"
        (self.repo / ".git").rename(metadata)
        (self.repo / ".git").write_text("gitdir: " + metadata.as_posix() + "\n", encoding="utf-8")
        expected = core._path_key(metadata)
        args = {**self.args, "branch": "topic"}

        def refuse(path):
            self.assertEqual(path, expected, "policy must use the resolved Git common directory")
            raise network_commit.UnsafeCifsWrite("/team", {"actimeo": "0", "closetimeo": "1"})

        def call(request):
            payload = {"args": request, "data": str(core.DATA_DIR), "registry": str(core.REGISTRY_FILE)}
            commands = io.TextIOWrapper(io.BytesIO((json.dumps(payload) + "\nG\n").encode()))
            replies = io.StringIO()
            with commands, patch.object(sys, "stdin", commands), patch.object(sys, "stdout", replies), \
                    patch.object(core._git_extra, "admit_network_write", None, create=True), \
                    patch.object(network_commit, "check_git_storage", side_effect=refuse):
                network_commit._work()
            return json.loads(replies.getvalue().splitlines()[-1])

        for branch in ("main", "topic"):
            with self.subTest(branch=branch):
                response = call({**args, "branch": branch})
                result = response["details"]
                self.assertIn("code", result, response)
                self.assertEqual((result["code"], result["reason"], result["committed"], result["requestId"]),
                                 ("network_ref_cache_unsafe", "unsafe_cifs_git_metadata", False, args["request_id"]))
                self.assertTrue(result["retryWithSameRequestId"])
                self.assertTrue(result["requiresReview"])
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertEqual(self.git("for-each-ref", "refs/project-hub", "refs/heads/topic"), "")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        # Resume the unchanged request on a safe metadata volume.
        known = core.network_commit(args)
        replay = call(args)["success"]
        self.assertEqual(replay["sha"], known["sha"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.git("rev-list", "--count", "main..topic"), "1")
        self.assertEqual([n["sha"] for n in board.read(self.project)["entries"]], [known["sha"]])

    def test_local_linked_checkout_records_shared_git_directory_and_checks_it_on_retry(self):
        work = self.root / "linked-local"
        self.git("worktree", "add", "-qb", "local-branch", str(work))
        shared = Path(core._path_key(self.repo / ".git"))
        def on_share(value):
            return Path(core._path_key(value)).is_relative_to(shared)
        with patch.object(network_commit, "_network_path_checker", return_value=on_share):
            project = core.add_project(str(work))
            self.assertTrue(on_share(project["networkGitStorage"]))
            self.assertEqual(project["networkGitRoot"], core._path_key(work))
            with patch.object(core, "network_commit", return_value={"routed": True}) as worker:
                self.assertTrue(board.commit(project, "local-branch", "test")["routed"])
                args, = worker.call_args.args
            self.assertTrue(args["request_id"])
        # Same real files are reachable locally, as after an unmount revealing a
        # fallback directory. The saved identity should still protect the branch.
        with self.assertRaises(core.HubError) as offline:
            core.network_commit(args)
        self.assertEqual(offline.exception.details["code"], "repository_unavailable")
        self.assertEqual(self.git("rev-parse", "local-branch"), self.base)

    def test_module_worker_returns_typed_cifs_refusal_before_admission(self):
        # Execute the actual -m entry point with the CIFS policy injected. Its
        # package exception must survive the __main__ boundary as a JSON error.
        script = """import runpy
from unittest.mock import patch
from hub import network_commit as net
with patch.object(net, 'check_git_storage', side_effect=net.UnsafeCifsWrite('/team', {'closetimeo': '1'})):
    runpy.run_module('hub.network_commit', run_name='__main__')
"""
        payload = {"args": self.args, "data": str(core.DATA_DIR), "registry": str(core.REGISTRY_FILE), "waitSeconds": 15}
        with subprocess.Popen([sys.executable, "-c", script], cwd=core.ROOT, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=not core.WIN) as proc:
            proc.stdin.write((json.dumps(payload) + "\n").encode())
            proc.stdin.flush()
            reply = json.loads(proc.stdout.readline())
            self.assertEqual(proc.wait(timeout=5), 0)
        self.assertEqual(reply["details"]["code"], "network_ref_cache_unsafe")
        self.assertFalse(reply["details"]["committed"])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_local_alias_to_network_project_routes_old_registration_to_worker(self):
        alias = self.root / "old-alias"
        try:
            alias.symlink_to(self.repo, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(self.repo)],
                           capture_output=True, check=True)
        legacy = {**self.project, "path": str(alias)}
        with patch.object(network_commit, "_network_path_checker",
                          return_value=lambda value: Path(value).is_relative_to(self.repo)), \
                patch.object(core, "network_commit", return_value={"routed": True}) as worker:
            self.assertTrue(board.commit(legacy, "main", "via alias")["routed"])
        request, = worker.call_args.args
        self.assertTrue(request["project"]["networkWorktree"])
        self.assertEqual(request["project"]["networkPath"], os.path.normcase(str(self.repo)))

    def test_unmounted_share_and_missing_dotgit_cannot_write_into_another_repo(self):
        with self.assertRaises(core.HubError) as missing_mount:
            core.network_commit({**self.args, "project": {**self.project, "networkWorktree": True}})
        self.assertEqual(missing_mount.exception.details["code"], "repository_unavailable")
        nested = self.repo / "gone"
        nested.mkdir()
        with self.assertRaises(core.HubError) as losing_root:
            core.network_commit({**self.args, "project": {**self.project, "path": str(nested)}})
        self.assertFalse(losing_root.exception.details["committed"])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertFalse((nested / ".git").exists())

    def test_network_io_errors_keep_retry_id_but_hook_denials_stay_definitive(self):
        rid = self.args["request_id"]
        failed = subprocess.CompletedProcess(["git", "add"], 128, b"",
                    b"error: open('first.txt'): Input/output error\nfatal: adding files failed")
        with patch.object(core, "_run_git", return_value=failed):
            with self.assertRaises(core.HubError) as io_failure:
                core.git(str(self.repo), "add", "first.txt")
        for admitted, code, committed in ((False, "repository_unavailable", False),
                                          (True, "commit_outcome_unknown", None)):
            mapped = network_commit._retry_error(io_failure.exception, rid, admitted)
            self.assertEqual(mapped.details, dict(code=code, committed=committed, requestId=rid,
                             retryWithSameRequestId=True, detail=str(io_failure.exception)))
        wrapped = core.HubError("could not read working tree")
        wrapped.__cause__ = OSError(errno.ENETDOWN, "network is down")
        self.assertTrue(network_commit._retry_error(wrapped, rid, True).details["retryWithSameRequestId"])
        existing = core.HubError("unreadable ref", code="repository_unavailable", committed=False, retryable=True)
        self.assertEqual(network_commit._retry_error(existing, rid, True).details["requestId"], rid)
        self.assertTrue(existing.details["retryWithSameRequestId"])
        hook = core.HubError("fatal: review policy denied: Input/output error", committed=False)
        self.assertIs(network_commit._retry_error(hook, rid, True), hook)
        self.assertEqual(hook.details, {"committed": False})

    def test_cifs_cannot_open_selected_file_reports_file_and_retries_after_recovery(self):
        detail = ('error: open("first.txt"): Invalid argument\n'
                  "error: unable to index file 'first.txt'\nfatal: adding files failed")
        args = {**self.args, "branch": "topic"}
        git = core._run_git

        def unavailable(path, *argv, **kwargs):
            if "add" in argv and kwargs.get("env", {}).get("GIT_INDEX_FILE"):
                return subprocess.CompletedProcess(argv, 128, b"", detail.encode())
            return git(path, *argv, **kwargs)

        # Exercise the worker protocol, Git journal and the real temporary
        # index. Only the failing Git add is replaced with the CIFS diagnostic.
        payload = {"args": args, "data": str(core.DATA_DIR), "registry": str(core.REGISTRY_FILE)}
        commands = io.TextIOWrapper(io.BytesIO((json.dumps(payload) + "\nG\n").encode()))
        replies = io.StringIO()
        with commands, patch.object(sys, "stdin", commands), patch.object(sys, "stdout", replies), \
                patch.object(core._git_extra, "admit_network_write", None, create=True), \
                patch.object(core, "_run_git", side_effect=unavailable):
            network_commit._work()
        response = json.loads(replies.getvalue().splitlines()[-1])
        self.assertNotIn('{"admit":true}', replies.getvalue())
        receipt = response["details"]
        self.assertEqual((receipt["code"], receipt["committed"], receipt["requestId"]),
                         ("repository_unavailable", False, args["request_id"]))
        self.assertEqual((receipt["files"], receipt["detail"]), (["first.txt"], detail))
        self.assertTrue(receipt["retryWithSameRequestId"])
        self.assertIn("requestId", receipt["hint"])
        self.assertEqual(self.git("for-each-ref", "refs/heads/topic"), "")
        self.assertEqual((self.repo / "first.txt").read_text(encoding="utf-8"), "first\n")
        recovered = core.network_commit(args)
        replay = core.network_commit(args)
        self.assertEqual(recovered["sha"], replay["sha"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.git("rev-list", "--count", "main..topic"), "1")
        self.assertEqual([note["sha"] for note in board.read(self.project)["entries"]], [recovered["sha"]])

    def test_network_loose_object_einval_preserves_original_git_diagnostic(self):
        rid = self.args["request_id"]
        detail = "warning: core.windowsAppendAtomically\nfatal: unable to write loose object file: Invalid argument"
        storage = core.HubError(detail)
        uncertain = network_commit._retry_error(storage, rid, True)
        self.assertEqual(uncertain.details, dict(code="commit_outcome_unknown", committed=None, requestId=rid,
                         retryWithSameRequestId=True, detail=detail))
        wrapped = network_commit._uncertain(rid)
        wrapped.__cause__ = storage
        self.assertEqual(network_commit._retry_error(wrapped, rid, True).details["detail"], detail)
        invalid = core.HubError("fatal: Invalid argument")
        self.assertIs(network_commit._retry_error(invalid, rid, True), invalid)
        cwd = core.HubError("fatal: Unable to read current working directory: Function not implemented")
        for admitted, code, committed in ((False, "repository_unavailable", False),
                                          (True, "commit_outcome_unknown", None)):
            mapped = network_commit._retry_error(cwd, rid, admitted)
            self.assertEqual(mapped.details, dict(code=code, committed=committed, requestId=rid,
                             retryWithSameRequestId=True, detail=str(cwd)))
        unc = core.HubError(r"fatal: cannot change to '\\server\share\repo': Invalid argument")
        self.assertEqual(network_commit._retry_error(unc, rid, True).details["detail"], str(unc))
        bad = core.HubError("fatal: cannot change to 'local': Invalid argument")
        self.assertIs(network_commit._retry_error(bad, rid, True), bad)
        for diagnostic in ("fatal: unable to write loose object file: Host is down",
                           "fatal: error when closing loose object file: Resource temporarily unavailable"):
            for admitted, code in ((False, "repository_unavailable"), (True, "commit_outcome_unknown")):
                mapped = network_commit._retry_error(core.HubError(diagnostic), rid, admitted)
                self.assertEqual((mapped.details["code"], mapped.details["detail"]), (code, diagnostic))

    def install_blocking_filter(self):
        entered, release = self.root / "filter-reading", self.root / "restore"
        script = self.root / "slow_filter.py"
        script.write_text("import sys, time\nfrom pathlib import Path\n"
                          f"Path({str(entered)!r}).touch()\n"
                          f"while not Path({str(release)!r}).exists(): time.sleep(0.05)\n"
                          "sys.stdout.buffer.write(sys.stdin.buffer.read())\n", encoding="utf-8")
        self.git("config", "filter.network-test.clean", shlex.join([Path(sys.executable).as_posix(), script.as_posix()]))
        self.git("config", "filter.network-test.required", "true")
        (self.repo / ".gitattributes").write_text("first.txt filter=network-test\n", encoding="utf-8")
        return entered, release

    def test_killed_client_releases_preparation_lock_while_filter_remains_blocked(self):
        entered, release = self.install_blocking_filter()
        args = {**self.args, "branch": "shared"}
        caller = ("import json, sys; from pathlib import Path; from hub import core; "
                  "core.DATA_DIR=Path(sys.argv[1]); core.REGISTRY_FILE=core.DATA_DIR/'hub.json'; "
                  "core.network_commit(json.loads(sys.argv[2]))")
        proc = subprocess.Popen([sys.executable, "-c", caller, str(core.DATA_DIR), json.dumps(args)],
                                cwd=core.ROOT, env={**os.environ, "PROJECT_HUB_NETWORK_COMMIT_TIMEOUT": "90"})
        try:
            end = time.monotonic() + 20
            while not entered.exists() and time.monotonic() < end:
                time.sleep(0.05)
            self.assertTrue(entered.exists())
            proc.kill()  # Simulate a hard-exited Agent, bypassing Python finally blocks.
            proc.wait(timeout=5)
            with push_lock.acquire(self.repo / ".git/project-hub-write.lock", wait=True, timeout=4):
                pass
            self.assertEqual(self.git("for-each-ref", "refs/heads/shared", "refs/project-hub/commit-requests"), "")
        finally:
            release.touch()
            proc.kill()
            proc.wait(timeout=5)
        original = core.network_commit(args)
        self.assertEqual(core.network_commit(args)["sha"], original["sha"])
        self.assertEqual(self.git("rev-list", "--count", "main..shared"), "1")

    def test_unresponsive_client_cannot_hold_checkout_lock_indefinitely(self):
        token = uuid.uuid4().hex
        payload = {"args": self.args, "registry": str(core.REGISTRY_FILE), "data": str(core.DATA_DIR),
                   "scratchToken": token, "waitSeconds": 8}
        with subprocess.Popen([sys.executable, "-m", "hub.network_commit"], cwd=core.ROOT,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=not core.WIN) as proc:
            group = network_commit._WorkerGroup(proc, token)
            try:
                proc.stdin.write((json.dumps(payload) + "\n").encode())
                proc.stdin.flush()
                # Keep both pipes open; the worker can only stop via its own timer.
                self.assertNotEqual(proc.wait(timeout=15), 0)
                self.assertEqual(proc.stdout.read().strip(), b'{"admit":true}')
            finally:
                if proc.poll() is None:
                    group.cancel()
                group.close()
        with push_lock.acquire(self.repo / ".git/project-hub-write.lock", wait=False):
            pass
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_running_legacy_client_can_commit_with_a_new_worker(self):
        payload = {"args": self.args, "registry": str(core.REGISTRY_FILE), "data": str(core.DATA_DIR)}
        with subprocess.Popen([sys.executable, "-m", "hub.network_commit"], cwd=core.ROOT,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=not core.WIN) as proc:
            proc.stdin.write((json.dumps(payload) + "\n").encode())
            proc.stdin.flush()
            self.assertEqual(proc.stdout.readline().strip(), b'{"admit":true}')
            proc.stdin.write(b"G\n")
            proc.stdin.flush()
            reply = json.loads(proc.stdout.readline())["success"]
            self.assertEqual(proc.wait(timeout=10), 0)
        self.assertTrue(reply["board"]["recorded"])
        self.assertEqual(reply["sha"], self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("rev-list", "--count", self.base + "..main"), "1")

    def test_busy_checked_out_finalizer_returns_sha_and_frees_the_original_retry_slot(self):
        slot = network_commit._slot_path(self.args)
        finish_slot = slot.with_name(f"finalizer-{int(slot.stem) % network_commit._FINALIZER_SLOTS}.lock")
        board_file = board.path_for(self.project)
        with board.file_lock(board_file):
            with ThreadPoolExecutor(max_workers=1) as pool, patch.dict(os.environ, {"PROJECT_HUB_NETWORK_COMMIT_TIMEOUT": "10"}):
                future = pool.submit(core.network_commit, self.args)
                end = time.monotonic() + 10
                while time.monotonic() < end:
                    try:
                        with push_lock.acquire(finish_slot, wait=False):
                            pass
                    except push_lock.PushBusy:
                        break
                    time.sleep(0.05)
                else:
                    self.fail("the confirmed commit never reached its bounded finalizer")
                # The original worker remains blocked on the board, yet its request
                # slot and the repository-wide writer lock have both been released.
                with push_lock.acquire(slot, wait=True, timeout=2), \
                        push_lock.acquire(self.repo / ".git/project-hub-write.lock", wait=False):
                    pass
                second = core.network_commit(self.args)
                original = future.result(timeout=12)
            self.assertEqual(original["sha"], second["sha"])
            self.assertTrue(second["board"]["pending"])
            self.assertTrue(original["board"]["pending"])
            self.assertTrue(original["committed"])
        with push_lock.acquire(finish_slot, wait=True, timeout=30):
            pass
        recovered = core.network_commit(self.args)
        self.assertTrue(recovered["board"]["recorded"])
        self.assertEqual(self.git("rev-list", self.base + "..main"), recovered["sha"])
        self.assertEqual([n["sha"] for n in board.read(self.project)["entries"]], [recovered["sha"]])

    def test_blocked_private_git_add_is_cancelled_before_another_agent_writes(self):
        entered, release = self.install_blocking_filter()
        args = {**self.args, "branch": "shared"}
        lock = self.repo / ".git/project-hub-write.lock"
        try:
            with ThreadPoolExecutor(max_workers=1) as pool, patch.dict(os.environ, {"PROJECT_HUB_NETWORK_COMMIT_TIMEOUT": "12"}):
                attempt = pool.submit(core.network_commit, args)
                end = time.monotonic() + 12
                while not entered.exists() and time.monotonic() < end:
                    time.sleep(0.05)
                self.assertTrue(entered.exists(), "Git never entered the blocking private-index operation")
                with self.assertRaises(push_lock.PushBusy), push_lock.acquire(lock, wait=False):
                    self.fail("preparation must still be serialized while its worker is alive")
                with self.assertRaises(core.HubError) as stopped:
                    attempt.result(timeout=15)
            self.assertEqual((stopped.exception.details["code"], stopped.exception.details["committed"]),
                             ("repository_unavailable", False))
            with push_lock.acquire(lock, wait=True, timeout=2):
                pass
            self.assertEqual(self.git("for-each-ref", "refs/heads/shared", "refs/project-hub/commit-requests"), "")
            self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
            (self.repo / "second.txt").write_text("concurrent\n", encoding="utf-8")
            other = core.network_commit({**args, "files": ["second.txt"], "request_id": "other-request"})
        finally:
            release.touch()
        recovered = core.network_commit(args)
        self.assertEqual(self.git("rev-list", "--reverse", "main..shared").splitlines(), [other["sha"], recovered["sha"]])
        # A complete old receipt can be returned without asking permission to
        # mutate the checkout, journal or branch. No grant is supplied here.
        payload = {"args": args, "data": str(core.DATA_DIR), "registry": str(core.REGISTRY_FILE)}
        commands = io.TextIOWrapper(io.BytesIO((json.dumps(payload) + "\n").encode()))
        replies = io.StringIO()
        with commands, patch.object(sys, "stdin", commands), patch.object(sys, "stdout", replies), \
                patch.object(core._git_extra, "admit_network_write", None, create=True):
            network_commit._work()
        replay = json.loads(replies.getvalue())["success"]
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["sha"], recovered["sha"])
        self.assertEqual({n["sha"] for n in board.read(self.project)["entries"]}, {other["sha"], recovered["sha"]})

    def test_timed_out_queued_worker_never_starts_on_reconnect(self):
        with core._repository_write_lock(str(self.repo)), patch.dict(os.environ, {"PROJECT_HUB_NETWORK_COMMIT_TIMEOUT": "1"}):
            start = time.monotonic()
            with self.assertRaises(core.HubError) as stopped:
                core.network_commit(self.args)
            self.assertLess(time.monotonic() - start, 5)
            self.assertEqual((stopped.exception.details["code"], stopped.exception.details["committed"]),
                             ("repository_unavailable", False))
        time.sleep(0.25)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("for-each-ref", "refs/project-hub/commit-requests"), "")
        receipt = core.network_commit(self.args)
        self.assertEqual(receipt["sha"], self.git("rev-parse", "HEAD"))

    def test_worker_exiting_without_receipt_reports_exit_code_and_preserves_request(self):
        popen = subprocess.Popen
        script = """import sys
sys.stdin.buffer.readline()
if sys.argv[1] == 'admitted':
    print('{"admit":true}', flush=True)
    assert sys.stdin.buffer.readline() == b'G\\n'
print('private worker diagnostic', file=sys.stderr)
sys.exit(int(sys.argv[2]))
"""
        for admitted, code in ((False, 37), (False, 0), (True, 38)):
            with self.subTest(admitted=admitted, exit_code=code):
                def launch(argv, **options):
                    self.assertEqual(argv[1:], ["-m", "hub.network_commit"])
                    phase = "admitted" if admitted else "preparing"
                    return popen([argv[0], "-c", script, phase, str(code)], **options)

                with patch.object(subprocess, "Popen", side_effect=launch), self.assertRaises(core.HubError) as fault:
                    core.network_commit(self.args)
                details = fault.exception.details
                self.assertEqual(details["code"], "commit_outcome_unknown" if admitted else "network_worker_failed")
                self.assertIs(details["committed"], None if admitted else False)
                self.assertEqual(details["workerExitCode"], code)
                self.assertEqual(details["requestId"], self.args["request_id"])
                self.assertTrue(details["retryWithSameRequestId"])
                self.assertNotIn("private worker diagnostic", str(fault.exception) + str(details))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        success = core.network_commit(self.args)
        self.assertEqual(core.network_commit(self.args)["sha"], success["sha"])
        self.assertEqual(self.git("rev-list", "--count", self.base + "..HEAD"), "1")

    def test_admitted_writer_survives_timeout_and_original_id_recovers_once(self):
        release = self.root / "reconnect"
        entered = self.root / "hook-running"
        hook = self.repo / ".git/hooks/post-commit"
        hook.write_bytes(("#!/bin/sh\ntouch " + shlex.quote(entered.as_posix()) +
                          "\nuntil test -f " + shlex.quote(release.as_posix()) +
                          "; do sleep 0.05; done\n").encode())
        hook.chmod(0o700)
        slot = network_commit._slot_path(self.args)
        finish_slot = slot.with_name(f"finalizer-{int(slot.stem) % network_commit._FINALIZER_SLOTS}.lock")

        def join_finalizer():
            with push_lock.acquire(finish_slot, wait=True, timeout=45):
                pass
        self.addCleanup(join_finalizer)
        try:
            # The client process exits immediately after returning the timeout
            # receipt while its isolated writer is still inside the real Git hook.
            caller = """import json, sys
from pathlib import Path
from hub import core
core.DATA_DIR = Path(sys.argv[1])
core.REGISTRY_FILE = core.DATA_DIR / 'hub.json'
try:
    core.network_commit(json.loads(sys.argv[2]))
except core.HubError as e:
    print(json.dumps(e.details))
    sys.exit(2)
"""
            proc = subprocess.run([sys.executable, "-c", caller, str(core.DATA_DIR), json.dumps(self.args)],
                                  cwd=core.ROOT, capture_output=True, timeout=20,
                                  env={**os.environ, "PROJECT_HUB_NETWORK_COMMIT_TIMEOUT": "6"})
            self.assertEqual(proc.returncode, 2, proc.stderr)
            stalled = json.loads(proc.stdout)
            self.assertEqual(stalled["code"], "commit_outcome_unknown")
            self.assertIsNone(stalled["committed"])
            # Admission may have completed just before timeout on a busy machine.
            # Observe actual publication before asserting the lost-receipt case.
            end = time.monotonic() + 30
            while not entered.exists() and time.monotonic() < end:
                time.sleep(0.05)
            self.assertTrue(entered.exists(), "detached writer never entered post-commit")
            self.assertNotEqual(self.git("rev-parse", "HEAD"), self.base)
            with patch.dict(os.environ, {"PROJECT_HUB_NETWORK_COMMIT_TIMEOUT": "0.2"}):
                with self.assertRaises(core.HubError) as still_writing:
                    core.network_commit(self.args)
            self.assertEqual(still_writing.exception.details["code"], "network_commit_busy")
        finally:
            release.touch()
            # Wait for the commit transaction. Its finalizer may still hold the
            # board lock while this retry verifies the original SHA from Git.
            with push_lock.acquire(slot, wait=True, timeout=45):
                pass
        replay = core.network_commit(self.args)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["sha"], self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("rev-list", "--count", self.base + "..main"), "1")
        join_finalizer()
        self.assertEqual([row["sha"] for row in board.read(self.project)["entries"]], [replay["sha"]])
        self.assertFalse((self.repo / ".git/index.lock").exists())
