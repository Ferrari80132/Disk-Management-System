"""目录扫描：统计每个文件夹的实际占用空间和修改时间。"""
import os
import stat
import threading
import time
from datetime import datetime

_EMPTY = ()


def format_size(n):
    """字节数转成易读文字（1024 进制，与 du -h 一致）。"""
    if n < 1024:
        return f"{n} B"
    value = float(n)
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        value /= 1024
        if value < 1024 or unit == "PB":
            return f"{value:.2f} {unit}"


def format_time(timestamp):
    try:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "-"


def printable(text):
    """文件名可能不是合法 UTF-8；显示和导出前把无法解码的字节替换成 �。"""
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return os.fsencode(text).decode("utf-8", "replace")


class ScanCancelled(Exception):
    """扫描被用户取消。"""


class DirNode:
    """一个文件夹。size 是它连同全部子文件夹实际占用的磁盘空间（字节）。"""

    __slots__ = ("name", "parent", "size", "mtime", "children", "error", "row", "direct", "total")

    def __init__(self, name, parent, size, mtime):
        self.name = name        # 根节点保存完整路径，其余保存文件夹名
        self.parent = parent
        self.size = size
        self.mtime = mtime      # 文件夹自身的修改时间（时间戳）
        self.children = _EMPTY  # 子文件夹；没有子文件夹时是空元组
        self.error = False      # 读取内容时出错（多为权限不足）
        self.row = 0            # 在父节点 children 中的下标
        self.direct = 0         # 直接项目数：第一层的文件和子文件夹个数
        self.total = 0          # 全部项目数：所有层级的文件和子文件夹个数


class Scanner:
    """扫描一个目录。大小按实际占用的磁盘块计算（等同 du），不跨越到其他挂载的磁盘。"""

    PROGRESS_INTERVAL = 0.1  # 秒

    def __init__(self, path, progress=None):
        self.path = os.path.abspath(path)
        self.progress = progress  # progress(已读文件夹数, 已累计字节数, 当前路径)
        self.dir_count = 0
        self.error_count = 0
        self._bytes = 0
        self._cancel = threading.Event()
        self._last_report = 0.0

    def cancel(self):
        self._cancel.set()

    def _report(self, path, force=False):
        now = time.monotonic()
        if self.progress and (force or now - self._last_report >= self.PROGRESS_INTERVAL):
            self._last_report = now
            self.progress(self.dir_count, self._bytes, path)

    def scan(self):
        st = os.stat(self.path)
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(f"不是文件夹: {self.path}")
        dev = st.st_dev
        root = DirNode(self.path, None, st.st_blocks * 512, st.st_mtime)
        seen_inodes = set()  # 硬链接只算一次，和 du 一致
        order = []           # 先序：父节点一定排在它的子节点之前
        stack = [(root, self.path)]
        while stack:
            if self._cancel.is_set():
                raise ScanCancelled()
            node, path = stack.pop()
            order.append(node)
            self.dir_count += 1
            self._report(path)
            self._read_dir(node, path, dev, seen_inodes, stack)
        for node in reversed(order):  # 先序倒过来，子节点总在父节点之前汇总
            if node.parent is not None:
                node.parent.size += node.size
                node.parent.total += node.total
        self._report(self.path, force=True)
        return root

    def _read_dir(self, node, path, dev, seen_inodes, stack):
        subdirs = []
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue  # 扫描期间文件被删除
                    node.direct += 1  # 文件、子文件夹、符号链接、硬链接各算一个项目
                    if stat.S_ISDIR(st.st_mode):
                        if st.st_dev == dev:  # 其他挂载点整个跳过
                            subdirs.append((entry.name, entry.path, st))
                        continue
                    if st.st_nlink > 1:
                        key = (st.st_dev, st.st_ino)
                        if key in seen_inodes:
                            continue
                        seen_inodes.add(key)
                    size = st.st_blocks * 512
                    node.size += size
                    self._bytes += size
        except OSError:
            node.error = True
            self.error_count += 1
        node.total = node.direct  # 子文件夹的全部项目数稍后在 scan() 里汇总进来
        if subdirs:
            subdirs.sort(key=lambda item: item[0])
            node.children = []
            for row, (name, sub_path, st) in enumerate(subdirs):
                child = DirNode(name, node, st.st_blocks * 512, st.st_mtime)
                child.row = row
                node.children.append(child)
                stack.append((child, sub_path))
