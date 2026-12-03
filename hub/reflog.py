"""Bounded, read-only evidence from Git's files-backend reflogs."""
import hashlib
import os
import re


TAIL_BYTES = 4096
MAX_ENTRY_BYTES = 65536
MAX_UPDATES = 8192
HISTORICAL_BYTES = 16 * 1024 * 1024
_OBJECT_ID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class InvalidLog(ValueError):
    """The visible log cannot prove the requested history."""


class HistoryLimitExceeded(InvalidLog):
    """The number of updates exceeds the automated recovery budget."""


def _tail(stream, end, limit):
    size = min(end, limit)
    stream.seek(end - size)
    data = stream.read(size)
    if len(data) != size:
        raise InvalidLog("reflog changed length while being read")
    return data


def _generation(stream, end):
    return ["reflog", end, hashlib.sha256(_tail(stream, end, TAIL_BYTES)).hexdigest()]


def generation(log_path):
    with open(log_path, "rb") as stream:
        return _generation(stream, stream.seek(0, os.SEEK_END))


def _entry(line, oid_length):
    header, _, action = line[:-1].partition(b"\t")
    fields = header.split(b" ", 2)
    if (not line.endswith(b"\n") or len(fields) != 3 or not fields[2]
            or any(len(value) != oid_length or not _OBJECT_ID.fullmatch(value) for value in fields[:2])):
        raise InvalidLog("incomplete or malformed reflog entry")
    return fields[0], fields[1], action


def _entries(stream, end, oid_length):
    # An append belongs to the next observation. A partial read cannot prove a transaction.
    remaining = end - stream.tell()
    while remaining > 0:
        line = stream.readline(min(MAX_ENTRY_BYTES, remaining))
        yield _entry(line, oid_length)
        remaining -= len(line)


def forward_updates(log_path, saved, before):
    """Read the suffix after a saved generation and prove all old/new IDs are linked."""
    if (not isinstance(saved, list) or len(saved) != 3 or saved[0] != "reflog"
            or type(saved[1]) is not int or saved[1] <= 0):
        raise InvalidLog("missing saved reflog generation")
    previous = before.encode("ascii")
    with open(log_path, "rb") as stream:
        end = stream.seek(0, os.SEEK_END)
        boundary = saved[1]
        if end < boundary:
            raise InvalidLog("reflog was truncated")
        tail = _tail(stream, boundary, TAIL_BYTES)
        if hashlib.sha256(tail).hexdigest() != saved[2] or not tail.endswith(b"\n"):
            raise InvalidLog("reflog prefix changed")
        # A long subject can fill the entire signature window. Read the rest of
        # that record to locate its IDs rather than interpreting subject text as a header.
        if boundary > len(tail) and b"\n" not in tail[:-1]:
            tail = _tail(stream, boundary, MAX_ENTRY_BYTES + 1)
            if boundary > len(tail) and b"\n" not in tail[:-1]:
                raise InvalidLog("reflog entry exceeds read limit")
        last = tail[:-1].rsplit(b"\n", 1)[-1] + b"\n"
        if len(last) > MAX_ENTRY_BYTES or _entry(last, len(previous))[1] != previous:
            raise InvalidLog("saved tip differs from reflog")
        updates = []
        for old, new, _ in _entries(stream, end, len(previous)):
            if old != previous:
                raise InvalidLog("reflog updates do not form a chain")
            if len(updates) == MAX_UPDATES:
                raise HistoryLimitExceeded()
            previous = new
            updates.append(new.decode("ascii"))
        return updates, _generation(stream, end)


def tip_after_receipt(log_path, sha, action):
    """Follow the recorded publication through subsequent moves, including legitimate resets."""
    wanted = sha.encode("ascii")
    expected = action.encode("utf-8") if action is not None else None
    previous = None
    with open(log_path, "rb") as stream:
        end = stream.seek(0, os.SEEK_END)
        start = max(0, end - HISTORICAL_BYTES)
        if start:
            stream.seek(start - 1)
            if stream.read(1) != b"\n":
                if not stream.readline(MAX_ENTRY_BYTES).endswith(b"\n"):
                    raise InvalidLog("reflog entry exceeds read limit")
        else:
            stream.seek(0)
        for old, new, message in _entries(stream, end, len(wanted)):
            if previous is not None:
                if old != previous:
                    raise InvalidLog("publication history is discontinuous")
                previous = new
            elif new == wanted and (message == expected if expected is not None else message.startswith(b"project-hub-")):
                previous = new
    if previous is None:
        raise InvalidLog("publication not found in bounded reflog")
    return previous.decode("ascii")
