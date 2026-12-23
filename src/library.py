"""索引库、目录扫描、清单解析和报表导出。"""

from __future__ import annotations

import ctypes
import datetime
import os
import re
import sqlite3
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

APP_NAME = "硬盘索引库"
APP_VERSION = "3.1"
DB_VERSION = 2          # 扩展列与现有 v2 库兼容

BACKUP_WARN_DAYS = 90           # 备份日期超过这么多天标橙提醒
DEFAULT_STOPWORDS = ["新建文件夹", "备份", "资料", "图片", "视频", "音频",
                     "temp", "tmp", "新建文件夹 (2)"]
SIMILARITY_LEVELS = {"严格": 0.92, "适中": 0.84, "宽松": 0.74}
SETTINGS_NAME = "界面设置.json"
DEDUPE_SETTINGS_NAME = "查重设置.json"
YEAR_ONLY_RE = re.compile(r"^(?:19|20)\d{2}$")
_CLOUD_TYPES = ("custom_text",)

# 库文件默认跟 exe 放一起（exe 同级的「库」文件夹），整个文件夹搬走就能带着索引走。
# 只有在这儿写不进去（Program Files、只读目录、网盘同步目录等）时才退回本地 AppData。
PORTABLE_DB_DIRNAME = "库"
LOCAL_DB_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "DirIndexer")

_SYNC_HINTS = ("onedrive", "dropbox", "googledrive", "icloud", "nutstore",
               "坚果云", "百度网盘", "baidunetdisk", "微云", "weiyun")


def app_dir() -> str:
    """打包后使用 EXE 所在目录，源码运行时使用项目根目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return str(Path(__file__).resolve().parents[1])


def portable_db_dir() -> str:
    return os.path.join(app_dir(), PORTABLE_DB_DIRNAME)


def is_synced_dir(path: str) -> bool:
    """是不是网盘/同步目录：这类目录里放正在写的数据库，容易被同步锁坏。"""
    low = os.path.abspath(path).casefold()
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial", "DROPBOX"):
        known = os.environ.get(var)
        if known and low.startswith(os.path.abspath(known).casefold()):
            return True
    return any(hint in low for hint in _SYNC_HINTS)


def can_write_dir(path: str) -> bool:
    """真写一个临时文件来判断，比看权限位可靠（Windows 目录的只读位其实不拦新建）。"""
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write_probe")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except Exception:
        return False


def is_local_fixed_drive(path: str) -> bool:
    """GetDriveTypeW==3 才算本地固定盘。U 盘(2)、网络盘(4) 上不用 WAL 日志模式。"""
    try:
        root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
        return ctypes.windll.kernel32.GetDriveTypeW(root) == 3
    except Exception:
        return True


def db_path_note() -> str:
    """说明当前的库位置和选址原因。"""
    d = portable_db_dir()
    if is_synced_dir(d):
        return "软件所在目录在网盘同步盘里，库放这儿容易被同步坏，已改放本地。"
    if not can_write_dir(d):
        return "软件所在目录写不进去（权限或只读），库已改放本地。"
    return "库在软件旁边的「库」文件夹里，整个文件夹搬走能带着索引一起走。"


def default_db_path() -> str:
    d = portable_db_dir()
    if can_write_dir(d) and not is_synced_dir(d):
        return os.path.join(d, "index.db")
    return os.path.join(LOCAL_DB_DIR, "index.db")


RESULT_LIMIT = 500
TREE_PAGE = 200


class ScanCancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def human_size(num) -> str:
    if num is None:
        return "-"
    try:
        num = int(num)
    except (TypeError, ValueError):
        return "-"
    if num < 1024:
        return f"{num} B"
    value = float(num)
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        value /= 1024.0
        if value < 1024.0:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} EB"


def fmt_stamp(ts) -> str:
    if not ts:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "-"


def fmt_date(ts) -> str:
    """主列表「上次更新」只显示日期，精确到分钟的时间放悬停提示里（省列宽）。"""
    if not ts:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return "-"


def _entry_is_dir(entry) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def list_dir_entries(path):
    """文件夹在前、文件在后，各自按名称排序。"""
    dirs, files = [], []
    with os.scandir(path) as it:
        for entry in it:
            (dirs if _entry_is_dir(entry) else files).append(entry)
    key = lambda e: e.name.casefold()
    dirs.sort(key=key)
    files.sort(key=key)
    dirs.extend(files)
    return dirs


# ---------------------------------------------------------------------------
# 卷识别：用卷序列号认盘，不认盘符
# ---------------------------------------------------------------------------

def volume_info(root_path: str) -> dict:
    """返回 root_path 所在卷的 序列号 / 卷标 / 文件系统。
    Windows 只允许对卷根调用，所以先折算到 'C:\\' 这样的根。"""
    kernel32 = ctypes.windll.kernel32
    drive, _ = os.path.splitdrive(os.path.abspath(root_path))
    path = (drive + "\\") if drive else os.path.abspath(root_path)
    if not path.endswith(("\\", "/")):
        path += "\\"
    name_buf = ctypes.create_unicode_buffer(261)
    fs_buf = ctypes.create_unicode_buffer(261)
    serial = ctypes.c_ulong()
    max_len = ctypes.c_ulong()
    flags = ctypes.c_ulong()
    ok = kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(path), name_buf, 261, ctypes.byref(serial),
        ctypes.byref(max_len), ctypes.byref(flags), fs_buf, 261)
    if not ok:
        raise OSError(f"读不到卷信息：{path}")
    return {"serial": int(serial.value), "label": name_buf.value, "fs": fs_buf.value}


def logical_drives() -> list[str]:
    kernel32 = ctypes.windll.kernel32
    mask = kernel32.GetLogicalDrives()
    out = []
    for i in range(26):
        if mask & (1 << i):
            letter = chr(ord("A") + i)
            out.append(f"{letter}:\\")
    return out


def find_mount_by_serial(serial: int) -> str | None:
    """在所有已挂载的本地卷里找序列号匹配的那个，返回形如 'E:\\'。"""
    kernel32 = ctypes.windll.kernel32
    for root in logical_drives():
        try:
            if kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) == 4:  # 网络盘跳过，避免卡住
                continue
            if volume_info(root)["serial"] == serial:
                return root
        except OSError:
            continue
    return None


def volume_root_of(path: str) -> str:
    """把任意路径折算成所在卷的根，如 'E:\\'。"""
    drive, _ = os.path.splitdrive(os.path.abspath(path))
    return drive + "\\" if drive else ""


def volume_total_bytes(root: str) -> int:
    """卷总容量，用于给“认领”猜候选盘（同卷标 + 同容量最像）。"""
    free = ctypes.c_ulonglong()
    total = ctypes.c_ulonglong()
    free_total = ctypes.c_ulonglong()
    try:
        ctypes.windll.kernel32.GetDiskFreeSpaceExW(
            ctypes.c_wchar_p(root), ctypes.byref(free),
            ctypes.byref(total), ctypes.byref(free_total))
        return int(total.value)
    except Exception:
        return 0


def library_stamp(path):
    """只复用正常关闭后的库。仍有未合并的 WAL 或回滚日志时重新检查。"""
    path = Path(path)
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    for suffix in ("-wal", "-journal"):
        try:
            if Path(str(path) + suffix).stat().st_size:
                return None
        except FileNotFoundError:
            continue
    return [APP_VERSION, info.st_ino, info.st_size, info.st_mtime_ns]


def peek_library(path: str) -> dict:
    """只看一眼这个 .db 是不是本软件的库，不改文件、不建表。"""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise ValueError("找不到这个文件。")
    con = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
    try:
        names = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "nodes" not in names or "disks" not in names:
            raise ValueError("这不是硬盘索引库的库文件。")
        for table, required in (("nodes", {"id", "disk", "parent", "name", "is_dir", "size"}),
                                ("disks", {"id", "name", "kind", "root", "updated_ts"})):
            if not required.issubset(r[1] for r in con.execute(f"PRAGMA table_info({table})")):
                raise ValueError("索引库缺少必要字段。")
        ver = int(con.execute("PRAGMA user_version").fetchone()[0] or 0)
        return {
            "version": ver,
            "disks": int(con.execute("SELECT COUNT(*) FROM disks").fetchone()[0]),
            "nodes": int(con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]),
            "size": os.path.getsize(path),
        }
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 名称清洗 / 文本解析 / 卷空间读取
# ---------------------------------------------------------------------------

# 标准化时丢掉的常见分隔符（全角一并处理，NFKC 会把全角折成半角）
_NORM_DROP = set(" \t_－-—.·、，,。()（）[]【】{}｛｝+~!！")
_TREE_SYMBOLS = "├└│─"
_TREE_PREFIX_RE = re.compile(r"^[\s│├└─]*")
_PATH_SPLIT_RE = re.compile(r"[\\/]+")


def normalize_name(name: str) -> str:
    """查重用的标准化名称：全角折半角 → 小写 → 去掉常见分隔符与空白。"""
    s = unicodedata.normalize("NFKC", str(name or "")).strip().casefold()
    return "".join(ch for ch in s if ch not in _NORM_DROP and not ch.isspace())


def is_noise_name(name: str, min_len: int = 3, stop_norm: set | None = None) -> bool:
    """降噪：过短、停用词、纯 4 位年份都不参与查重。"""
    norm = normalize_name(name)
    if len(norm) < max(1, int(min_len)):
        return True
    if YEAR_ONLY_RE.match(str(name or "").strip()):
        return True
    if stop_norm and norm in stop_norm:
        return True
    return False


def stopword_set(words) -> set:
    return {normalize_name(w) for w in (words or []) if normalize_name(w)}


def volume_space(root: str) -> dict | None:
    """当前卷的 总 / 已用 / 剩余 字节数。取不到返回 None（离线就展示上次快照）。"""
    free = ctypes.c_ulonglong()
    total = ctypes.c_ulonglong()
    total_free = ctypes.c_ulonglong()
    try:
        ok = ctypes.windll.kernel32.GetDiskFreeSpaceExW(
            ctypes.c_wchar_p(root), ctypes.byref(free),
            ctypes.byref(total), ctypes.byref(total_free))
    except Exception:
        return None
    if not ok or not total.value:
        return None
    t, f = int(total.value), int(free.value)
    return {"total": t, "free": f, "used": max(0, t - f)}


def read_text_auto(path: str) -> str:
    """导入 TXT：自动探测 UTF-8-SIG / UTF-8 / UTF-16 / GB18030（含 GBK）。"""
    with open(path, "rb") as f:
        data = f.read()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _custom_report_body(text: str) -> str:
    """识别本程序的网盘 TXT 报表，去掉说明、虚拟根和属性列，保留树枝表示的深度。"""
    header, sep, body = text.partition("\n\n")
    if (not sep or "硬盘索引库 · 目录索引清单" not in header
            or "（网盘 / 自定义清单，无本机路径）" not in header):
        return text
    lines = []
    # _walk_lines 的每一级为「│  」或三个空格，最后才是「├─ 」或「└─ 」。
    for row in body.splitlines()[1:]:
        match = re.fullmatch(r"((?:│  |   )*)[├└]─ (.*?)\\(?:  ｜ 改 .*)?", row)
        if not match:
            raise ValueError("报表中有无法识别的目录行。请从原清单导出可编辑 TXT。")
        lines.append("\t" * (len(match[1]) // 3) + match[2])
    return "\n".join(lines)


def parse_custom_text(text: str) -> list[dict]:
    """解析平铺、Tab / 空格缩进、树枝和路径行。局部编号 0 是不写入正文的虚拟根。"""
    nodes = []
    by_parent = {}
    stack = [0]
    widths = [0]

    def add(name, parent):
        key = (parent, name.casefold())
        if key in by_parent:
            return by_parent[key]
        nid = len(nodes) + 1
        by_parent[key] = nid
        rel = nodes[parent - 1]["rel"] + "\\" + name if parent else name
        nodes.append({"id": nid, "parent": parent, "name": name,
                      "rel": rel, "is_dir": 1})
        return nid

    text = str(text or "").replace("\ufeff", "").replace("\r\n", "\n")
    for line in _custom_report_body(text).splitlines():
        prefix = _TREE_PREFIX_RE.match(line).group(0)
        rest = line[len(prefix):].strip().rstrip("\\/").strip()
        if not rest:
            continue
        # 完整路径从根开始；末尾单独的目录分隔符不应使缩进行变成顶层。
        if "/" in rest or "\\" in rest:
            parent = 0
            for part in _PATH_SPLIT_RE.split(rest):
                if part.strip():
                    parent = add(part.strip(), parent)
            stack = [0, parent]
            widths = [0]
            continue

        if any(ch in prefix for ch in _TREE_SYMBOLS):
            lead = re.match(r"^[ \t]*", line).group(0)
            branch = 1 if ("├" in prefix or "└" in prefix) else 0
            depth = max(1, prefix.count("│") + branch + len(lead.expandtabs(4)) // 4)
            widths = list(range(0, depth * 4, 4))
        else:
            width = len(prefix.expandtabs(4))
            while width < widths[-1]:
                widths.pop()
            if width > widths[-1]:
                widths.append(width)
            depth = len(widths)
        depth = min(depth, len(stack))
        nid = add(rest, stack[depth - 1])
        stack[depth:] = [nid]
    return nodes


def format_custom_outline(nodes, root=0) -> str:
    """同级按录入顺序，父项后紧跟它的子树。编辑器与可编辑 TXT 共用此格式。"""
    children = defaultdict(list)
    for node in nodes:
        children[node["parent"]].append(node)
    lines = []
    stack = [(node, 0) for node in reversed(children[root])]
    while stack:
        node, depth = stack.pop()
        lines.append("\t" * depth + node["name"])
        stack.extend((child, depth + 1) for child in reversed(children.get(node["id"], ())))
    if len(lines) != len(nodes):
        raise ValueError("清单中有无法定位上级的目录，不能安全地还原层级。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 索引库
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS disks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,             -- volume / folder / custom
    root TEXT,                      -- 最后一次已知的绝对根路径
    volume_serial INTEGER,
    volume_label TEXT,
    fs TEXT,
    root_rel TEXT,                  -- folder 时：相对卷根的路径
    added_ts REAL,
    updated_ts REAL,
    scan_seconds REAL,
    total_nodes INTEGER DEFAULT 0,
    total_files INTEGER DEFAULT 0,
    total_size INTEGER DEFAULT 0,
    -- v2.3 ---------------------------------------------------------------
    source_type TEXT DEFAULT 'disk',        -- disk / folder / custom_text
    total_bytes INTEGER,                    -- 分区总字节数快照
    used_bytes INTEGER,                     -- 分区已用字节数快照
    free_bytes INTEGER,                     -- 分区剩余字节数快照
    custom_total_space TEXT,                -- 网盘手工录入的总空间文本
    custom_free_space TEXT,                 -- 网盘手工录入的剩余空间文本
    backup_date TEXT                        -- 手动维护的备份日期 YYYY-MM-DD
);
CREATE TABLE IF NOT EXISTS nodes(
    id INTEGER PRIMARY KEY,
    disk INTEGER NOT NULL,
    parent INTEGER NOT NULL,        -- 根节点为 0
    name TEXT NOT NULL,
    is_dir INTEGER NOT NULL,
    size INTEGER,
    mtime REAL,
    dir_mtime REAL,                 -- 目录自身的修改时间，增量更新用
    child_count INTEGER DEFAULT 0,
    -- v2.3 ---------------------------------------------------------------
    normalized_name TEXT,                   -- 标准化名称（加速精确查重）
    dir_total_size INTEGER,                 -- 目录子树总字节数（仅目录有效）
    dir_file_count INTEGER                  -- 目录子树文件总数（仅目录有效）
);
CREATE INDEX IF NOT EXISTS idx_nodes_disk_parent ON nodes(disk, parent);
"""

# 旧库按需补齐以下列。
MIGRATIONS = {
    "disks": {
        "source_type": "TEXT DEFAULT 'disk'",
        "total_bytes": "INTEGER",
        "used_bytes": "INTEGER",
        "free_bytes": "INTEGER",
        "custom_total_space": "TEXT",
        "custom_free_space": "TEXT",
        "backup_date": "TEXT",
    },
    "nodes": {
        "normalized_name": "TEXT",
        "dir_total_size": "INTEGER",
        "dir_file_count": "INTEGER",
    },
}

# 旧版库打开后，disks()/nodes 读取时给缺失字段补的默认值
DISK_DEFAULTS = {
    "source_type": "disk", "total_bytes": None, "used_bytes": None,
    "free_bytes": None, "custom_total_space": None, "custom_free_space": None,
    "backup_date": None,
}


class IndexDB:
    def __init__(self, path: str | None = None, readonly: bool = False,
                 *, initialized=False):
        if path is None:
            path = default_db_path()
        self.path = path
        self.readonly = readonly
        parent = os.path.dirname(path)
        if parent and not readonly:
            os.makedirs(parent, exist_ok=True)
        self.con = self._connect()
        if not readonly:
            self._check_version()
            if not initialized:
                self.con.executescript(SCHEMA)
                self._migrate_schema()

    def import_snapshot(self, path):
        """SQLite 一致性快照包括尚未并回主文件的 WAL 记录。"""
        with closing(sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro",
                                     uri=True)) as source:
            source.backup(self.con)
        self._check_version()
        self._migrate_schema()

    def _migrate_schema(self):
        """v2.2.1 → v2.3 无损升级：缺列就 ALTER 补齐，历史数据回填。

        只做「加列」，不删不改原有列，旧版软件打开新库照样能读能搜。
        旧目录从索引中的文件大小汇总，不访问原盘。
        """
        con = self.con
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
            for col, decl in cols.items():
                if col not in have:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        expected = ("CASE WHEN kind='custom' THEN 'custom_text' "
                    "WHEN kind='volume' THEN 'disk' ELSE 'folder' END")
        con.execute(f"UPDATE disks SET source_type={expected} WHERE source_type IS NOT {expected}")
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_nodes_dir_norm "
            "ON nodes(is_dir, normalized_name) WHERE is_dir=1")
        # 只回填目录。查询文件名时按需清洗，避免把数百万条文件逐条重写。
        stale = con.execute(
            "SELECT DISTINCT disk FROM nodes WHERE is_dir=1 AND "
            "(dir_total_size IS NULL OR dir_file_count IS NULL) "
            "AND disk IN (SELECT id FROM disks WHERE source_type<>'custom_text')").fetchall()
        for row in stale:
            _persist_dir_stats(con, row[0])
        con.commit()

    def _check_version(self):
        """库版本标记：让“用旧版软件打开新版库”当场报错，而不是半开半错。"""
        try:
            ver = int(self.con.execute("PRAGMA user_version").fetchone()[0] or 0)
        except Exception:
            ver = 0
        if ver > DB_VERSION:
            raise RuntimeError(
                f"这个库是更新版本的程序建的（库版本 {ver}，当前支持的最高版本为 {DB_VERSION}），"
                "请用新版软件打开。")
        if ver < DB_VERSION:
            self.con.execute(f"PRAGMA user_version={DB_VERSION}")
            self.con.commit()

    def _connect(self) -> sqlite3.Connection:
        location = Path(self.path).absolute().as_uri() + "?mode=ro" if self.readonly else self.path
        con = sqlite3.connect(location, uri=self.readonly, check_same_thread=False, timeout=30)
        con.row_factory = sqlite3.Row
        if self.readonly:
            # 附加库只用来查，绝不往里写一个字
            con.execute("PRAGMA query_only=1")
            return con
        # 本地固定盘用 WAL（快、读写不互锁）；U 盘/网络盘退回 DELETE，宁可慢，不冒坏库的险。
        if is_local_fixed_drive(self.path):
            con.execute("PRAGMA journal_mode=WAL")
        else:
            con.execute("PRAGMA journal_mode=DELETE")
        con.execute("PRAGMA synchronous=NORMAL")
        return con

    # -- 盘 --------------------------------------------------------------
    def identify(self, path: str) -> dict:
        """把一个路径认成一块盘（卷）或卷内一个目录。"""
        path = os.path.abspath(path)
        info = volume_info(path)
        vroot = volume_root_of(path)
        is_volume_root = os.path.normcase(path.rstrip("\\/")) == os.path.normcase(vroot.rstrip("\\/"))
        rel = ""
        if not is_volume_root:
            rel = os.path.relpath(path, vroot)
        base = os.path.basename(path.rstrip("\\/"))
        default_name = (info["label"] or base or f"{vroot[:2]}盘") if is_volume_root else base
        return {
            "kind": "volume" if is_volume_root else "folder",
            "root": vroot if is_volume_root else path,
            "root_rel": rel,
            "volume_serial": info["serial"],
            "volume_label": info["label"],
            "fs": info["fs"],
            "default_name": default_name,
        }

    def add_disk(self, name: str, path: str) -> tuple[int, bool]:
        """新增一块盘；若同一卷同一目录已存在，返回 (id, False)。"""
        meta = self.identify(path)
        exists = self.con.execute(
            "SELECT id FROM disks WHERE volume_serial=? AND root_rel=?",
            (meta["volume_serial"], meta["root_rel"])).fetchone()
        if exists:
            return exists["id"], False
        cur = self.con.execute(
            "INSERT INTO disks(name,kind,root,volume_serial,volume_label,fs,root_rel,"
            "added_ts,source_type) VALUES(?,?,?,?,?,?,?,?,?)",
            (name, meta["kind"], meta["root"], meta["volume_serial"], meta["volume_label"],
             meta["fs"], meta["root_rel"], time.time(),
             "disk" if meta["kind"] == "volume" else "folder"))
        self.con.commit()
        return cur.lastrowid, True

    # -- 网盘 / 自定义清单 -----------------------------------------
    def add_custom_disk(self, name: str, total_space: str, free_space: str,
                        text: str) -> tuple[int, int]:
        """新建一个虚拟索引源：不认盘符、不参与认领，条目直接进 nodes 参与全局搜索。"""
        parsed = parse_custom_text(text)
        con = self.con
        ts = time.time()
        con.execute("BEGIN")
        try:
            cur = con.execute(
                "INSERT INTO disks(name,kind,root,source_type,custom_total_space,"
                "custom_free_space,added_ts,updated_ts) VALUES(?,?,?,?,?,?,?,?)",
                (name, "custom", None, "custom_text", total_space or None,
                 free_space or None, ts, ts))
            did = cur.lastrowid
            n = self._write_custom_nodes(did, name, parsed, ts)
            con.execute("UPDATE disks SET total_nodes=?, total_files=0, total_size=0 "
                        "WHERE id=?", (n + 1, did))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        return did, n

    def custom_outline(self, disk_id: int) -> str:
        """从已入库的父子关系恢复旧清单，不依赖原 TXT，也不导出虚拟盘名。"""
        disk = self.con.execute("SELECT source_type FROM disks WHERE id=?", (disk_id,)).fetchone()
        if not disk or disk["source_type"] not in _CLOUD_TYPES:
            raise ValueError("请选择网盘或自定义清单。")
        rows = self.con.execute(
            "SELECT id,parent,name FROM nodes WHERE disk=? ORDER BY parent,id", (disk_id,)
        ).fetchall()
        if not rows or rows[0]["parent"] != 0:
            raise ValueError("找不到清单的根目录，无法编辑。")
        return format_custom_outline(rows[1:], rows[0]["id"])

    def update_custom_disk(self, disk_id: int, name: str, total_space: str,
                           free_space: str, text: str) -> int:
        """重新导入/编辑：全量覆盖该虚拟盘的条目，刷新上次更新，保留备份日期。"""
        row = self.con.execute("SELECT * FROM disks WHERE id=?", (disk_id,)).fetchone()
        if row is None or row["source_type"] not in _CLOUD_TYPES:
            raise ValueError("这不是一个网盘/自定义清单。")
        parsed = parse_custom_text(text)
        con = self.con
        ts = time.time()
        con.execute("BEGIN")
        try:
            n = self._write_custom_nodes(disk_id, name, parsed, ts)
            con.execute(
                "UPDATE disks SET name=?, custom_total_space=?, custom_free_space=?, "
                "updated_ts=?, total_nodes=?, total_files=0, total_size=0 WHERE id=?",
                (name, total_space or None, free_space or None, ts, n + 1, disk_id))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        return n

    def _write_custom_nodes(self, disk_id: int, name: str,
                            parsed: list[dict], ts: float) -> int:
        con = self.con
        con.execute("DELETE FROM nodes WHERE disk=?", (disk_id,))
        max_id = int(con.execute("SELECT COALESCE(MAX(id),0) FROM nodes").fetchone()[0])
        root_id = max_id + 1
        children = Counter(n["parent"] for n in parsed)
        ins = ("INSERT INTO nodes(id,disk,parent,name,is_dir,size,mtime,dir_mtime,"
               "child_count,normalized_name) VALUES(?,?,?,?,?,?,?,?,?,?)")
        con.execute(ins, (root_id, disk_id, 0, name, 1, None, ts, ts,
                          children[0], normalize_name(name)))
        idmap = {0: root_id}
        buf = []
        for n in parsed:
            nid = root_id + n["id"]
            idmap[n["id"]] = nid
            buf.append((nid, disk_id, idmap.get(n["parent"], root_id), n["name"], 1,
                        None, ts, None, children[n["id"]], normalize_name(n["name"])))
        for i in range(0, len(buf), 4000):
            con.executemany(ins, buf[i:i + 4000])
        return len(buf)

    def set_backup_date(self, disk_id: int, value: str | None) -> None:
        """value 为 YYYY-MM-DD 或 None（清空）。"""
        self.con.execute("UPDATE disks SET backup_date=? WHERE id=?", (value, disk_id))
        self.con.commit()

    def rename_disk(self, disk_id: int, name: str) -> str:
        """给索引源改名，只改名字：条目、路径、备份日期都不动。返回旧名字。"""
        name = str(name or "").strip()
        if not name:
            raise ValueError("名称不能为空。")
        row = self.con.execute("SELECT name FROM disks WHERE name=? AND id<>?",
                               (name, disk_id)).fetchone()
        if row is not None:
            raise ValueError(f"已经有一个叫「{name}」的索引源了，请换一个名字。")
        old = self.con.execute("SELECT name FROM disks WHERE id=?",
                               (disk_id,)).fetchone()["name"]
        self.con.execute("UPDATE disks SET name=? WHERE id=?", (name, disk_id))
        # 虚拟清单的根节点名字跟着改，导出清单、查重路径里显示的就是新名字
        self.con.execute(
            "UPDATE nodes SET name=?, normalized_name=? WHERE disk=? AND parent=0",
            (name, normalize_name(name), disk_id))
        self.con.commit()
        return old

    def set_custom_space(self, disk_id: int, total: str | None,
                         free: str | None) -> None:
        """修改网盘 / 自定义清单手工填写的总空间、剩余空间（空字符串表示不显示）。"""
        row = self.con.execute("SELECT source_type FROM disks WHERE id=?",
                               (disk_id,)).fetchone()
        if row is None or row["source_type"] not in _CLOUD_TYPES:
            raise ValueError("只有网盘 / 自定义清单可以手工修改空间。")
        self.con.execute(
            "UPDATE disks SET custom_total_space=?, custom_free_space=? WHERE id=?",
            (str(total or "").strip() or None, str(free or "").strip() or None, disk_id))
        self.con.commit()

    def refresh_dir_stats(self, disk_id: int | None = None, *, progress=None, cancel=None) -> int:
        """在同一事务里重算本地目录。取消和异常时连同前面各盘的改动一起撤销。"""
        con = self.con
        if cancel is not None:
            con.set_progress_handler(lambda: int(cancel.is_set()), 10000)
        try:
            con.execute("BEGIN IMMEDIATE")
            disks = list(con.execute(
                "SELECT id,name FROM disks WHERE source_type<>'custom_text' "
                "AND (? IS NULL OR id=?) ORDER BY id", (disk_id, disk_id)))
            total = 0
            for i, (did, name) in enumerate(disks, 1):
                def report(stage):
                    if cancel is not None and cancel.is_set():
                        raise ScanCancelled()
                    if progress:
                        progress(f"重算中 {i}/{len(disks)}　{name}　·　{stage}")

                report("汇总文件大小和数量")
                total += _persist_dir_stats(con, did, report)
            if cancel is not None and cancel.is_set():
                raise ScanCancelled()
            con.commit()
            return total
        except BaseException as exc:
            con.rollback()
            if isinstance(exc, sqlite3.OperationalError) and cancel is not None and cancel.is_set():
                raise ScanCancelled() from exc
            raise
        finally:
            if cancel is not None:
                con.set_progress_handler(None, 0)

    def disks(self) -> list[dict]:
        rows = [dict(r) for r in self.con.execute(
            "SELECT * FROM disks ORDER BY updated_ts DESC, id DESC")]
        for r in rows:
            for key, default in DISK_DEFAULTS.items():
                r.setdefault(key, default)    # 只读挂进来的旧库没有这些列
            if r.get("source_type") in _CLOUD_TYPES:
                r["resolved_root"], r["online"], r["state"] = None, False, "自定义"
            else:
                root, online = self.resolve_root(r)
                r["resolved_root"] = root
                r["online"] = online
                r["state"] = "在线" if online else "未连接"
        return rows

    def resolve_root(self, disk: dict) -> tuple[str | None, bool]:
        """算出这块盘现在挂在哪、是否在线。"""
        if disk.get("source_type") in _CLOUD_TYPES or disk.get("kind") == "custom":
            return None, False
        serial = disk.get("volume_serial")
        mount = find_mount_by_serial(serial) if serial else None
        if mount is None:
            # 序列号没找到（换电脑 / 序列号读不到），退回最后已知路径
            root = disk.get("root")
            online = bool(root and os.path.isdir(root))
            return root, online
        if disk["kind"] == "volume":
            return mount, True
        rel = disk.get("root_rel") or ""
        path = os.path.join(mount, rel) if rel else mount
        return path, os.path.isdir(path)

    def rebind_disk(self, disk_id: int, new_path: str) -> dict:
        """把库里一条旧记录，认领到本机现在的这块盘/这个目录上。
        只改“盘”的定位信息（序列号/根路径），条目一条都不动，
        所以换了盘、换了电脑，也能接着用原来那份索引搜和更新。"""
        row = self.con.execute("SELECT * FROM disks WHERE id=?", (disk_id,)).fetchone()
        if row is None:
            raise ValueError("索引源不存在。")
        disk = dict(row)
        meta = self.identify(new_path)
        if meta["kind"] != disk["kind"]:
            raise ValueError("来源类型不匹配。硬盘需选择盘符根目录，目录需选择对应文件夹。")
        dup = self.con.execute(
            "SELECT name FROM disks WHERE volume_serial=? AND root_rel=? AND id<>?",
            (meta["volume_serial"], meta["root_rel"], disk_id)).fetchone()
        if dup is not None:
            raise ValueError(f"该位置已关联到「{dup['name']}」，请勿重复添加。")
        self.con.execute(
            "UPDATE disks SET root=?, volume_serial=?, volume_label=?, fs=?, root_rel=? "
            "WHERE id=?",
            (meta["root"], meta["volume_serial"], meta["volume_label"], meta["fs"],
             meta["root_rel"], disk_id))
        self.con.commit()
        return {"name": disk["name"], "old_root": disk["root"], "root": meta["root"]}

    def export_snapshot(self, dest: str) -> int:
        """导出一个干净的单文件库：含全部索引，可直接拷到别的电脑用。
        用 VACUUM INTO，运行中也能导出，不用先关软件。"""
        dest = os.path.abspath(dest)
        if os.path.exists(dest):
            os.remove(dest)
        self.con.commit()
        self.con.execute("PRAGMA wal_checkpoint(FULL)")
        self.con.execute("VACUUM INTO ?", (dest,))
        return os.path.getsize(dest)

    def export_subset(self, dest: str, disk_ids: list[int]) -> int:
        """只把指定的几块盘导成一个新库（比如只把「实验室数据盘」那份发给别人）。"""
        dest = os.path.abspath(dest)
        if os.path.exists(dest):
            os.remove(dest)
        con2 = sqlite3.connect(dest)
        try:
            con2.executescript(SCHEMA)
            con2.execute(f"PRAGMA user_version={DB_VERSION}")
            for did in disk_ids:
                row = self.con.execute("SELECT * FROM disks WHERE id=?", (did,)).fetchone()
                if row is None:
                    continue
                d = dict(row)
                # 只搬两边都有的列，老库导出的子库也不会丢新字段
                dst_cols = {r[1] for r in con2.execute("PRAGMA table_info(disks)")}
                cols = [c for c in d if c in dst_cols]
                con2.execute(
                    f"INSERT INTO disks({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                    [d[c] for c in cols])
                src_cols = {r[1] for r in self.con.execute("PRAGMA table_info(nodes)")}
                dst_node_cols = {r[1] for r in con2.execute("PRAGMA table_info(nodes)")}
                ncols = [c for c in ("id", "disk", "parent", "name", "is_dir", "size",
                                     "mtime", "dir_mtime", "child_count",
                                     "normalized_name", "dir_total_size", "dir_file_count")
                         if c in src_cols and c in dst_node_cols]
                sel = ",".join(ncols)
                cur = self.con.execute(f"SELECT {sel} FROM nodes WHERE disk=?", (did,))
                insert_sql = (f"INSERT INTO nodes({sel}) "
                              f"VALUES({','.join('?' * len(ncols))})")
                while True:
                    batch = cur.fetchmany(4000)
                    if not batch:
                        break
                    con2.executemany(insert_sql, [tuple(r) for r in batch])
            con2.commit()
            # 逐条搬完再压一遍：不 VACUUM 的话文件会比 VACUUM INTO 出来的虚胖 5% 上下
            con2.execute("VACUUM")
        finally:
            con2.close()
        return os.path.getsize(dest)

    def delete_disk(self, disk_id: int) -> None:
        self.con.execute("BEGIN")
        self.con.execute("DELETE FROM nodes WHERE disk=?", (disk_id,))
        self.con.execute("DELETE FROM disks WHERE id=?", (disk_id,))
        self.con.commit()

    # -- 哈希 / 统计 -----------------------------------------------------
    def db_size(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-journal"):
            try:
                total += os.path.getsize(self.path + suffix)
            except OSError:
                pass
        return total

    def _refresh_stats(self, disk_id: int) -> None:
        row = self.con.execute(
            "SELECT COUNT(*) c, "
            "SUM(CASE WHEN is_dir=0 THEN 1 ELSE 0 END) f, "
            "SUM(CASE WHEN is_dir=0 THEN size ELSE 0 END) s FROM nodes WHERE disk=?",
            (disk_id,)).fetchone()
        self.con.execute(
            "UPDATE disks SET total_nodes=?, total_files=?, total_size=? WHERE id=?",
            (row["c"] or 0, row["f"] or 0, row["s"] or 0, disk_id))

    # -- 扫描 -----------------------------------------------------------
    def scan(self, disk_id: int, path: str, mode: str = "full",
             progress=None, cancel=None) -> dict:
        """mode: full=全量重建；incr=增量更新。整体在一个事务里，失败自动回滚。"""
        con = self.con
        started = time.time()
        if not os.path.isdir(path):
            raise OSError(f"目录不存在或读不到：{path}")
        con.execute("BEGIN")
        try:
            if mode == "incr" and con.execute(
                    "SELECT 1 FROM nodes WHERE disk=? AND parent=0 LIMIT 1", (disk_id,)).fetchone():
                counters = _scan_incremental(con, disk_id, path, progress, cancel)
            else:
                counters = _scan_full(con, disk_id, path, progress, cancel)
            elapsed = time.time() - started
            # 自底向上汇总每个目录的子树大小 / 文件数，供目录查重读取
            _persist_dir_stats(con, disk_id)
            self._refresh_stats(disk_id)
            # 分区（不是普通文件夹）扫描/更新时刷新容量快照；拔盘后展示上次值
            meta = con.execute("SELECT kind,source_type FROM disks WHERE id=?",
                               (disk_id,)).fetchone()
            if meta is not None and meta["kind"] == "volume" and \
                    meta["source_type"] in (None, "disk"):
                space = volume_space(volume_root_of(path))
                if space:
                    con.execute(
                        "UPDATE disks SET total_bytes=?, used_bytes=?, free_bytes=? WHERE id=?",
                        (space["total"], space["used"], space["free"], disk_id))
            con.execute("UPDATE disks SET updated_ts=?, scan_seconds=?, root=? WHERE id=?",
                        (time.time(), elapsed, path, disk_id))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        counters["elapsed"] = elapsed
        return counters

    # -- 搜索 -----------------------------------------------------------
    def _stats_columns(self):
        # 老版只读附加库可能没有目录统计列。
        if "dir_total_size" in {r[1] for r in self.con.execute("PRAGMA table_info(nodes)")}:
            return "dir_total_size,dir_file_count"
        return "NULL AS dir_total_size,NULL AS dir_file_count"

    def search(self, keyword: str, disk_id: int | None = None,
               limit: int = RESULT_LIMIT) -> list[dict]:
        keyword = keyword.strip()
        if not keyword:
            return []
        escaped = keyword.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        stats = self._stats_columns()
        sql = (f"SELECT id,disk,parent,name,is_dir,size,mtime,{stats} FROM nodes "
               "WHERE name LIKE ? ESCAPE '\\'")
        params: list = ["%" + escaped + "%"]
        if disk_id:
            sql += " AND disk=?"
            params.append(disk_id)
        sql += " ORDER BY is_dir DESC, size DESC LIMIT ?"
        params.append(int(limit))
        rows = [dict(r) for r in self.con.execute(sql, params)]
        paths = self._resolve_paths(rows)
        for row in rows:
            row["rel"] = paths.get(row["id"], row["name"])
        return rows

    def child_page(self, disk_id: int, parent: int, after: int = 0):
        """沿 (disk,parent,rowid) 索引翻页，多读一行判断是否还有下一页。"""
        stats = self._stats_columns()
        return self.con.execute(
            f"SELECT id,name,is_dir,size,mtime,{stats}, "
            "CASE WHEN n.is_dir THEN EXISTS (SELECT 1 FROM nodes c "
            "WHERE c.disk=n.disk AND c.parent=n.id) ELSE 0 END AS has_children "
            "FROM nodes n WHERE disk=? AND parent=? AND id>? ORDER BY id LIMIT ?",
            (disk_id, parent, after, TREE_PAGE + 1)).fetchall()

    def one_entry(self, node_id: int) -> dict | None:
        row = self.con.execute(
            "SELECT id,disk,parent,name,is_dir,size,mtime FROM nodes WHERE id=?",
            (node_id,)).fetchone()
        if row is None:
            return None
        entry = dict(row)
        entry["rel"] = self._resolve_paths([entry]).get(node_id, entry["name"])
        return entry

    def _resolve_paths(self, rows: list[dict]) -> dict[int, str]:
        """按 parent 链拼出相对路径（不存路径，省库体积）。
        相对路径以「扫描根」为基准，不含根目录名本身，方便和 resolved_root 直接拼。"""
        cache: dict[int, tuple[str, int, bool]] = {}
        need = {r["parent"] for r in rows if r["parent"]}
        while need:
            ids = [i for i in need if i not in cache]
            if not ids:
                break
            chunk = ids[:900]
            q = ("SELECT id,parent,name FROM nodes WHERE id IN (%s)"
                 % ",".join(str(int(i)) for i in chunk))
            for r in self.con.execute(q):
                cache[r["id"]] = (r["name"], r["parent"], r["parent"] == 0)
            need = set(ids[900:]) | {cache[i][1] for i in chunk if i in cache and cache[i][1]}
        out = {}
        for row in rows:
            parts = [row["name"]] if row["parent"] else []
            pid = row["parent"]
            guard = 0
            while pid and pid in cache and guard < 500:
                name, pid, is_scan_root = cache[pid]
                if not is_scan_root:      # 扫描根的目录名不进相对路径
                    parts.append(name)
                guard += 1
            out[row["id"]] = "\\".join(reversed(parts))
        return out


# ---------------------------------------------------------------------------
# 扫描实现（写入索引库）
# ---------------------------------------------------------------------------

def _scan_full(con, disk_id: int, root_path: str, progress, cancel) -> dict:
    con.execute("DELETE FROM nodes WHERE disk=?", (disk_id,))
    max_id = con.execute("SELECT COALESCE(MAX(id),0) FROM nodes").fetchone()[0]
    counter = [int(max_id)]
    buf: list[tuple] = []
    counters = {"dirs": 0, "files": 0}

    def new_id() -> int:
        counter[0] += 1
        return counter[0]

    def flush():
        if buf:
            con.executemany(
                "INSERT INTO nodes(id,disk,parent,name,is_dir,size,mtime,dir_mtime,"
                "child_count,normalized_name) VALUES(?,?,?,?,?,?,?,?,?,?)", buf)
            buf.clear()

    root_name = os.path.basename(root_path.rstrip("\\/")) or root_path
    try:
        st = os.stat(root_path)
        root_mtime = st.st_mtime
    except OSError:
        root_mtime = 0.0
    root_id = new_id()
    try:
        entries = list_dir_entries(root_path)
    except OSError:
        entries = []
    stack = [[root_id, root_path, iter(entries), root_mtime, 0, 0]]
    counters["dirs"] = 1
    tick = 0

    while stack:
        if cancel is not None and cancel.is_set():
            raise ScanCancelled()
        frame = stack[-1]
        node_id, path, it, d_mtime, child_count, parent_id = frame
        try:
            entry = next(it)
        except StopIteration:
            stack.pop()
            root_label = os.path.basename(path.rstrip("\\/")) or path
            buf.append((node_id, disk_id, parent_id, root_label,
                        1, None, d_mtime, d_mtime, child_count,
                        normalize_name(root_label)))
            continue
        tick += 1
        try:
            entry_stat = entry.stat(follow_symlinks=False)
        except OSError:
            entry_stat = None
        if _entry_is_dir(entry):
            counters["dirs"] += 1
            frame[4] += 1
            cid = new_id()
            try:
                sub = list_dir_entries(entry.path)
            except OSError:
                sub = []
            stack.append([cid, entry.path, iter(sub),
                          entry_stat.st_mtime if entry_stat else 0.0, 0, node_id])
        else:
            counters["files"] += 1
            buf.append((new_id(), disk_id, node_id, entry.name, 0,
                        entry_stat.st_size if entry_stat else 0,
                        entry_stat.st_mtime if entry_stat else 0, None, 0,
                        normalize_name(entry.name)))
        if len(buf) >= 4000:
            flush()
        if progress is not None and tick % 400 == 0:
            progress(counters, path)
    flush()
    return counters


def _children_of(con, disk_id: int, node_id: int) -> dict[str, sqlite3.Row]:
    rows = con.execute(
        "SELECT id,name,is_dir,size,mtime,dir_mtime,child_count FROM nodes "
        "WHERE disk=? AND parent=?", (disk_id, node_id))
    return {r["name"]: r for r in rows}


def _child_dirs(con, disk_id: int, node_id: int) -> list[tuple[int, str]]:
    return [(r["id"], r["name"]) for r in con.execute(
        "SELECT id,name FROM nodes WHERE disk=? AND parent=? AND is_dir=1 ORDER BY name",
        (disk_id, node_id))]


def _delete_subtree(con, disk_id: int, node_id: int) -> None:
    """删掉节点及其整棵子树（逐层收集 id，避免依赖递归 CTE）。"""
    frontier = [node_id]
    all_ids = [node_id]
    while frontier:
        rows = con.execute(
            "SELECT id FROM nodes WHERE disk=? AND parent IN (%s)"
            % ",".join(str(int(i)) for i in frontier), (disk_id,)).fetchall()
        frontier = [r["id"] for r in rows]
        all_ids.extend(frontier)
        if len(all_ids) > 20000:
            break
    for i in range(0, len(all_ids), 900):
        chunk = all_ids[i:i + 900]
        con.execute("DELETE FROM nodes WHERE disk=? AND id IN (%s)"
                    % ",".join(str(int(x)) for x in chunk), (disk_id,))


def _scan_incremental(con, disk_id: int, root_path: str, progress, cancel) -> dict:
    """增量：每个目录只 stat 一次；修改时间没变就跳过整块（不枚举文件）。"""
    root_row = con.execute("SELECT id,name FROM nodes WHERE disk=? AND parent=0",
                           (disk_id,)).fetchone()
    if root_row is None:
        return _scan_full(con, disk_id, root_path, progress, cancel)

    max_id = con.execute("SELECT COALESCE(MAX(id),0) FROM nodes").fetchone()[0]
    counter = [int(max_id)]
    counters = {"dirs": 0, "files": 0}
    buf: list[tuple] = []

    def new_id() -> int:
        counter[0] += 1
        return counter[0]

    def flush():
        if buf:
            con.executemany(
                "INSERT INTO nodes(id,disk,parent,name,is_dir,size,mtime,dir_mtime,"
                "child_count,normalized_name) VALUES(?,?,?,?,?,?,?,?,?,?)", buf)
            buf.clear()

    stack = [[root_row["id"], root_path, 0]]
    counters["dirs"] = 1
    tick = 0

    # 预取目录元信息 + 各级子目录，避免每个目录都单独查库（增量提速主要靠这一步）。
    # 目录非常多时不预取，改成按需查询，省内存。
    dir_count = con.execute(
        "SELECT COUNT(*) FROM nodes WHERE disk=? AND is_dir=1", (disk_id,)).fetchone()[0]
    prefetch = dir_count <= 400_000
    dir_meta: dict[int, tuple] = {}
    dir_children: dict[int, list] = {}
    if prefetch:
        for r in con.execute(
                "SELECT id,parent,name,dir_mtime,child_count FROM nodes "
                "WHERE disk=? AND is_dir=1", (disk_id,)):
            dir_meta[r["id"]] = (r["parent"], r["dir_mtime"], r["child_count"])
            if r["parent"]:
                dir_children.setdefault(r["parent"], []).append((r["id"], r["name"]))

    while stack:
        if cancel is not None and cancel.is_set():
            raise ScanCancelled()
        node_id, path, parent_id = stack.pop()
        tick += 1
        try:
            st = os.stat(path)
            d_mtime = st.st_mtime
        except OSError:
            continue

        if prefetch:
            meta = dir_meta.get(node_id)
            old_mtime = meta[1] if meta else None
        else:
            row = con.execute(
                "SELECT dir_mtime FROM nodes WHERE disk=? AND id=?",
                (disk_id, node_id)).fetchone()
            old_mtime = row["dir_mtime"] if row else None
        if old_mtime is not None and abs(d_mtime - old_mtime) < 1e-6:
            # 没变：不枚举文件，只递归检查各级子目录
            if prefetch:
                sub_dirs = dir_children.get(node_id, [])
            else:
                sub_dirs = _child_dirs(con, disk_id, node_id)
            for cid, cname in sub_dirs:
                stack.append([cid, os.path.join(path, cname), node_id])
            if progress is not None and tick % 50 == 0:
                progress(counters, path)
            continue

        try:
            entries = list_dir_entries(path)
        except OSError:
            continue

        kids = _children_of(con, disk_id, node_id)
        seen = set()
        new_count = 0
        for entry in entries:
            name = entry.name
            seen.add(name)
            new_count += 1
            try:
                entry_stat = entry.stat(follow_symlinks=False)
            except OSError:
                entry_stat = None
            is_dir = _entry_is_dir(entry)
            existing = kids.get(name)
            if existing is None:
                nid = new_id()
                if is_dir:
                    counters["dirs"] += 1
                    buf.append((nid, disk_id, node_id, name, 1, None,
                                entry_stat.st_mtime if entry_stat else 0,
                                None, 0, normalize_name(name)))
                    stack.append([nid, entry.path, node_id])
                else:
                    counters["files"] += 1
                    buf.append((nid, disk_id, node_id, name, 0,
                                entry_stat.st_size if entry_stat else 0,
                                entry_stat.st_mtime if entry_stat else 0, None, 0,
                                normalize_name(name)))
            elif int(existing["is_dir"]) != (1 if is_dir else 0):
                _delete_subtree(con, disk_id, existing["id"])
                nid = new_id()
                if is_dir:
                    counters["dirs"] += 1
                    buf.append((nid, disk_id, node_id, name, 1, None,
                                entry_stat.st_mtime if entry_stat else 0,
                                None, 0, normalize_name(name)))
                    stack.append([nid, entry.path, node_id])
                else:
                    counters["files"] += 1
                    buf.append((nid, disk_id, node_id, name, 0,
                                entry_stat.st_size if entry_stat else 0,
                                entry_stat.st_mtime if entry_stat else 0, None, 0,
                                normalize_name(name)))
            elif is_dir:
                counters["dirs"] += 1
                # 只压栈。dir_mtime 必须留到真正枚举这个目录时再更新，
                # 否则出栈比较时会误判成“没变”，漏掉目录里的改动。
                stack.append([existing["id"], entry.path, node_id])
            else:
                counters["files"] += 1
                new_size = entry_stat.st_size if entry_stat else 0
                new_mtime = entry_stat.st_mtime if entry_stat else 0
                if (existing["size"] or 0) != new_size or \
                        abs((existing["mtime"] or 0) - new_mtime) > 1e-6:
                    con.execute("UPDATE nodes SET size=?, mtime=? WHERE disk=? AND id=?",
                                (new_size, new_mtime, disk_id, existing["id"]))
        for name, existing in kids.items():
            if name not in seen:
                _delete_subtree(con, disk_id, existing["id"])
        con.execute("UPDATE nodes SET dir_mtime=?, child_count=?, mtime=? WHERE disk=? AND id=?",
                    (d_mtime, new_count, d_mtime, disk_id, node_id))
        if len(buf) >= 4000:
            flush()
        if progress is not None and tick % 50 == 0:
            progress(counters, path)
    flush()
    return counters


# ---------------------------------------------------------------------------
# 导出：从库里直接生成 TXT / Word 清单（盘没插也能导）
# ---------------------------------------------------------------------------

def _dir_part_of(rel: str, is_dir: bool) -> str:
    """结果表里"所在目录"这一列：文件要显示它的上级目录。"""
    if is_dir:
        return rel or "（根目录）"
    if "\\" in rel:
        return rel.rsplit("\\", 1)[0]
    return "（根目录）"


def _load_disk_tree(con, disk_id: int):
    """把一块盘的节点读成 父→子 结构，目录在前、文件在后，各自按名字排序。"""
    rows = [dict(r) for r in con.execute(
        "SELECT id,parent,name,is_dir,size,mtime,dir_mtime,child_count "
        "FROM nodes WHERE disk=?", (disk_id,))]
    kids: dict[int, list[dict]] = {}
    root = None
    for r in rows:
        if r["parent"] == 0:
            root = r
        else:
            kids.setdefault(r["parent"], []).append(r)
    for lst in kids.values():
        lst.sort(key=lambda r: (0 if r["is_dir"] else 1, r["name"].casefold()))
    return root, kids, rows


def _aggregate(rows, kids) -> dict[int, tuple[int, int, int]]:
    """每个目录的 (直接下级文件夹数, 含子孙的文件总数, 含子孙的总字节)。
    按深度从深到浅算，保证子目录先算完。"""
    by_id = {r["id"]: r for r in rows}
    depth: dict[int, int] = {}
    for r in rows:
        chain, pid = 0, r["parent"]
        while pid and pid in by_id and chain < 500:
            chain += 1
            pid = by_id[pid]["parent"]
        depth[r["id"]] = chain
    agg: dict[int, tuple[int, int, int]] = {}
    for r in sorted(rows, key=lambda x: -depth[x["id"]]):
        if not r["is_dir"]:
            continue
        sub_dirs, files = [], []
        for c in kids.get(r["id"], []):
            (sub_dirs if c["is_dir"] else files).append(c)
        agg[r["id"]] = (
            len(sub_dirs),
            len(files) + sum(agg[c["id"]][1] for c in sub_dirs),
            sum(c["size"] or 0 for c in files) + sum(agg[c["id"]][2] for c in sub_dirs),
        )
    return agg


def _directory_totals(con, disk_id):
    """先用 SQLite 按直属父目录汇总文件。内存只随目录数增长，增量扫描后也不依赖 ID 顺序。"""
    parents = dict(con.execute(
        "SELECT id,parent FROM nodes WHERE disk=? AND is_dir=1", (disk_id,)))
    pending = Counter(parents.values())
    totals = {i: [0, 0] for i in parents}
    for pid, size, count in con.execute(
            "SELECT parent,coalesce(sum(size),0),count(*) FROM nodes "
            "WHERE disk=? AND is_dir=0 GROUP BY parent", (disk_id,)):
        totals[pid] = [size, count]
    leaves = [i for i in parents if i not in pending]
    while leaves:
        i = leaves.pop()
        pid = parents.pop(i)
        if not pid:
            continue
        totals[pid][0] += totals[i][0]
        totals[pid][1] += totals[i][1]
        pending[pid] -= 1
        if not pending[pid]:
            leaves.append(pid)
    if parents:
        raise ValueError("索引库中的目录层级存在循环。")
    return totals


def _persist_dir_stats(con, disk_id: int, progress=None) -> int:
    totals = _directory_totals(con, disk_id)
    # 目录主键已经在手上，不再为每块盘从头扫整张节点表。只写变化的统计。
    ids = sorted(totals)
    for start in range(0, len(ids), 800):
        if progress and start % 4000 == 0:
            progress(f"核对目录 {start:,} / {len(ids):,}")
        batch = ids[start:start + 800]
        marks = ",".join("?" for _ in batch)
        rows = con.execute(
            "SELECT id,name,normalized_name,dir_total_size,dir_file_count "
            f"FROM nodes WHERE id IN ({marks})", batch)
        changes = [(totals[nid][0], totals[nid][1], norm or normalize_name(name), nid)
                   for nid, name, norm, size, count in rows
                   if norm is None or totals[nid] != [size, count]]
        if changes:
            con.executemany(
                "UPDATE nodes SET dir_total_size=?,dir_file_count=?,normalized_name=? WHERE id=?",
                changes)
    return len(ids)


def _walk_lines(root, kids, agg, expand_files: bool, show_attrs: bool):
    """按显示顺序产出 (depth, 缩进前缀, 连接符, 文本)。"""
    from dir_indexer import CONN_LAST, CONN_MID, INDENT_LAST, INDENT_MID

    stack = [("dir", root, "", "", True, 1)]
    while stack:
        kind, obj, prefix, conn, is_last, depth = stack.pop()
        if kind == "dir":
            a = agg.get(obj["id"], (0, 0, 0))
            text = obj["name"] + "\\"
            if show_attrs:
                text += (f"  ｜ 改 {fmt_stamp(obj['mtime'])}  ｜ 子文件夹 {a[0]}"
                         f"  ｜ 文件 {a[1]}  ｜ {human_size(a[2])}")
            yield kind, depth, prefix + conn, text
        else:
            yield kind, depth, prefix + conn, f"{obj['name']}    {human_size(obj['size'] or 0)}    {fmt_stamp(obj['mtime'])}"

        if kind != "dir":
            continue
        child_prefix = "" if depth == 1 else prefix + (INDENT_LAST if is_last else INDENT_MID)
        children = kids.get(obj["id"], [])
        items = [("dir", c) for c in children if c["is_dir"]]
        if expand_files:
            items += [("file", c) for c in children if not c["is_dir"]]
        total = len(items)
        for idx in range(total - 1, -1, -1):
            sub_kind, sub_obj = items[idx]
            stack.append((sub_kind, sub_obj, child_prefix,
                          CONN_LAST if idx == total - 1 else CONN_MID,
                          idx == total - 1, depth + 1))


def export_manifest(db, disk_id: int, out_base: str, expand_files: bool = True,
                    show_attrs: bool = True) -> dict:
    """把一块盘的索引导出成 <out_base>.txt 和 <out_base>.docx。"""
    import zipfile
    import dir_indexer as _v1

    disk = [d for d in db.disks() if d["id"] == disk_id]
    if not disk:
        raise ValueError("这块盘不在库里")
    disk = disk[0]
    root, kids, rows = _load_disk_tree(db.con, disk_id)
    if root is None:
        raise ValueError("这块盘还没有索引，先扫一次")
    agg = _aggregate(rows, kids)
    root_text = ("（网盘 / 自定义清单，无本机路径）"
                 if disk.get("source_type") in _CLOUD_TYPES
                 else (disk.get("resolved_root") or disk.get("root")))

    bar = "=" * 78
    header = [
        bar,
        f" {APP_NAME} · 目录索引清单（v{APP_VERSION} 累积库导出）",
        bar,
        f"硬盘名称   : {disk['name']}",
        f"索引根目录 : {root_text}",
        f"导出时间   : {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"统计结果   : 文件夹 {max(len(rows) - (disk['total_files'] or 0), 0)} 个 ｜ "
        f"文件 {disk['total_files'] or 0} 个 ｜ 合计 {human_size(disk['total_size'] or 0)}",
        f"展开到文件 : {'是' if expand_files else '否（只列到目录层）'}",
        f"目录属性   : {'已输出（修改时间 · 子文件夹数 · 文件数 · 合计大小）' if show_attrs else '未输出'}",
        bar,
        "说明：名称后带 \"\\\" 的是文件夹；\"子文件夹\"指直接下级；"
        "\"文件\"含该目录下所有子孙目录里的文件。",
        bar,
        "",
    ]

    txt_path = out_base + ".txt"
    docx_path = out_base + ".docx"
    count = 0

    # TXT：UTF-8 BOM + CRLF，记事本/手机都能正常打开
    tmp = txt_path + ".part"
    try:
        with open(tmp, "w", encoding="utf-8-sig", newline="\r\n") as f:
            for line in header:
                f.write(line + "\n")
            for _kind, _depth, lead, text in _walk_lines(root, kids, agg, expand_files, show_attrs):
                f.write(lead + text + "\n")
                count += 1
        os.replace(tmp, txt_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    # DOCX：目录做成带大纲级别的标题，Word 大纲视图可整层折叠
    body: list[str] = []
    for line in header:
        if line.strip():
            body.append(_v1._docx_paragraph(line, size=18, color="6B7686"))
    body.append(_v1._docx_paragraph("", size=18))
    for kind, depth, lead, text in _walk_lines(root, kids, agg, expand_files, show_attrs):
        line = lead + text
        if kind == "dir":
            if depth <= 9:
                body.append(_v1._docx_paragraph(line, style_id=f"Heading{depth}"))
            else:
                body.append(_v1._docx_paragraph(line, indent_twips=220 * depth))
        else:
            body.append(_v1._docx_paragraph(line, indent_twips=220 * depth,
                                            size=18, color="44506A"))

    sect = ('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
            '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" '
            'w:header="851" w:footer="992" w:gutter="0"/></w:sectPr>')
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f"<w:document {_v1._W_NS}><w:body>" + "".join(body) + sect + "</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/></Relationships>'
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/></Relationships>'
    )
    tmp = docx_path + ".part"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", root_rels)
            zf.writestr("word/document.xml", document_xml)
            zf.writestr("word/_rels/document.xml.rels", doc_rels)
            zf.writestr("word/styles.xml", _v1._docx_styles_xml())
        os.replace(tmp, docx_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    return {"txt": txt_path, "docx": docx_path, "lines": count}
