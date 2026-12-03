"""Recover one logical Agent commit across processes, worktrees and Hub data directories."""
from __future__ import annotations

import re
import subprocess

from . import commit_guard, core
from .commit_journal import RequestJournal as _Journal, uncertain


def validate(request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", request_id):
        raise core.HubError("requestId 需要 1 至 128 个 ASCII 字符，可使用 UUID。",
                            code="invalid_commit_request_id", committed=False)


def _finish_confirmed(journal, recovery, result, reply):
    """The native commit already returned its SHA. No branch writes are allowed here."""
    try:
        journal.save("done", result=result, recovery=recovery)
        return
    except (OSError, subprocess.SubprocessError, core.HubError) as exc:
        try:
            current = journal.read()
        except (OSError, subprocess.SubprocessError, core.HubError):
            current = None
        if current and current.get("phase") == "done":
            winner = current["result"]
            if winner.get("sha") == result["sha"] and winner.get("branch") == result["branch"]:
                reply["replayed"] = True
                return
        if current is not None and current.get("recovery") != recovery:
            raise uncertain(journal.request_id, requiresReview=True, candidateSha=result["sha"]) from exc
        reply["requestReceiptPending"] = True
        reply["requestReceiptError"] = {"message": str(exc), **getattr(exc, "details", {})}


def _resume_after_advance(path, journal, proof, files, tip):
    """Transplant only a proven unpublished, immutable delta. Never read current draft files."""
    before, sha = proof["beforeSha"], proof["candidateSha"]
    generation = commit_guard.advanced_generation(path, proof, tip)
    if commit_guard.is_ancestor(path, proof["branch"], sha, tip):
        return core._recovered_commit(proof, sha), proof
    try:
        conflicts = commit_guard.changed_files(path, before, tip, files, branch=proof["branch"], include_history=True)
    except (OSError, core.HubError) as exc:
        limit = isinstance(exc, core.HubError) and exc.details.get("reason") == "history_verification_limit"
        error = core._prepared_conflict(proof, "history_verification_limit" if limit else "target_unreadable", tip)
        error.details["detail"] = str(exc)
        raise error from exc
    if conflicts:
        error = core._prepared_conflict(proof, "overlapping_files", tip)
        error.details.update(conflictingFiles=conflicts, **commit_guard.conflict_details(path, before, tip, conflicts))
        raise error
    if core._commit_checkout(path, proof["branch"]):
        raise core._prepared_conflict(proof, "branch_checked_out", tip)
    raw = core._run_git(path, "cat-file", "commit", sha)
    header, separator, message = raw.stdout.partition(b"\n\n")
    lines = header.split(b"\n")
    if (raw.returncode or not separator or len(lines) != 4 or not lines[0].startswith(b"tree ") or
            lines[1] != b"parent " + before.encode() or not lines[2].startswith(b"author ") or
            not lines[3].startswith(b"committer ")):
        # In particular, changing a signed commit's parent would invalidate its signature.
        raise core._prepared_conflict(proof, "invalid_recovery", tip)
    merged = core._run_git(path, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z",
                           "--merge-base=" + before, tip, sha)
    if merged.returncode:
        error = core._prepared_conflict(proof, "target_changed" if merged.returncode == 1 else "target_unreadable", tip)
        error.details["detail"] = merged.stderr.decode("utf-8", "replace").strip() or f"git merge-tree 退出码 {merged.returncode}"
        raise error
    tree = merged.stdout.split(b"\0", 1)[0].strip()
    diff = ("diff-tree", "--raw", "--no-abbrev", "--no-renames", "--no-relative", "-r", "-z")
    original_delta = commit_guard.run_check(path, proof["branch"], before, tip, *diff, before, sha, "--").stdout
    replay_delta = commit_guard.run_check(path, proof["branch"], before, tip, *diff, tip, tree.decode("ascii"), "--").stdout
    if original_delta != replay_delta:
        error = core._prepared_conflict(proof, "target_changed", tip)
        error.details["detail"] = "将原快照放到新分支头后，实际文件差异与原候选不一致。"
        raise error
    content = b"\n".join([b"tree " + tree, b"parent " + tip.encode(), *lines[2:]]) + separator + message
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise core._prepared_conflict(proof, "invalid_recovery", tip) from None
    new_sha = core.git(path, "hash-object", "-w", "-t", "commit", "--stdin", input=text).strip()
    updated = {**proof, "beforeSha": tip, "candidateSha": new_sha, "refGeneration": generation, "created": False,
               "originalCandidateSha": proof.get("originalCandidateSha", sha)}
    receipt = journal.replace_candidate(proof, updated)
    try:
        result = core.reconcile_commit(path, updated, receipt=receipt)
    except core.HubError as exc:
        latest = exc.details.get("actualHead")
        if exc.details.get("reason") != "target_changed" or not latest:
            raise
        # A native writer advanced again after the new candidate was recorded.
        # Leave that candidate pending and distinguish a proven advance from a reset.
        commit_guard.advanced_generation(path, updated, latest)
        hint = "准备补交后分支再次向前推进。候选已保留，请用原编号和原参数重新核对。"
        raise core.HubError(hint, code="commit_outcome_unknown", reason="target_advanced_again", committed=None,
                            retryable=True, requiresReview=False, branch=proof["branch"], candidateSha=new_sha,
                            originalCandidateSha=updated["originalCandidateSha"], expectedHead=tip, actualHead=latest,
                            hint=hint) from exc
    return result, updated


def run(path, request_id, intent, submit, *, after_unlock=None, receipt_path=None):
    try:
        # A shared journal also covers sibling projects. The same relative path
        # in two different packages must never reuse the other package's receipt.
        prefix = core.git(path, "rev-parse", "--show-prefix").rstrip("\r\n")
        if prefix:
            intent = {**intent, "projectPrefix": prefix}
        journal = _Journal(receipt_path or path, request_id, intent)
        record = journal.read(restore_blocked=True)
        if getattr(core._git_extra, "admit_network_write", None):
            core._git_extra.pending_network_recovery = record.get("recovery")
    except (OSError, subprocess.SubprocessError, core.HubError) as exc:
        if isinstance(exc, core.HubError) and exc.details.get("code") in ("commit_request_mismatch", "commit_outcome_unknown"):
            raise
        raise uncertain(request_id) from exc
    if record.get("phase") == "done":
        result = record["result"]
        if getattr(core._git_extra, "admit_network_write", None) and result.get("sha") and result.get("branch"):
            # Older checked-out receipts retained the SHA but no recovery token.
            branch = result["branch"]
            proof = record.get("recovery") or {"ref": "refs/heads/" + branch, "branch": branch,
                                               "beforeSha": None, "candidateSha": result["sha"]}
            core._verify_historical_receipt(path, proof, result["sha"], None)
        return {**result, "requestId": request_id, "replayed": True}
    recovery = record.get("recovery")
    prepared = None

    def before_publish(proof):
        nonlocal recovery, prepared
        prepared = journal.start_publication(proof)
        recovery = proof
        return prepared

    try:
        resuming = record.get("phase") in ("publishing", "published")
        try:
            if resuming:
                if record.get("resumeCandidate"):
                    prepared = journal.prepared(recovery, record.get("publishedOid"))
                result = core.reconcile_commit(path, recovery, receipt=prepared)
            else:
                result = submit(before_publish)
        except core.HubError as exc:
            if (prepared and intent.get("files") and recovery["beforeSha"] and
                    exc.details.get("reason") == "target_changed" and exc.details.get("actualHead")):
                result, recovery = _resume_after_advance(path, journal, recovery, intent["files"], exc.details["actualHead"])
            else:
                if not resuming and recovery is not None and exc.details.get("committed") is False:
                    journal.save("ready")
                    recovery = None
                raise
        if prepared or record.get("phase") == "published":
            # Both refs were updated together, or the original candidate was
            # independently observed on the target branch. A published receipt is
            # terminal: replays check branch evidence and never write a third object.
            if result["sha"] != recovery["candidateSha"]:
                raise uncertain(request_id)
            if record.get("phase") == "published":
                result["replayed"] = True
            return {**result, "requestId": request_id}
        if recovery and result.get("sha"):
            # Keep the publishing proof while a verified native commit's final
            # receipt CAS runs without the repository-wide write lock.
            reply = {**result, "requestId": request_id}
            if record.get("phase") == "publishing":
                reply["replayed"] = True
            def finish():
                _finish_confirmed(journal, recovery, result, reply)
            if after_unlock is None:
                finish()
            else:
                after_unlock(finish)
            return reply
        journal.save("done", result=result)
    except (OSError, subprocess.SubprocessError, core.HubError) as exc:
        if isinstance(exc, core.HubError) and exc.details.get("code") == "commit_outcome_unknown":
            exc.details.update(requestId=request_id, retryWithSameRequestId=True)
            raise
        if recovery is not None:
            raise uncertain(request_id, branch=recovery.get("branch"), candidateSha=recovery.get("candidateSha")) from exc
        raise
    return {**result, "requestId": request_id}
