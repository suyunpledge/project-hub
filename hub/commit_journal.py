"""Durable request receipts and their Git reference transactions."""
import hashlib
import json
import subprocess

from . import core


def uncertain(request_id, **details):
    return core.HubError("提交结果待核实。恢复连接后，请使用同一 requestId 和原参数重试。",
                         code="commit_outcome_unknown", committed=None, requestId=request_id,
                         retryWithSameRequestId=True, **details)


def _encode(obj):
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


class RequestJournal:
    def __init__(self, path, request_id, intent):
        self.path = path
        self.request_id = request_id
        self.fingerprint = hashlib.sha256(_encode(intent).encode()).hexdigest()
        key = hashlib.sha256(request_id.encode()).hexdigest()
        suffix = "/" + key[:2] + "/" + key[2:]
        self.ref = "refs/project-hub/commit-requests" + suffix
        self.blocked_ref = "refs/project-hub/blocked-commit-requests" + suffix
        self.original_ref = "refs/project-hub/commit-originals" + suffix
        self.oid = None

    def _decode(self, oid):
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
        return state

    def read(self, *, restore_blocked=False):
        names = (self.ref, self.blocked_ref) if restore_blocked else (self.ref,)
        listing = core.git(self.path, "for-each-ref", "--format=%(objectname) %(refname)", *names)
        refs = {}
        for entry in listing.splitlines():
            oid, _, name = entry.partition(" ")
            if name not in names:
                raise uncertain(self.request_id)
            refs[name] = oid
        oid = refs.get(self.ref)
        if oid:
            state = self._decode(oid)
            self.oid = oid
            return state
        reserved = refs.get(self.blocked_ref)
        if not reserved:
            return {}
        state = self._decode(reserved)
        proof = state.get("recovery", {})
        if state["phase"] != "publishing" or not state.get("resumeCandidate") or not proof.get("candidateSha"):
            raise uncertain(self.request_id)
        # The reserved tag only pins the snapshot. Publishing still requires the
        # primary request ref and its normal Git lock, even on a different client.
        if getattr(core._git_extra, "admit_network_write", None):
            core._git_extra.pending_network_recovery = proof
        core._begin_repository_mutation()
        result = core._run_git(self.path, "update-ref", "--no-deref", self.ref, reserved, "0" * len(reserved))
        if result.returncode:
            locked = core._git_lock_error(result.stderr, requestId=self.request_id, branch=proof["branch"],
                                          candidateSha=proof["candidateSha"], snapshotRetained=True)
            if locked:
                raise locked
            winner = self.read()
            if winner:
                return winner
            raise uncertain(self.request_id)
        self.oid = reserved
        return state

    def _retain_blocked_candidate(self, oid, proof):
        # Never replace a competing request's reservation or its active .lock.
        result = core._run_git(self.path, "update-ref", "--no-deref", self.blocked_ref, oid, "0" * len(oid))
        if result.returncode:
            existing = core._commit_ref(self.path, self.blocked_ref)
            if not existing:
                return None
            proof = self._decode(existing).get("recovery", {})
        return proof if proof.get("candidateSha") else None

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
                if self.oid is None and phase == "publishing" and fields.get("resumeCandidate"):
                    retained = None
                    try:
                        retained = self._retain_blocked_candidate(oid, fields["recovery"])
                    except (OSError, subprocess.SubprocessError, core.HubError) as exc:
                        if isinstance(exc, core.HubError) and exc.details.get("code") == "commit_request_mismatch":
                            raise
                    evidence = {"snapshotRetained": None}
                    if retained:
                        evidence.update(snapshotRetained=True, candidateSha=retained["candidateSha"], branch=retained["branch"])
                    raise core._git_lock_error(result.stderr, requestId=self.request_id, **evidence)
                raise locked
            raise uncertain(self.request_id)
        self.oid = oid

    def start_publication(self, proof):
        # The pending tag pins both the candidate and its matching terminal receipt.
        candidate = bool(proof.get("candidateSha"))
        fields = {"publishedOid": self.blob("published", recovery=proof)} if candidate else {}
        self.save("publishing", recovery=proof, resumeCandidate=candidate, **fields)
        return self.prepared(proof, fields.get("publishedOid"))

    def replace_candidate(self, previous, updated):
        """Pin the original and replace the pending candidate in one guarded Git transaction."""
        tip, ref = updated["beforeSha"], updated["ref"]
        done = self.blob("published", recovery=updated)
        pending = self.blob("publishing", recovery=updated, resumeCandidate=True, publishedOid=done)
        original_sha = updated["originalCandidateSha"]
        anchored = core._commit_ref(self.path, self.original_ref)
        if anchored and anchored != original_sha:
            raise core._prepared_conflict(previous, "receipt_changed", tip)
        anchor = (f"verify {self.original_ref} {anchored}" if anchored
                  else f"create {self.original_ref} {original_sha}")
        transaction = (f"start\noption no-deref\nverify {ref} {tip}\n"
                       f"option no-deref\nupdate {self.ref} {pending} {self.oid}\n"
                       f"option no-deref\n{anchor}\nprepare\ncommit\n")
        core._begin_repository_mutation()
        result = core._run_git(self.path, "update-ref", "--stdin", input=transaction)
        if result.returncode:
            details = {"branch": previous["branch"], "candidateSha": previous["candidateSha"]}
            locked = core._git_lock_error(result.stderr, **details)
            if locked:
                raise locked
            raise uncertain(self.request_id, **details)
        self.oid = pending
        return self.prepared(updated, done)
