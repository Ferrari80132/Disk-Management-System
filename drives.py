"""列出可供扫描的磁盘，包括外接存储设备。"""
import os
import re
from dataclasses import dataclass

EXTERNAL_PREFIXES = ("/media/", "/run/media/", "/mnt/")
IGNORED_SOURCES = ("/dev/loop", "/dev/ram", "/dev/zram")


@dataclass
class Drive:
    mountpoint: str
    device: str
    fstype: str
    total: int
    free: int
    removable: bool


def _unescape(text):
    """mountinfo 把空格等字符写成 \\040 这样的八进制转义。"""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text)


def _is_removable_device(device):
    """通过 sysfs 判断设备是否为可移动设备（U 盘、读卡器等）。"""
    real = os.path.realpath("/sys/class/block/" + os.path.basename(device))
    for folder in (real, os.path.dirname(real)):  # 分区的标记写在整块磁盘上
        try:
            with open(os.path.join(folder, "removable")) as f:
                if f.read().strip() == "1":
                    return True
        except OSError:
            continue
    return False


def _read_mounts():
    try:
        with open("/proc/self/mountinfo", "rb") as f:
            return [os.fsdecode(line) for line in f]
    except OSError:
        return []


def _usage(path):
    try:
        st = os.statvfs(path)
    except OSError:
        return 0, 0
    return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize


def list_drives():
    """返回已挂载的磁盘分区：内置磁盘在前，外接设备在后。"""
    found = {}
    for line in _read_mounts():
        left, sep, right = line.partition(" - ")
        fields, rest = left.split(), right.split()
        if not sep or len(fields) < 5 or len(rest) < 2:
            continue
        mountpoint = _unescape(fields[4])
        fstype, device = rest[0], _unescape(rest[1])
        if not device.startswith("/dev/") or device.startswith(IGNORED_SOURCES):
            continue
        if not os.path.isdir(mountpoint):  # 容器里常见的单个文件挂载
            continue
        total, free = _usage(mountpoint)
        removable = (mountpoint + "/").startswith(EXTERNAL_PREFIXES) or _is_removable_device(device)
        found[mountpoint] = Drive(mountpoint, device, fstype, total, free, removable)
    if "/" not in found:
        total, free = _usage("/")
        found["/"] = Drive("/", "", "", total, free, False)
    return sorted(found.values(), key=lambda d: (d.removable, d.mountpoint))
