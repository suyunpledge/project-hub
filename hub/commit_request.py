"""Recover one logical Agent commit across processes, worktrees and Hub data directories."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess

from . import core


def validate(request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", request_id):
        raise core.HubError("requestId 需要 1 至 128 个 ASCII 字符，可使用 UUID。",
                            code="invalid_commit_request_id", committed=False)


def uncertain(request_id, **details):
    return core.HubError("提交结果待核实。恢复连接后，请使用同一 requestId 和原参数重试。",
                         code="commit_outcome_unknown", committed=None, requestId=request_id,
                         retryWithSameRequestId=True, **details)


def _encode(obj):
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


class _Journal:
    def __init__(self, path, request_id, intent):
        self.path = path
        self.request_id = request_id
        self.fingerprint = hashlib.sha256(_encode(intent).encode()).hexdigest()
        key = hashlib.sha256(request_id.encode()).hexdigest()
        self.ref = "refs/project-hub/commit-requests/" + key[:2] + "/" + key[2:]
        self.oid = None

    def read(self):
        entry = core.git(self.path, "for-each-ref", "--format=%(objectname) %(refname)", self.ref).strip()
        if not entry:
            return {}
        oid, _, name = entry.partition(" ")
        if name != self.ref:
            raise uncertain(self.request_id)
        try:
            contents = core.git(self.path, "cat-file", "-p", oid)
            header = ""
            if contents.startswith("object "):  # Annotated tag keeping an unconfirmed candidate reachable.
                header, _, contents = contents.partition("\n\n")
            state = json.loads(contents)
            if state["version"] != 1 or state["phase"] not in ("ready", "publishing", "published", "done"):
                raise ValueError("unknown commit receipt format")
            if state["phase"] in ("publishing", "published") and not isinstance(state.get("recovery"), dict):
                raise ValueError("missing publication evidence")
            if state["phase"] == "done" and not isinstance(state.get("result"), dict):
                raise ValueError("missing commit result")
            if header:
                published = state.get("publishedOid")
                target = published or state["recovery"]["candidateSha"]
                kind = "tag" if published else "commit"
                if not header.startswith(f"object {target}\ntype {kind}\n"):
                    raise ValueError("receipt target differs from its recorded object")
            if state["fingerprint"] != self.fingerprint:
                raise core.HubError("此 requestId 已绑定另一组提交参数，请核对原请求。",
                                    code="commit_request_mismatch", requestId=self.request_id)
        except (ValueError, TypeError, KeyError) as exc:
            raise uncertain(self.request_id) from exc
        self.oid = oid
        return state

    def blob(self, phase, **fields):
        record = {"version": 1, "fingerprint": self.fingerprint, "phase": phase, **fields}
        candidate = fields.get("recovery", {}).get("candidateSha")
        if candidate:
            # Git GC does not traverse SHA strings inside JSON blobs. A pending
            # tag keeps the captured commit (and its original files) reachable.
            published = fields.get("publishedOid")
            target, kind = (published, "tag") if published else (candidate, "commit")
            tag = (f"object {target}\ntype {kind}\ntag project-hub-request\n"
                   "tagger Project Hub <hub@localhost> 1 +0000\n\n" + _encode(record) + "\n")
            return core.git(self.path, "mktag", input=tag).strip()
        return core.git(self.path, "hash-object", "-w", "--stdin", input=_encode(record)).strip()

    def prepared(self, proof, published=None):
        if proof.get("candidateSha"):
            return {"receiptRef": self.ref, "pendingOid": self.oid,
                    "doneOid": published or self.blob("published", recovery=proof)}

    def save(self, phase, **fields):
        oid = self.blob(phase, **fields)
        # A disconnected client may lose its shared lock. Atomically compare the
        # receipt ref too, so a late writer cannot reset another client's result.
        core._begin_repository_mutation()
        result = core._run_git(self.path, "update-ref", "--no-deref", self.ref, oid, self.oid or "0" * len(oid))
        if result.returncode:
            locked = core._git_lock_error(result.stderr, requestId=self.request_id)
            if locked:
                raise locked
            raise uncertain(self.request_id)
        self.oid = oid


def _finish_confirmed(journal, recovery, result, reply):
    """The native commit already returned its SHA. No branch writes are allowed here."""
    try:
        journal.save("done", result=result)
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


def run(path, request_id, intent, submit, *, after_unlock=None, receipt_path=None):
    try:
        # A shared journal also covers sibling projects. The same relative path
        # in two different packages must never reuse the other package's receipt.
        prefix = core.git(path, "rev-parse", "--show-prefix").rstrip("\r\n")
        if prefix:
            intent = {**intent, "projectPrefix": prefix}
        journal = _Journal(receipt_path or path, request_id, intent)
        record = journal.read()
    except (OSError, subprocess.SubprocessError, core.HubError) as exc:
        if isinstance(exc, core.HubError) and exc.details.get("code") in ("commit_request_mismatch", "commit_outcome_unknown"):
            raise
        raise uncertain(request_id) from exc
    if record.get("phase") == "done":
        return {**record["result"], "requestId": request_id, "replayed": True}
    recovery = record.get("recovery")
    prepared = None

    def before_publish(proof):
        nonlocal recovery, prepared
        # Prepare immutable objects before admission. The pending tag keeps the
        # published tag and its candidate reachable across out-of-band Git GC.
        candidate = bool(proof.get("candidateSha"))
        fields = {"publishedOid": journal.blob("published", recovery=proof)} if candidate else {}
        journal.save("publishing", recovery=proof, resumeCandidate=candidate, **fields)
        recovery = proof
        prepared = journal.prepared(proof, fields.get("publishedOid"))
        return prepared

    try:
        if record.get("phase") in ("publishing", "published"):
            if record.get("resumeCandidate"):
                prepared = journal.prepared(recovery, record.get("publishedOid"))
            # A captured commit object can finish its original guarded ref
            # transaction. Never rebuild a commit from the worktree on this path.
            result = core.reconcile_commit(path, recovery, receipt=prepared)
        else:
            try:
                result = submit(before_publish)
            except core.HubError as exc:
                if recovery is not None and exc.details.get("committed") is False:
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
