"""Ranked project lookup and code search across projects."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from . import core

# ---------------------------------------------------------------- project search


_BOUNDARIES = re.compile(
    r"(?<=[a-z\d])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|"
    r"(?<=[\u3400-\u9fff])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[\u3400-\u9fff])|[\W_]+"
)
_NAME_SEPARATORS = re.compile(r"[\s._-]+")


def _fold(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


@lru_cache(maxsize=4096)
def _parts(value: str) -> tuple[str, ...]:
    # Cache by field content so edits are visible immediately. Split before folding CamelCase.
    return tuple(p.casefold() for p in _BOUNDARIES.split(value) if p)


def _one_edit(word: str, candidate: str) -> bool:
    """One insertion, deletion, substitution, or adjacent transposition in a whole word."""
    if abs(len(word) - len(candidate)) > 1:
        return False
    if len(word) > len(candidate):
        word, candidate = candidate, word
    i = next((i for i, c in enumerate(word) if c != candidate[i]), len(word))
    if len(word) < len(candidate):
        return word[i:] == candidate[i + 1:]
    return word[i + 1:] == candidate[i + 1:] or (
        word[i:i + 2] == candidate[i:i + 2][::-1] and word[i + 2:] == candidate[i + 2:])


def _rank(project: dict, group_name: str, words: list[str], phrase: str, fuzzy: bool, *, product=""):
    # Keep individual labels separate: letters from unrelated tags must not form an acronym.
    fields = [("identity", value, 40) for value in (project["id"], project["name"])]
    fields.extend(("tag", tag, 28) for tag in project.get("tags", []))
    if product:
        fields.append(("product", product, 32))
    fields.extend([("group", group_name, 16), ("group", project["group"], 16),
                   ("description", project.get("description", ""), 10), ("path", project["path"].replace("\\", "/"), 5)])
    strict = [0] * len(words)
    close = [0] * len(words)
    phrase_bonus = 0
    for field, value, weight in fields:
        if not value:
            continue
        value = unicodedata.normalize("NFKC", value)
        folded = value.casefold()
        identity = field == "identity"
        named = identity or field in ("tag", "product")
        if field == "path" and folded == phrase:
            return 200, False
        if identity and folded == phrase:
            phrase_bonus = 100
        elif field == "product" and folded == phrase:
            phrase_bonus = max(phrase_bonus, 35)
        elif identity and _NAME_SEPARATORS.sub("", folded) == _NAME_SEPARATORS.sub("", phrase):
            phrase_bonus = max(phrase_bonus, 60)
        parts = _parts(value) if named or any(word in folded for word in words) else ()
        compact = _NAME_SEPARATORS.sub("", folded) if identity or field == "product" else ""
        initials = "".join(part[0] for part in parts) if named else ""
        for i, word in enumerate(words):
            points = 0
            if word == folded:
                points = weight + (45 if identity else 8)
            elif word in parts:
                points = weight + 8
            elif field == "product":
                if compact and compact == _NAME_SEPARATORS.sub("", word):
                    points = weight
            elif word in folded:
                # "api" at the middle of "rapid" is usually a different word. Short
                # Latin fragments still work at the beginning of a name component.
                short = len(word) <= 3 and word.isascii() and word.isalnum()
                if not short or (named and any(part.startswith(word) for part in parts)):
                    points = weight + (4 if folded.startswith(word) else 0)
            elif identity and len(word) >= 3:
                joined = _NAME_SEPARATORS.sub("", word)
                if len(joined) >= 3 and compact.startswith(joined):
                    points = weight
            if points:
                strict[i] = max(strict[i], points)
            elif fuzzy and not strict[i] and word.isascii() and word.isalnum():
                if len(word) >= 2 and initials.startswith(word):
                    close[i] = max(close[i], 18)
                elif len(word) >= 5 and named and any(_one_edit(word, p) for p in parts):
                    close[i] = max(close[i], 12)
    scores = [exact or approximate for exact, approximate in zip(strict, close)]
    if not all(scores):
        return None
    return sum(scores) + phrase_bonus, not all(strict)


def search_projects(query: str, group: str | None = None, tags: list[str] | None = None,
                    kind: str | None = None, missing: bool = False, fuzzy: bool = True) -> list[dict]:
    """Require every term, returning literal matches ahead of qualified acronym/typo matches."""
    reg = core.load_catalog()
    selected = core.find_group(reg, group) if group else None
    if group and not selected:
        alias = _fold(group.strip())
        matching = [g for g in reg["groups"] if alias in (_fold(g["id"]), _fold(g["name"]))]
        if len(matching) > 1:
            raise core.HubError(f"分组「{group}」匹配多个分组，请使用准确的分组 ID。")
        if not matching:
            raise core.HubError(f"找不到分组：{group}")
        selected = matching[0]
    groups = {g["id"]: g["name"] for g in reg["groups"]}
    phrase = _fold(query).strip().replace("\\", "/")
    words = list(dict.fromkeys(phrase.split()))
    required = {_fold(t.strip()) for t in tags or []}
    out = []
    eligible = []

    def include(p, score, is_fuzzy, **extra):
        exists = os.path.isdir(p["path"])
        if missing and exists:
            return
        if kind and (not exists or _fold(kind) not in core.detect(p["path"])["kinds"]):
            return
        item = {**p, "ref": "id:" + p["id"], "tags": p.get("tags", []), **extra,
                "groupName": groups.get(p["group"], p["group"]), "exists": exists,
                "score": score + (5 if p.get("pinned") else 0)}
        if is_fuzzy:
            item["fuzzy"] = True
        out.append(item)

    for p in reg["projects"]:
        if selected and selected["id"] != p["group"]:
            continue
        if required and not required.issubset(_fold(t) for t in p.get("tags", [])):
            continue
        group_name = groups.get(p["group"], p["group"])
        score, is_fuzzy = 0, False
        if phrase.startswith("id:"):
            if p["id"] != query.strip()[3:]:
                continue
            score = 150
        elif words:
            eligible.append(p)
            ranked = _rank(p, group_name, words, phrase, fuzzy)
            if ranked is None:
                continue
            score, is_fuzzy = ranked
        include(p, score, is_fuzzy)

    # Real projects often retain a historic checkout name after a rename.
    # Never expand an exact id, scan on a direct hit, or use guesses as write targets.
    if (eligible and not missing and not any(not p.get("fuzzy") for p in out)
            and any(len(w) >= (3 if w.isascii() else 2) for w in words)):
        from . import project_names
        matched = {}
        for p, label, source in project_names.candidates(eligible):
            ranked = _rank(p, groups.get(p["group"], p["group"]), words, phrase, False, product=label)
            if ranked and (p["id"] not in matched or ranked[0] > matched[p["id"]][1]):
                matched[p["id"]] = p, ranked[0], label, source
        out = [p for p in out if p["id"] not in matched]
        for p, score, label, source in matched.values():
            include(p, score, False, matchedName=label, matchSource=source)
    return sorted(out, key=lambda r: (bool(r.get("fuzzy")), -r["score"], r["id"]))


# ---------------------------------------------------------------- code search

MAX_HITS_PER_PROJECT = 200
SEARCH_TIMEOUT = 60


def _matcher(pattern, regex, ignore_case, whole_word):
    source = pattern if regex else re.escape(pattern)
    if regex and "[:" in source:
        # Keep the POSIX classes accepted by the original Git ERE search.
        classes = {"alnum": "A-Za-z0-9", "alpha": "A-Za-z", "ascii": r"\x00-\x7f",
                   "blank": r" \t", "cntrl": r"\x00-\x1f\x7f", "digit": "0-9",
                   "graph": r"\x21-\x7e", "lower": "a-z", "print": r"\x20-\x7e",
                   "punct": r"\x21-\x2f\x3a-\x40\x5b-\x60\x7b-\x7e", "space": r"\s",
                   "upper": "A-Z", "word": "A-Za-z0-9_", "xdigit": "A-Fa-f0-9"}
        inside = False
        def replace_class(token):
            nonlocal inside
            text = token[0]
            if text in ("[", "]"):
                inside = text == "["
            elif inside and text.startswith("[:"):
                return classes.get(text[2:-2], text)
            return text
        source = re.sub(r"\\.|\[:[a-z]+:\]|\[|\]", replace_class, source)
    if whole_word:
        # Keep global inline flags at the start of the expression when grouping alternatives.
        prefix = re.match(r"(?:\(\?[aiLmsux]+\))*", source)[0]
        source = prefix + r"(?u:(?<!\w))(?:" + source[len(prefix):] + r")(?u:(?!\w))"
    try:
        return re.compile(source, re.I if ignore_case else 0)
    except re.error as exc:
        raise core.HubError(f"正则表达式无效：{exc}") from exc


def _git_candidates(root, pattern, regex, ignore_case, globs):
    # Native Git quickly rejects files that cannot match. ASCII literals also occur
    # verbatim in GBK. For case-insensitive matching use an anchor without i/k/s:
    # Python also matches those ASCII letters against İ, ı, K and ſ.
    patterns = None
    # A run of Han characters is also an exact byte anchor, in either source encoding.
    han = max(re.findall(r"[\u3400-\u9fff]+", pattern), key=len, default="") if not regex else ""
    anchor = max(re.split("[iks]", pattern, flags=re.I), key=len) if ignore_case and not regex else pattern
    if han:
        needles = [han.encode(), b"\xff\xfe", b"\xfe\xff"]
        try:
            needles.append(han.encode("gbk"))
        except UnicodeEncodeError:
            pass
        patterns = b"\n".join(needles) + b"\n"
        args = ["grep", "--untracked", "--no-textconv", "-a", "-l", "-z", "-F", "-f", "-"]
    elif not regex and anchor and anchor.isascii() and anchor.isprintable():
        chars = []
        for ch in anchor:
            if ignore_case and ch.isalpha():
                chars.append("[" + ch.upper() + ch.lower() + "]")
            else:
                chars.append("\\" + ch if ch in r"\.^$[](){}*+?|" else ch)
        patterns = b"\n".join(["".join(chars).encode("ascii"), b"\xff\xfe", b"\xfe\xff"]) + b"\n"
        args = ["grep", "--untracked", "--no-textconv", "-a", "-l", "-z", "-E", "-f", "-"]
    else:
        args = ["ls-files", "-co", "--exclude-standard", "--deduplicate", "-z"]
    try:
        git_globs = [g if g.startswith(":") else ":(glob)" + (g if "/" in g else "**/" + g) for g in globs]
        result = subprocess.run(["git", "-C", root, *args, "--", *git_globs],
                                env={**os.environ, "LC_ALL": "C"}, input=patterns or b"",
                                capture_output=True, creationflags=core.NO_WINDOW, timeout=SEARCH_TIMEOUT)
    except FileNotFoundError:
        if os.path.exists(os.path.join(root, ".git")):
            raise core.HubError("找不到 Git，无法核对仓库的忽略规则")
        return _walk_candidates(root, globs)
    if result.returncode == 128 and b"not a git repository" in result.stderr:
        return _walk_candidates(root, globs)
    if result.returncode and not (args[0] == "grep" and result.returncode == 1):
        raise core.HubError(result.stderr.decode("utf-8", "replace").strip()[:300] or "无法读取 Git 搜索范围")
    return (os.fsdecode(path) for path in result.stdout.split(b"\0") if path)


def _glob_matches(parts, pattern):
    import fnmatch
    from functools import lru_cache
    if len(pattern) == 1:
        return fnmatch.fnmatchcase(parts[-1], pattern[0])

    @lru_cache(maxsize=None)
    def match(i, j):
        if j == len(pattern):
            return i == len(parts)
        if pattern[j] == "**":
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return i < len(parts) and fnmatch.fnmatchcase(parts[i], pattern[j]) and match(i + 1, j + 1)

    return match(0, 0)


def _walk_candidates(root, globs):
    patterns = [g.split("/") for g in globs]
    junction = getattr(os.path, "isjunction", os.path.islink)
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = sorted(d for d in subdirs if d not in core.SKIP_DIRS and d not in (".hg", ".svn", ".bzr")
                            and not (core.WIN and junction(os.path.join(directory, d))))
        for name in sorted(files):
            rel = os.path.relpath(os.path.join(directory, name), root).replace(os.sep, "/")
            if not patterns or any(_glob_matches(rel.split("/"), pat) for pat in patterns):
                yield rel


def _file_hits(path, rel, rx, limit, deadline):
    import io
    import stat
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        return []
    with open(path, "rb") as raw:
        sample = raw.peek(4096)
        if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
            encodings = ["utf-16"]
        elif b"\0" in sample:
            return []
        else:
            encodings = ["utf-8-sig", "gbk"]
        for encoding in encodings:
            found = []
            stream = io.TextIOWrapper(raw, encoding=encoding,
                                      errors="replace" if encoding == "gbk" else "strict")
            try:
                for n, line in enumerate(stream, 1):
                    if n % 512 == 0 and time.monotonic() >= deadline:
                        raise TimeoutError
                    line = line.rstrip("\r\n")
                    match = rx.search(line)
                    if match:
                        start = max(0, match.start() - 80) if match.start() >= 300 else 0
                        snippet = ("…" if start else "") + line[start:start + 300]
                        found.append({"file": rel, "line": n, "col": match.start() + 1, "text": snippet})
                        if len(found) == limit:
                            break
                return found
            except UnicodeDecodeError:
                pass
            finally:
                stream.detach()
            raw.seek(0)
    return []


def _grep_one(p, pattern, regex, ignore_case, globs, max_hits, whole_word=False):
    root = p["path"]
    res = {"id": p["id"], "ref": "id:" + p["id"], "name": p["name"], "path": root, "hits": [], "truncated": False}
    if not os.path.isdir(root):
        return {**res, "error": "目录不存在"}
    rx = _matcher(pattern, regex, ignore_case, whole_word)
    deadline = time.monotonic() + SEARCH_TIMEOUT
    unreadable = 0
    try:
        paths = _git_candidates(root, pattern, regex, ignore_case, globs)
        for rel in paths:
            if time.monotonic() >= deadline:
                raise TimeoutError
            try:
                # A tracked path may now go through a directory link outside the checkout.
                path = core.safe_join(root, rel)
                if os.path.islink(os.path.join(root, rel)):
                    continue
                hits = _file_hits(path, rel, rx, max_hits + 1 - len(res["hits"]), deadline)
            except FileNotFoundError:
                continue
            except TimeoutError:
                raise
            except (OSError, core.HubError):
                unreadable += 1
                continue
            res["hits"].extend(hits)
            if len(res["hits"]) > max_hits:
                res["hits"].pop()
                res["truncated"] = True
                break
        if unreadable:
            res["error"] = f"{unreadable} 个文件无法读取，结果可能不完整"
    except (TimeoutError, subprocess.TimeoutExpired):
        res["error"] = "搜索超时，结果可能不完整；请用文件通配或更具体的表达式缩小范围"
    except (core.HubError, OSError) as exc:
        res["error"] = str(exc)
    return res


def _grep_project(p, pattern, regex, ignore_case, globs, max_hits, whole_word):
    if not regex:
        return _grep_one(p, pattern, False, ignore_case, globs, max_hits, whole_word)
    # An expensive regular expression can hold Python's GIL inside one line.
    # Isolate it so that timeouts also work for this case and Hub keeps serving requests.
    args = [p, pattern, True, ignore_case, globs, max_hits, whole_word]
    try:
        proc = subprocess.run(core.worker_command("hub.search"), cwd=core.ROOT,
                              input=json.dumps(args).encode(), capture_output=True,
                              creationflags=core.NO_WINDOW, timeout=SEARCH_TIMEOUT)
        if proc.returncode == 0:
            return json.loads(proc.stdout)
        error = "搜索进程退出，结果不完整"
    except subprocess.TimeoutExpired:
        error = "正则搜索超时，请简化表达式或缩小文件范围"
    return {"id": p["id"], "ref": "id:" + p["id"], "name": p["name"], "path": p["path"],
            "hits": [], "truncated": False, "error": error}


def grep(pattern: str, projects: list[str] | None = None, group: str | None = None,
         tags: list[str] | None = None, regex: bool = False, ignore_case: bool = True,
         globs: list[str] | None = None, max_hits: int = 50, whole_word: bool = False) -> dict:
    """Search working files in parallel, with one matching and decoding policy."""
    if not pattern:
        raise core.HubError("请提供要搜索的内容")
    _matcher(pattern, regex, ignore_case, whole_word)
    globs = [g.replace("\\", "/") for g in globs or []]
    max_hits = max(1, min(int(max_hits), MAX_HITS_PER_PROJECT))
    if projects:
        registered = core.load_catalog()["projects"]
        selected = (core._resolve_project(registered, ref) for ref in projects)
        targets = list({p["id"]: p for p in selected}.values())
    else:
        targets = search_projects("", group, tags, fuzzy=False)
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(targets)))) as pool:
        results = list(pool.map(lambda p: _grep_project(p, pattern, regex, ignore_case, globs,
                                                        max_hits, whole_word), targets))
    hits = [r for r in results if r["hits"] or r.get("error")]
    hits.sort(key=lambda r: (-len(r["hits"]), r["id"]))
    return {"pattern": pattern, "projects": len(targets), "matched": sum(1 for r in hits if r["hits"]),
            "total": sum(len(r["hits"]) for r in hits), "seconds": round(time.monotonic() - t0, 2), "results": hits}


if __name__ == "__main__":
    sys.stdout.buffer.write(json.dumps(_grep_one(*json.load(sys.stdin.buffer)), ensure_ascii=True).encode())
