"""目录分组、目录树比对、资源标题匹配与分块缓存。"""

from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
import time
import unicodedata
from array import array
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from functools import lru_cache

from library import (
    DEFAULT_STOPWORDS, SIMILARITY_LEVELS, YEAR_ONLY_RE, IndexDB, ScanCancelled,
    _CLOUD_TYPES, _directory_totals, human_size, is_noise_name, normalize_name,
    stopword_set,
)


def collect_dir_items(con, disk: dict, lib_idx: int, lib_name: str) -> list[dict]:
    src = {"idx": lib_idx, "name": lib_name, "disks": {disk["id"]: disk}}
    return [n for _, _, nodes in _iter_trees([src], connection=con)
            for n in nodes.values() if not n["excluded"] and not n["root"]]


def collect_all_dir_items(sources: list[dict], disk_filter=None, exclude=None) -> list[dict]:
    return [n for _, _, nodes in _iter_trees(sources, disk_filter, exclude)
            for n in nodes.values() if not n["excluded"] and n["candidate"]]


def _grams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def _fuzzy_label(a: str, b: str) -> tuple[str, int]:
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 4 and short in long:
        return "子串", 100
    return "相似", int(round(difflib.SequenceMatcher(None, a, b).ratio() * 100))


def find_duplicate_groups(items: list[dict], mode: str = "exact",
                          level: str = "适中", min_len: int = 3,
                          stopwords=None, scope: str = "cloud_local",
                          cross_disk: bool = True,
                          max_groups: int = 1000) -> list[dict]:
    """精确 / 模糊 两种匹配，返回按疑似重复组折叠后的只读线索。"""
    stop = stopword_set(DEFAULT_STOPWORDS if stopwords is None else stopwords)
    threshold = SIMILARITY_LEVELS.get(level, SIMILARITY_LEVELS["适中"])
    by_norm: dict[str, list[dict]] = {}
    for it in items:
        if is_noise_name(it["name"], min_len, stop):
            continue
        norm = it.get("norm") or normalize_name(it["name"])
        by_norm.setdefault(norm, []).append(it)

    def qualifies(members: list[dict]) -> bool:
        if len({(m["disk_key"], m["path"]) for m in members}) < 2:
            return False
        if cross_disk and len({m["disk_key"] for m in members}) < 2:
            return False
        if scope == "cloud_local":
            kinds = {m["kind"] for m in members}
            if not {"cloud", "local"}.issubset(kinds):
                return False
        return True

    def make_group(rep_norm: str, members: list[dict], label: str) -> dict:
        rep_name = by_norm[rep_norm][0]["name"]
        mem = []
        for m in members:
            d = dict(m)
            if m["norm"] == rep_norm:
                d["match"], d["score"] = "精确", 100
            else:
                kind, score = _fuzzy_label(m["norm"], rep_norm)
                d["match"], d["score"] = f"{kind} {score}%", score
            mem.append(d)
        mem.sort(key=lambda x: (x["kind"] != "cloud", x["disk_name"],
                                x["path"].casefold()))
        return {
            "rep": rep_name, "norm": rep_norm, "mode": label,
            "members": mem,
            "cloud_count": sum(1 for m in mem if m["kind"] == "cloud"),
            "local_count": sum(1 for m in mem if m["kind"] == "local"),
            "total_size": sum(int(m.get("size") or 0) for m in mem),
        }

    groups: list[dict] = []
    for norm, members in by_norm.items():
        if len(members) < 2 or not qualifies(members):
            continue
        groups.append(make_group(norm, members, "精确"))
    if mode == "exact":
        groups.sort(key=lambda g: (-len(g["members"]), g["rep"].casefold()))
        return groups[:max_groups]

    # 模糊：2-gram 倒排召回候选 → 子串 / 相似度判定 → 并查集合并成组
    norms = sorted(by_norm.keys())
    inv: dict[str, list[int]] = {}
    for i, n in enumerate(norms):
        for g in _grams(n):
            inv.setdefault(g, []).append(i)
    parent = list(range(len(norms)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    checked = 0
    for i, n in enumerate(norms):
        cand: set[int] = set()
        for g in _grams(n):
            lst = inv.get(g, [])
            if len(lst) <= 1200:      # 高频字组直接跳过，避免组合爆炸
                cand.update(lst)
        for j in cand:
            if j <= i:
                continue
            other = norms[j]
            short, long = (n, other) if len(n) <= len(other) else (other, n)
            if len(short) >= 4 and short in long:
                union(i, j)
            elif difflib.SequenceMatcher(None, n, other).ratio() >= threshold:
                union(i, j)
            checked += 1
        if checked > 500_000:
            break

    comps: dict[int, list[str]] = {}
    for i, n in enumerate(norms):
        comps.setdefault(find(i), []).append(n)
    for comp in comps.values():
        if len(comp) < 2:
            continue
        members = [m for n in comp for m in by_norm[n]]
        if not qualifies(members):
            continue
        rep_norm = max(comp, key=lambda n: (len(by_norm[n]), len(n)))
        groups.append(make_group(rep_norm, members, "模糊"))

    # 精确组可能已被更大的模糊组吸收：按成员路径集合去重
    seen: set[tuple] = set()
    unique = []
    for g in sorted(groups, key=lambda x: (x["mode"] != "精确",
                                           -len(x["members"]),
                                           x["rep"].casefold())):
        key = tuple(sorted((m["disk_key"], m["path"]) for m in g["members"]))
        if key in seen:
            continue
        seen.add(key)
        unique.append(g)
    return unique[:max_groups]


# ---------------------------------------------------------------------------
# 排除名单 / 整体文件夹比较 / 下载前查重
# ---------------------------------------------------------------------------

def _norm_path(path) -> str:
    return str(path or "").replace("/", "\\").rstrip("\\").casefold()


def _under_path(path, prefix) -> bool:
    """path 是否在 prefix 目录之下（含它自己）。"""
    p, q = _norm_path(path), _norm_path(prefix)
    return bool(q) and (p == q or p.startswith(q + "\\"))


def _disk_rule(src, disk):
    # 名称可编辑，id 和首次加入时间在换盘符、改名后不变。
    return {"kind": "disk", "lib": src["name"], "disk": disk["name"],
            "id": disk["id"], "added": disk.get("added_ts")}


def disk_excluded(exclude, lib_name, disk_name, disk=None) -> bool:
    for rule in exclude or ():
        if rule.get("kind") != "disk" or rule.get("lib") != lib_name:
            continue
        if disk is not None and "id" in rule:
            if rule["id"] == disk["id"] and rule.get("added") == disk.get("added_ts"):
                return True
        elif rule.get("disk") == disk_name:
            return True
    return False


def is_excluded(exclude, path) -> bool:
    return any(e.get("kind") == "dir" and _under_path(path, e.get("path"))
               for e in exclude or ())


def _excluded_paths(exclude, disk, root):
    paths = []
    for e in exclude or ():
        if e.get("kind") != "dir":
            continue
        path = e["path"]
        if e.get("serial") and disk.get("volume_serial"):
            if e["serial"] != disk["volume_serial"]:
                continue
            path = os.path.splitdrive(root)[0] + os.path.splitdrive(path)[1]
        paths.append(_norm_path(path))
    return paths


def _disk_root(disk):
    if disk.get("source_type") in _CLOUD_TYPES or disk["kind"] == "custom":
        return disk["name"]
    return disk.get("resolved_root") or disk.get("root") or ""


def _iter_trees(sources, disk_filter=None, exclude=None, connection=None, *, wanted=None):
    """按盘读取目录，整个子树排除一次，祖先的体量同步扣除。"""
    for src in sources:
        con = connection or src["db"].con
        for did, disk in src["disks"].items():
            key = src["idx"], int(did)
            if disk_filter is not None and key not in disk_filter:
                continue
            name = disk["name"]
            if disk_excluded(exclude, src["name"], name, disk):
                continue
            cloud = disk.get("source_type") in _CLOUD_TYPES or disk["kind"] == "custom"
            root = _disk_root(disk)
            excluded = _excluded_paths(exclude, disk, root)
            if any(_under_path(root, p) for p in excluded):
                continue
            nodes = {}
            rows = (con.execute("SELECT * FROM nodes WHERE disk=? AND is_dir=1", (did,))
                    if wanted is None else _title_dirs(con, did, wanted, root, excluded))
            for row in rows:
                r = dict(row)
                nodes[r["id"]] = {
                    "node_id": r["id"], "name": r["name"],
                    "norm": r.get("normalized_name") or normalize_name(r["name"]),
                    "parent": r["parent"], "children": [],
                    "size": r.get("dir_total_size"), "file_count": r.get("dir_file_count"),
                    "root": not r["parent"], "disk_key": key,
                    "kind": "cloud" if cloud else "local", "disk_name": name,
                    "lib_name": src["name"], "lib_idx": src["idx"],
                    "online": bool(src.get("primary", True) and disk.get("online")),
                    "excluded": True,
                }
            # 只读附加库也能用旧记录汇总，不能给它加列或写回数据。
            if not cloud and any(n["size"] is None or n["file_count"] is None
                                 for n in nodes.values()):
                totals = _directory_totals(con, did)
                for nid, n in nodes.items():
                    n["size"], n["file_count"] = totals[nid]
                del totals
            stack = []
            for n in nodes.values():
                if n["root"]:
                    stack.append(n)
                elif n["parent"] in nodes:
                    nodes[n["parent"]]["children"].append(n["node_id"])
            while stack:
                n = stack.pop()
                parent = nodes.get(n["parent"])
                if parent:
                    rel = parent["rel"]
                    n["rel"] = (rel + "\\" if rel else "") + n["name"]
                    n["depth"] = parent["depth"] + 1
                    n["path"] = os.path.join(root, n["rel"])
                else:
                    n["rel"], n["depth"], n["path"] = "", 0, root
                if excluded and _norm_path(n["path"]) in excluded:
                    if not cloud:
                        while parent:
                            parent["size"] -= n["size"]
                            parent["file_count"] -= n["file_count"]
                            parent = nodes.get(parent["parent"])
                    continue
                n["excluded"] = False
                n["candidate"] = not n["root"] or disk["kind"] == "folder"
                stack.extend(nodes[c] for c in n["children"])
            yield src, key, nodes


def collect_all_dir_trees(sources: list[dict], disk_filter=None, exclude=None) -> dict:
    return {key: nodes for _, key, nodes in _iter_trees(sources, disk_filter, exclude)}


def _subtree_names(trees, node):
    """按相对层级比较，避免不同章节下的同名“讲义”互相抵消。"""
    nodes = trees[node["disk_key"]]
    paths = Counter()
    stack = [(i, "") for i in node["children"]]
    while stack:
        i, prefix = stack.pop()
        n = nodes[i]
        if n["excluded"]:
            continue
        path = prefix + n["norm"]
        paths[path] += 1
        stack.extend((child, path + "\\") for child in n["children"])
    return paths


def compare_subtrees(trees, a: dict, b: dict) -> tuple[str, str]:
    ca, cb = a.get("file_count"), b.get("file_count")
    za, zb = a.get("size"), b.get("size")
    measurable = None not in (ca, cb, za, zb)
    if measurable:
        if not max(ca, cb):
            return "仅名称相同", "两个目录都没有收录文件"
        diff = []
        if abs(ca - cb) > max(ca, cb) * 0.03:
            diff.append(f"文件数 {ca:,} 对 {cb:,}")
        if abs(za - zb) > max(za, zb) * 0.05:
            diff.append(f"大小 {human_size(za)} 对 {human_size(zb)}")
        if diff:
            return "部分相同", "、".join(diff)
    sa, sb = _subtree_names(trees, a), _subtree_names(trees, b)
    if not measurable and not (sa and sb):
        return "仅名称相同", "缺少体量或子目录信息，请核对名称"
    detail = ""
    if sa or sb:
        overlap = sum((sa & sb).values()) / sum((sa | sb).values())
        detail = f"子目录重合 {overlap:.0%}"
        if not measurable:
            detail += "（只比了目录名字）"
        if overlap < (0.8 if measurable else 0.85):
            return "部分相同", detail
    if measurable:
        detail = f"约 {human_size(max(za, zb))}，{max(ca, cb):,} 个文件" + (
            "，" + detail if detail else "")
    return "基本相同", detail


def _folder_group(verdict: str, detail: str, members: list[dict]) -> dict:
    mem = []
    for m in members:
        d = dict(m)
        d["match"] = verdict
        d["score"] = {"基本相同": 100, "部分相同": 50}.get(verdict, 0)
        mem.append(d)
    mem.sort(key=lambda x: (x["kind"] != "cloud", x["disk_name"], x["path"]))
    names = {m["name"] for m in members}
    rep = members[0]["name"] if len(names) == 1 else \
        f"{members[0]['name']} ≈ {members[1]['name']}"
    return {
        "verdict": verdict, "detail": detail, "rep": rep,
        "norm": members[0]["norm"], "mode": "整体", "members": mem,
        "cloud_count": sum(1 for m in mem if m["kind"] == "cloud"),
        "local_count": sum(1 for m in mem if m["kind"] == "local"),
        "total_size": sum(int(m.get("size") or 0) for m in mem),
    }


def _near_names(names, threshold):
    """从稀有字组召回相近名字；只比较直接命中的两组，不做相似关系的传递合并。"""
    index = defaultdict(list)
    for name in names:
        for gram in _grams(name):
            bucket = index[gram]
            if len(bucket) <= 120:
                bucket.append(name)
    for name in names:
        grams = sorted(_grams(name), key=lambda g: (len(index[g]), g))
        candidates = set()
        for gram in grams[:3]:
            if len(index[gram]) <= 120:
                candidates.update(index[gram])
        digits = re.findall(r"\d+", name)
        for other in sorted(candidates):
            if (len(other), other) <= (len(name), name):
                continue
            if re.findall(r"\d+", other) != digits:
                continue
            if len(name) >= 4 and name in other:
                yield name, other
            elif (len(name) * 2 >= threshold * (len(name) + len(other))
                  and difflib.SequenceMatcher(None, name, other).ratio() >= threshold):
                yield name, other


def find_same_folders(trees: dict, level: str = "适中", min_len: int = 3,
                      stopwords=None, scope: str = "all", cross_disk: bool = True,
                      max_groups: int = 2000) -> list[dict]:
    """先找同名、近名和同体量的候选，再从上往下合并已被父组覆盖的线索。"""
    stop = stopword_set(DEFAULT_STOPWORDS if stopwords is None else stopwords)
    threshold = SIMILARITY_LEVELS.get(level, SIMILARITY_LEVELS["适中"])
    names, volumes = defaultdict(list), defaultdict(list)
    for nodes in trees.values():
        for n in nodes.values():
            if n["excluded"] or not n["candidate"]:
                continue
            if not is_noise_name(n["name"], min_len, stop):
                base = re.sub(r"(?:副本|拷贝|copy|备份|完结|完整版)$", "", n["norm"])
                names[base or n["norm"]].append(n)
            # 父目录改过名时，体量和多层结构仍能提供独立线索。
            if (n["size"] and n["file_count"] >= 2 and len(n["children"]) >= 2
                    and sum(not nodes[i]["excluded"] for i in n["children"]) >= 2
                    and n["norm"] not in stop and not YEAR_ONLY_RE.match(n["name"])):
                volumes[n["size"], n["file_count"]].append(n)

    def can_pair(a, b):
        if cross_disk and a["disk_key"] == b["disk_key"]:
            return False
        if scope == "cloud_local" and a["kind"] == b["kind"]:
            return False
        if a["disk_key"] == b["disk_key"] or (
                a["lib_idx"] == b["lib_idx"] and a["kind"] == b["kind"] == "local"
                and a["online"] and b["online"]):
            return not (_under_path(a["path"], b["path"]) or _under_path(b["path"], a["path"]))
        return True

    proposals = []

    def compare_bucket(bucket, *, rename=False, left=None):
        if len(bucket) < 2:
            return
        if cross_disk and len({m["disk_key"] for m in bucket}) == 1:
            return
        if scope == "cloud_local" and len({m["kind"] for m in bucket}) == 1:
            return
        # 先将体量接近的放在一起。高频同名目录不生成 N² 条两两差异。
        ordered = sorted(bucket, key=lambda m: (m["size"] is None, m["size"] or 0,
                                               m["file_count"] or 0, m["depth"], m["path"]))
        clusters = []
        unmatched = []
        for m in ordered:
            for group in reversed(clusters[-24:]):
                ref = group[0]
                if not can_pair(ref, m):
                    continue
                if left is not None and (id(ref) in left) == (id(m) in left):
                    continue
                if rename and (ref["norm"] == m["norm"] or
                               len(_subtree_names(trees, ref)) < 2):
                    continue
                verdict, detail = compare_subtrees(trees, ref, m)
                if verdict == "基本相同":
                    group.append(m)
                    break
            else:
                clusters.append([m])
        for group in clusters:
            if len(group) > 1:
                proposals.append(group)
            elif not rename:
                unmatched.append(group[0])
        if rename:
            return
        # 差异只保留一个能核对的参照，避免几个常见名称占满窗口。
        refs = [g[0] for g in clusters if len(g) > 1]
        for i, m in enumerate(unmatched[:24]):
            for ref in refs[:24] + unmatched[i+1:i+25]:
                if not can_pair(ref, m):
                    continue
                if left is not None and (id(ref) in left) == (id(m) in left):
                    continue
                proposals.append([m, ref])
                break

    for bucket in names.values():
        compare_bucket(bucket)
    for bucket in volumes.values():
        if len(bucket) > 1 and len({n["norm"] for n in bucket}) > 1:
            compare_bucket(bucket, rename=True)
    for a, b in _near_names(names, threshold):
        if len(names[a]) + len(names[b]) <= 120:
            compare_bucket(names[a] + names[b], left={id(m) for m in names[a]})

    # 每条路径只在同一组祖先已经解释了这对副本时才折叠。
    # 另一个盘上独立存在的章节仍能作为线索保留。
    covered = defaultdict(set)
    seen, groups = set(), []
    weak_seen = set()
    proposals.sort(key=lambda g: (min(n["depth"] for n in g), max(n["depth"] for n in g),
                                  -len(g), -(g[0]["size"] or 0)))
    for bucket in proposals:
        members, used = [], set()
        for n in bucket:
            cur = n
            parents = set()
            while cur:
                parents.update(covered.get(id(cur), ()))
                cur = trees[n["disk_key"]].get(cur["parent"])
            if not parents.intersection(used):
                members.append(n)
                used.update(parents)
        if len(members) < 2:
            continue
        key = frozenset(map(id, members))
        if key in seen:
            continue
        seen.add(key)
        verdict, detail = compare_subtrees(trees, members[0], members[1])
        if verdict == "基本相同":
            for n in members:
                covered[id(n)].add(len(groups))
            if any(n["kind"] == "cloud" for n in members) and "只比了" not in detail:
                detail += "（网盘只比了目录名字）"
        else:
            # 若多个副本只是与同一外部目录名字相近，保留一个对照即可。
            pair = frozenset(("group", min(covered[id(n)])) if id(n) in covered
                             else ("node", id(n)) for n in members)
            if pair in weak_seen:
                continue
            weak_seen.add(pair)
        groups.append(_folder_group(verdict, detail, members))

    order = {"基本相同": 0, "部分相同": 1, "仅名称相同": 2}
    groups.sort(key=lambda g: (order[g["verdict"]], -g["total_size"], g["rep"].casefold()))
    return groups[:max_groups]


# -- 下载前查重：一行一个标题，分块检索，按需还原命中路径 --------------------

_URL_RE = re.compile(r"(?:https?\\?://|www\.|pan\.)\S+", re.I)
_UNIT_RE = re.compile(r"\d+(?:-\d+)?(?:年级|[堂课集章节部册期季级讲])")
_TITLE_NOISE = {"完结", "完", "完整版", "视频版", "最新版", "资源", "合集", "系列",
                "教程", "分享", "网盘", "下载", "百度网盘", "夸克网盘", "链接", "转存",
                "年级", "视频教程", "动画视频", "教学视频", "教学动画", "最新版来", "新版来了"}
_TITLE_SUFFIX = re.compile(r"(?:完结|全集|完整版|视频版|已完结|更新完毕)$")
_TITLE_DROP = re.compile(r"[\W_]+")
_TITLE_PART = re.compile(r"[A-Za-z]+|\d+(?:-\d+)?|[\u4e00-\u9fff]+")


def clean_title(text) -> str:
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = _URL_RE.sub(" ", t)
    t = re.sub(r"^(?:\s*\d{1,3}[.、)）]\s*|\s*(?:资源名称|名称|标题|链接|分享)[:：]\s*)", "", t)
    return re.sub(r"[^\w\-]+", " ", t).strip()


def _title_norm(text):
    t = unicodedata.normalize("NFKC", text).casefold()
    return _TITLE_SUFFIX.sub("", _TITLE_DROP.sub("", t))


def extract_keywords(text) -> list[str]:
    t = clean_title(text)
    keys = _UNIT_RE.findall(t)
    # 保留连续英文短语，避免把含撇号的片名拆成毫不相关的单词。
    keys.extend(re.findall(r"[A-Za-z]+(?:[ -]+[A-Za-z]+)+", t))
    for part in _TITLE_PART.findall(_UNIT_RE.sub(" ", t)):
        if len(part) < 2 or part in _TITLE_NOISE:
            continue
        keys.append(part)
    return list(dict.fromkeys(keys))


def keyword_queries(keys: list[str], cap: int = 96) -> list[str]:
    out = list(keys)
    for k in keys:
        if len(k) >= 5 and re.fullmatch(r"[\u4e00-\u9fff]+", k):
            for i in range(len(k) - 3):
                w = k[i:i + 4]
                if w not in out and w not in _TITLE_NOISE:
                    out.append(w)
        if len(out) >= cap:
            break
    return out[:cap]


def _title_plan(title):
    keys = extract_keywords(title)
    norm = _title_norm(clean_title(title))
    words = {}
    for word in keyword_queries(keys):
        q = _title_norm(word)
        if len(q) >= 2:
            words.setdefault(q, word)
    if len(norm) >= 2 and not words:
        words[norm] = title
    return {"title": title, "norm": norm, "keys": keys, "words": words, "hits": []}


def _score_title(plan, name, is_file=False):
    target = plan["norm"]
    exact = name == target
    matches = []
    for word, label in plan["words"].items():
        if word not in name:
            continue
        if word.isascii() and word.isalpha() and len(word) <= 3:
            if not re.search(r"(?<![a-z])" + word + r"(?![a-z])", name):
                continue
        if word[0].isdigit() and not re.search(r"(?<!\d)" + word + r"(?!\d)", name):
            continue
        matches.append((word, label))
    if not matches:
        if not exact:
            return
        matches.append((name, name))
    # 连续滑窗只按实际覆盖的字数计分，不把同一短语重复计作多条证据。
    spans = []
    for word, label in matches:
        start = name.index(word)
        spans.append((start, start + len(word), label))
    merged = []
    for start, end, label in sorted(spans, key=lambda s: (s[0], -s[1])):
        if merged and start < merged[-1][1]:
            a, b, _ = merged[-1]
            if end > b:
                merged[-1] = (a, end, name[a:end])
        else:
            merged.append((start, end, label))
    labels = [label for _, _, label in merged]
    if not exact and len(labels) == 1:
        label = labels[0]
        word = _title_norm(label)
        if word != target:
            if word.isdigit() or "年级" in word:
                return
            if word.isascii() and len(word) <= 4:
                # 避免用长标题中的 Day、PS 等单词匹配系统文件或无关的英文目录。
                if is_file or (len(word) < 4 and not label.isupper()):
                    return
                if word != name and name.isascii() and not re.fullmatch(word + r"\d+", name):
                    return
            elif len(word) < 4 and word != name and not _UNIT_RE.fullmatch(label):
                return
    ratio = round(100 * difflib.SequenceMatcher(None, target, name).ratio())
    score = sum(b - a for a, b, _ in merged) * 100 + ratio
    return {"match": "标题一致" if exact else "相似线索", "score": score,
            "ratio": ratio, "matched": labels}


_TITLE_BLOCK = 8192
_ASCII_DROP = str.maketrans("", "", "".join(chr(i) for i in range(128) if not chr(i).isalnum()))


def _title_blocks(con, did, custom):
    """每行一个规范名。带符号的 ID 区分文件和目录，不把数字 ID 混入检索文本。"""
    sql = "SELECT id,name,is_dir FROM nodes WHERE disk=?"
    if custom:
        sql += " AND is_dir=1"
    cursor = con.execute(sql + " ORDER BY parent,id", (did,))
    while rows := cursor.fetchmany(_TITLE_BLOCK):
        names, ids = [], array("q")
        for nid, name, is_dir in rows:
            if not is_dir:
                # 文件名不含路径；保留 .profile 这类没有扩展名的名称。
                stem, dot, _ = name.rpartition(".")
                if dot and stem.lstrip("."):
                    name = stem
            if name.isascii():
                name = name.lower().translate(_ASCII_DROP)
            else:
                name = _title_norm(name)
            names.append(name)
            ids.append(nid if is_dir else -nid)
        yield ids.tobytes(), ("\n".join(names) + "\n").encode("utf8")


def _title_stamp(db):
    # 主库可能还在 WAL 模式下打开，不能只看 .db 文件的修改时间。
    info = os.stat(db.path)
    try:
        wal = os.stat(str(db.path) + "-wal")
        pending = (wal.st_size, wal.st_mtime_ns) if wal.st_size else None
    except FileNotFoundError:
        pending = None
    return [1, info.st_ino, info.st_size, info.st_mtime_ns, pending]


def _cached_titles(cache, src, disk, tick):
    """按盘构建并同时检索。只有完整写完才提交；取消时不会留下截断的缓存。"""
    db, did = src["db"], disk["id"]
    if cache is None:
        for ids, names in _title_blocks(db.con, did, disk["kind"] == "custom"):
            tick("正在查找（未写入缓存）", disk, len(ids) // 8)
            yield ids, names
        return
    key = (src["cache_key"], did)
    stamp = json.dumps([src["stamp"], disk["added_ts"], disk["updated_ts"],
                        disk["name"], disk["total_nodes"]])
    ready = cache.execute("SELECT stamp FROM libraries WHERE lib=? AND disk=?", key).fetchone()
    if ready == (stamp,):
        for ids, names in cache.execute(
                "SELECT ids,names FROM blocks WHERE lib=? AND disk=? ORDER BY part", key):
            tick("正在查找", disk, len(ids) // 8)
            yield ids, names
        return

    with cache:
        cache.execute("DELETE FROM blocks WHERE lib=? AND disk=?", key)
        blocks = _title_blocks(db.con, did, disk["kind"] == "custom")
        for part, (ids, names) in enumerate(blocks):
            tick("正在建立标题缓存并查找", disk, len(ids) // 8)
            cache.execute("INSERT INTO blocks VALUES(?,?,?,?,?)", (*key, part, ids, names))
            yield ids, names
        cache.execute("INSERT OR REPLACE INTO libraries VALUES(?,?,?)", (*key, stamp))


def _title_matches(blocks, plans, check):
    """在整块文本中跳到下一条含关键词的名称，只为通过原打分规则的候选查路径。"""
    owners = defaultdict(set)
    for i, plan in enumerate(plans):
        for word in [plan["norm"], *plan["words"]]:
            owners[word].add(i)

    @lru_cache(maxsize=8192)
    def scores(name, is_file):
        possible = set()
        for word, indices in owners.items():
            if word in name:
                possible.update(indices)
        return [(i, score) for i in possible
                if (score := _score_title(plans[i], name, is_file)) is not None]

    hits = {}
    for raw_ids, raw_names in blocks:
        names = raw_names.decode("utf8")
        ids = memoryview(raw_ids).cast("q")
        # 先用字符串查找缩小正则。大量中英文混排关键词直接拼成大正则会明显拖慢预筛。
        words = [w for w in owners if w in names]
        if not words:
            continue
        pattern = re.compile("|".join(map(re.escape, words)))
        pos = row = 0
        while m := pattern.search(names, pos):
            start = max(pos, names.rfind("\n", pos, m.start()) + 1)
            end = names.index("\n", m.start())
            row += names.count("\n", pos, m.start())
            nid = ids[row]
            matches = scores(names[start:end], nid < 0)
            if matches:
                hits[nid] = matches
            row += 1
            pos = end + 1
        check()
    return hits


def _title_rows(con, did, ids):
    """按主键分批取记录，兼容 SQLite 旧版绑定参数上限。"""
    ids = list(ids)
    # 不让 SQLite 为一批 ID 改走 (disk,parent) 索引，导致每批都扫完整块盘。
    for i in range(0, len(ids), 800):
        batch = ids[i:i + 800]
        marks = ",".join("?" for _ in batch)
        yield from con.execute(f"SELECT * FROM nodes NOT INDEXED WHERE id IN ({marks}) AND disk=?",
                               (*batch, did))


def _title_dirs(con, did, wanted, root, excluded):
    # 排除项本身可能没有命中，但仍需从候选祖先的体量中扣除。
    pending = set(wanted)
    for path in excluded:
        if not _under_path(path, root):
            continue
        parents = [r[0] for r in con.execute(
            "SELECT id FROM nodes WHERE disk=? AND parent=0 AND is_dir=1", (did,))]
        for name in path[len(_norm_path(root)) + 1:].split("\\"):
            found = []
            for pid in parents:
                rows = con.execute("SELECT id,name FROM nodes WHERE disk=? AND parent=? "
                                   "AND is_dir=1", (did, pid))
                found.extend(nid for nid, child in rows if child.casefold() == name)
            parents = found
        pending.update(parents)
    seen = set()
    while pending:
        seen.update(pending)
        parents = set()
        for row in _title_rows(con, did, sorted(pending)):
            if row["parent"]:
                parents.add(row["parent"])
            yield row
        pending = parents - seen


def _search_title_disk(src, disk, plans, exclude, matches, check):
    did, con = disk["id"], src["db"].con
    key = src["idx"], did
    # 文件 ID 在检索块中记为负数，目录 ID 直接用于读取祖先链。
    wanted = {nid for nid in matches if nid > 0}
    files = {}
    for i, row in enumerate(_title_rows(con, did, (-nid for nid in matches if nid < 0))):
        if i % 800 == 0:
            check()
        files[row["id"]] = row["parent"], row["name"], row["size"]
        wanted.add(row["parent"])
    check()
    tree = next(_iter_trees([src], {key}, exclude, wanted=wanted), None)
    if tree is None:
        return
    nodes = tree[2]
    hits = [{} for _ in plans]

    def record(resource, nid, evidence=""):
        for i, score in matches[nid]:
            rid = resource["node_id"]
            old = hits[i].get(rid)
            if not old or (old["evidence"] and old["score"] < score["score"]):
                hits[i][rid] = dict(resource, **score, evidence=evidence)

    for nid, n in nodes.items():
        if nid in matches and not n["excluded"] and n["candidate"]:
            record(n, nid)
    # 按索引原顺序处理同分文件，目录名命中优先。
    for index, signed_id in enumerate(matches):
        if index % 512 == 0:
            check()
        if signed_id > 0:
            continue
        nid = -signed_id
        pid, name, size = files[nid]
        folder = nodes.get(pid)
        if not folder or folder["excluded"]:
            continue
        while not folder["root"] and (YEAR_ONLY_RE.fullmatch(folder["name"])
                                       or folder["name"] in DEFAULT_STOPWORDS):
            folder = nodes[folder["parent"]]
        if folder["root"]:
            folder = dict(folder, node_id=nid, name=name, size=size, file_count=1,
                          path=os.path.join(folder["path"], name))
        record(folder, signed_id, name)

    for plan, group in zip(plans, hits):
        # 课程目录命中时隐藏逐课文件，不把一节课算成一套课程。
        for hit in group.values():
            pid = hit["parent"]
            while hit["evidence"] and pid in nodes:
                if pid in group and not group[pid]["evidence"]:
                    break
                pid = nodes[pid]["parent"]
            else:
                plan["hits"].append(hit)


def _title_sources(sources, stack, cancel):
    """后台使用独立只读快照，避免同一次查找混用扫描更新前后的名称与路径。"""
    for src in sources:
        db = src["db"]
        if db.path == ":memory:":
            yield src
            continue
        reader = IndexDB(db.path, readonly=True)
        con = stack.enter_context(closing(reader.con))
        if cancel is not None:
            con.set_progress_handler(lambda: int(cancel.is_set()), 10000)
        stamp = _title_stamp(reader)
        con.execute("BEGIN")
        rows = {row["id"]: dict(row) for row in con.execute("SELECT * FROM disks")}
        disks = {did: dict(disk, **rows[did]) for did, disk in src["disks"].items()
                 if did in rows}
        yield dict(src, db=reader, disks=disks, stamp=stamp,
                   cache_key=os.path.normcase(os.path.abspath(db.path)))


def _title_cache(path, sources, stack):
    cache = stack.enter_context(closing(sqlite3.connect(path, timeout=2)))
    cache.executescript("""
        CREATE TABLE IF NOT EXISTS libraries(lib TEXT,disk INTEGER,stamp TEXT,
            PRIMARY KEY(lib,disk)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS blocks(lib TEXT,disk INTEGER,part INTEGER,ids BLOB,names BLOB,
            PRIMARY KEY(lib,disk,part)) WITHOUT ROWID;
    """)
    current = {(s["cache_key"], did) for s in sources for did in s["disks"]}
    stale = set(cache.execute("SELECT lib,disk FROM libraries")) - current
    if stale:
        with cache:
            cache.executemany("DELETE FROM blocks WHERE lib=? AND disk=?", stale)
            cache.executemany("DELETE FROM libraries WHERE lib=? AND disk=?", stale)
    return cache


def _run_title_search(sources, plans, exclude, progress, cancel):
    def check():
        if cancel is not None and cancel.is_set():
            raise ScanCancelled()

    def tick(stage, disk, count):
        nonlocal done, last
        check()
        done += count
        now = time.monotonic()
        if progress and now - last >= .15:
            progress(f"{stage} · {done:,} / {total:,} 条 · {disk['name']}")
            last = now

    check()
    sources = list(sources)
    primary = next((s["db"] for s in sources if not s["db"].readonly), None)
    done = last = 0
    with ExitStack() as stack:
        sources = list(_title_sources(sources, stack, cancel))
        cache = None
        if primary and all("cache_key" in src for src in sources):
            try:
                cache = _title_cache(str(primary.path) + ".titles.sqlite", sources, stack)
            except sqlite3.Error:
                if progress:
                    progress("无法打开标题缓存，本次直接查找索引。")
        disks = []
        for src in sources:
            for disk in src["disks"].values():
                if disk_excluded(exclude, src["name"], disk["name"], disk):
                    continue
                root = _disk_root(disk)
                if not any(_under_path(root, p) for p in _excluded_paths(exclude, disk, root)):
                    disks.append((src, disk))
        total = sum(d["total_nodes"] or 0 for _, d in disks)
        for src, disk in disks:
            check()
            with closing(_cached_titles(cache, src, disk, tick)) as blocks:
                matches = _title_matches(blocks, plans, check)
            if matches:
                tick("正在核对路径和大小", disk, 0)
                _search_title_disk(src, disk, plans, exclude, matches, check)
    check()


def search_titles(sources, text, exclude=None, limit=60, *, progress=None, cancel=None):
    """按标题分别排序，保留无命中的标题。文件只为所在的资源目录提供证据。"""
    plans = []
    for raw in text.splitlines():
        line = _URL_RE.sub("", raw).strip()
        if not line or re.match(r"^(?:提取码|分享链接|链接|密码|夸克网盘链接)\s*[:：]", line):
            continue
        if clean_title(line) not in _TITLE_NOISE and len(_title_norm(clean_title(line))) >= 2:
            plans.append(_title_plan(line))
    if not plans:
        return []
    try:
        _run_title_search(sources, plans, exclude, progress, cancel)
    except sqlite3.OperationalError as exc:
        if cancel is not None and cancel.is_set():
            raise ScanCancelled() from exc
        raise
    for plan in plans:
        hits = plan.pop("hits")
        plan["total"] = len(hits)
        plan["results"] = sorted(hits, key=lambda r: (
            r["match"] != "标题一致", -r["score"], bool(r["evidence"]), r["path"]))[:limit]
    return plans


def title_search(sources: list[dict], text: str, exclude=None, per_query: int = 60):
    plans = search_titles(sources, text, exclude, per_query)
    keys = [k for plan in plans for k in plan["keys"]]
    results = [dict(r, title=plan["title"]) for plan in plans for r in plan["results"]]
    return keys, results
