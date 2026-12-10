#!/usr/bin/env python3
"""磁盘空间查看器：用树形列表显示磁盘或文件夹内每个子文件夹的占用空间和修改时间。"""
import csv
import os
import subprocess
import sys
import time
from datetime import datetime

from PyQt5.QtCore import (QAbstractItemModel, QDate, QLibraryInfo, QModelIndex, QSortFilterProxyModel,
                          Qt, QThread, QTimer, QTranslator, pyqtSignal)
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (QApplication, QCheckBox, QComboBox, QDateEdit, QDoubleSpinBox, QFileDialog,
                             QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
                             QProgressBar, QPushButton, QSizePolicy, QTreeView, QVBoxLayout, QWidget)

from drives import list_drives
from scanner import DirNode, ScanCancelled, Scanner, format_size, format_time, printable

COLUMNS = ["名称", "占用空间", "直接项目数", "全部项目数", "修改时间", "路径"]
SIZE_UNITS = {"MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}
EXPAND_LIMIT = 2000       # 筛选结果不超过这个数量时自动全部展开
XLSX_MAX_ROWS = 1048576   # Excel 单个工作表的行数上限


class ScanThread(QThread):
    """在后台线程里扫描，避免界面卡住。"""

    progress = pyqtSignal(object, object, str)  # 已读文件夹数、已累计字节数、当前路径
    done = pyqtSignal(object, object, object)   # 根节点（取消时为 None）、文件夹数、无法读取的数量
    failed = pyqtSignal(str)

    def __init__(self, path, parent=None):
        super().__init__(parent)
        self.scanner = Scanner(path, progress=lambda d, s, p: self.progress.emit(d, s, printable(p)))

    def cancel(self):
        self.scanner.cancel()

    def run(self):
        try:
            root = self.scanner.scan()
        except ScanCancelled:
            self.done.emit(None, 0, 0)
        except OSError as exc:
            self.failed.emit(str(exc))
        else:
            self.done.emit(root, self.scanner.dir_count, self.scanner.error_count)


def node_path(node):
    """沿父节点向上拼出完整路径。"""
    parts = []
    while node is not None and node.parent is not None and node.parent.parent is not None:
        parts.append(node.name)
        node = node.parent
    root_path = node.name if node is not None else ""
    return os.path.join(root_path, *reversed(parts))


class DirModel(QAbstractItemModel):
    """把扫描结果（DirNode 树）接到 QTreeView 上。"""

    SORT_ROLE = Qt.UserRole

    def __init__(self, parent=None):
        super().__init__(parent)
        self._top = DirNode("", None, 0, 0)  # 不显示的虚拟根，扫描出的根目录是它唯一的子节点
        self._top.children = []

    def set_root(self, root):
        self.beginResetModel()
        self._top.children = []
        if root is not None:
            root.parent = self._top
            root.row = 0
            self._top.children = [root]
        self.endResetModel()

    def has_data(self):
        return bool(self._top.children)

    def root_node(self):
        return self._top.children[0] if self._top.children else None

    def node(self, index):
        return index.internalPointer() if index.isValid() else self._top

    def index(self, row, column, parent=QModelIndex()):
        children = self.node(parent).children
        if not parent.isValid() and not children or row >= len(children) or row < 0:
            return QModelIndex()
        return self.createIndex(row, column, children[row])

    def parent(self, index):
        if not index.isValid():
            return QModelIndex()
        parent = index.internalPointer().parent
        if parent is None or parent is self._top:
            return QModelIndex()
        return self.createIndex(parent.row, 0, parent)

    def rowCount(self, parent=QModelIndex()):
        if parent.isValid() and parent.column() != 0:
            return 0
        return len(self.node(parent).children)

    def columnCount(self, parent=QModelIndex()):
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return COLUMNS[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        node, col = index.internalPointer(), index.column()
        if role == Qt.DisplayRole:
            if col == 0:
                return printable(node.name if node.parent is not self._top else os.path.basename(node.name) or node.name)
            if col == 1:
                return format_size(node.size)
            if col == 2:
                return f"{node.direct:,}"
            if col == 3:
                return f"{node.total:,}"
            if col == 4:
                return format_time(node.mtime)
            return printable(node_path(node))
        if role == self.SORT_ROLE:
            return (printable(node.name).lower(), node.size, node.direct, node.total, node.mtime,
                    printable(node_path(node)))[col]
        if role == Qt.TextAlignmentRole and col in (1, 2, 3):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ForegroundRole and node.error:
            return QColor("#b36b00")
        if role == Qt.ToolTipRole and node.error:
            return "无法读取此文件夹的内容（可能没有权限），大小可能偏小"
        return None


class FilterProxy(QSortFilterProxyModel):
    """按名称、最小大小、修改日期筛选，并负责排序。

    命中的文件夹的所有上级文件夹也会保留，这样才能看出它在哪里。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setRecursiveFilteringEnabled(True)
        self.text = ""
        self.min_size = 0
        self.before = None  # 时间戳；只保留修改时间早于它的文件夹

    @property
    def active(self):
        return bool(self.text or self.min_size or self.before is not None)

    def set_filter(self, text, min_size, before):
        self.text, self.min_size, self.before = text.strip().lower(), min_size, before
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        if not self.active:
            return True
        source = self.sourceModel()
        node = source.node(source.index(row, 0, parent))
        if self.text and self.text not in node.name.lower():
            return False
        if node.size < self.min_size:
            return False
        return self.before is None or node.mtime < self.before

    def lessThan(self, left, right):
        a, b, col = left.internalPointer(), right.internalPointer(), left.column()
        if col == 1:
            return a.size < b.size
        if col == 2:
            return a.direct < b.direct
        if col == 3:
            return a.total < b.total
        if col == 4:
            return a.mtime < b.mtime
        if col == 5:
            return node_path(a) < node_path(b)
        return a.name.lower() < b.name.lower()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("磁盘空间查看器")
        self.resize(1100, 700)
        self.thread = None
        self.scan_started = 0.0
        self.model = DirModel(self)
        self.proxy = FilterProxy(self)
        self.proxy.setSourceModel(self.model)
        self.filter_timer = QTimer(self, singleShot=True, interval=300)
        self.filter_timer.timeout.connect(self.apply_filter)

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.addLayout(self._build_scan_bar())
        layout.addLayout(self._build_filter_bar())
        layout.addWidget(self._build_tree(), 1)
        layout.addLayout(self._build_status_bar())
        self.setCentralWidget(central)
        self.refresh_drives()
        self.set_scanning(False)

    def _build_scan_bar(self):
        bar = QHBoxLayout()
        bar.addWidget(QLabel("磁盘:"))
        self.drive_box = QComboBox()
        self.drive_box.setMinimumWidth(480)
        bar.addWidget(self.drive_box, 1)
        self.refresh_btn = QPushButton("刷新磁盘")
        self.refresh_btn.clicked.connect(self.refresh_drives)
        self.browse_btn = QPushButton("选择文件夹...")
        self.browse_btn.clicked.connect(self.choose_folder)
        self.scan_btn = QPushButton("开始扫描")
        self.scan_btn.clicked.connect(self.start_scan)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.cancel_scan)
        for button in (self.refresh_btn, self.browse_btn, self.scan_btn, self.cancel_btn):
            bar.addWidget(button)
        return bar

    def _build_filter_bar(self):
        bar = QHBoxLayout()
        self.search_edit = QLineEdit(placeholderText="按文件夹名称搜索")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.filter_timer.start)
        bar.addWidget(self.search_edit, 1)
        bar.addWidget(QLabel("大小不小于"))
        self.size_spin = QDoubleSpinBox(maximum=1e9, decimals=2)
        self.size_spin.valueChanged.connect(self.filter_timer.start)
        self.unit_box = QComboBox()
        self.unit_box.addItems(SIZE_UNITS)
        self.unit_box.setCurrentText("GB")
        self.unit_box.currentIndexChanged.connect(self.filter_timer.start)
        bar.addWidget(self.size_spin)
        bar.addWidget(self.unit_box)
        self.before_check = QCheckBox("修改时间早于")
        self.before_check.toggled.connect(self.filter_timer.start)
        self.before_date = QDateEdit(QDate.currentDate(), calendarPopup=True)
        self.before_date.setDisplayFormat("yyyy-MM-dd")
        self.before_date.dateChanged.connect(self.filter_timer.start)
        bar.addWidget(self.before_check)
        bar.addWidget(self.before_date)
        self.clear_btn = QPushButton("清除筛选")
        self.clear_btn.clicked.connect(self.clear_filter)
        bar.addWidget(self.clear_btn)
        return bar


    def _build_tree(self):
        self.tree = QTreeView()
        self.tree.setModel(self.proxy)
        self.proxy.setSortRole(DirModel.SORT_ROLE)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(1, Qt.DescendingOrder)  # 默认把最大的文件夹排在最前
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionBehavior(QTreeView.SelectRows)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.show_menu)
        header = self.tree.header()
        header.setStretchLastSection(True)
        self.tree.setColumnWidth(0, 340)
        self.tree.setColumnWidth(1, 120)
        self.tree.setColumnWidth(2, 100)
        self.tree.setColumnWidth(3, 100)
        self.tree.setColumnWidth(4, 185)
        return self.tree

    def _build_status_bar(self):
        bar = QHBoxLayout()
        self.status = QLabel("请选择磁盘或文件夹，然后点击“开始扫描”")
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.progress_bar = QProgressBar(maximum=0, maximumWidth=160)  # 范围 0-0 表示不定进度
        self.export_btn = QPushButton("导出 CSV / Excel...")
        self.export_btn.clicked.connect(self.export)
        bar.addWidget(self.status, 1)
        bar.addWidget(self.progress_bar)
        bar.addWidget(self.export_btn)
        return bar

    # ---- 磁盘与扫描 ----

    def refresh_drives(self):
        current = self.drive_box.currentData()
        self.drive_box.clear()
        for d in list_drives():
            kind = "外接" if d.removable else "内置"
            used = d.total - d.free
            text = (f"[{kind}] {d.mountpoint}    {d.device or '-'}  {d.fstype}    "
                    f"已用 {format_size(used)} / 共 {format_size(d.total)}，剩余 {format_size(d.free)}")
            self.drive_box.addItem(printable(text), d.mountpoint)
        index = self.drive_box.findData(current) if current else -1
        self.drive_box.setCurrentIndex(max(index, 0))

    def choose_folder(self):
        start = self.drive_box.currentData() or "/"
        path = QFileDialog.getExistingDirectory(self, "选择要扫描的文件夹", start)
        if path:
            self.drive_box.insertItem(0, f"[文件夹] {path}", path)
            self.drive_box.setCurrentIndex(0)
            self.start_scan()

    def set_scanning(self, scanning):
        for widget in (self.drive_box, self.refresh_btn, self.browse_btn, self.scan_btn):
            widget.setEnabled(not scanning)
        self.cancel_btn.setEnabled(scanning)
        self.progress_bar.setVisible(scanning)
        self.export_btn.setEnabled(not scanning and self.model.has_data())

    def start_scan(self):
        path = self.drive_box.currentData()
        if not path or self.thread is not None:
            return
        self.model.set_root(None)
        self.scan_started = time.monotonic()
        self.thread = ScanThread(path, self)
        self.thread.progress.connect(self.on_progress)
        self.thread.done.connect(self.on_done)
        self.thread.failed.connect(self.on_failed)
        self.thread.finished.connect(self.on_thread_finished)
        self.set_scanning(True)
        self.status.setText(f"正在扫描 {path} ...")
        self.thread.start()

    def cancel_scan(self):
        if self.thread:
            self.thread.cancel()
            self.cancel_btn.setEnabled(False)
            self.status.setText("正在取消...")

    def on_progress(self, dirs, size, path):
        self.status.setText(f"已读取 {dirs} 个文件夹，累计 {format_size(size)}    {path}")

    def on_done(self, root, dir_count, error_count):
        if root is None:
            self.status.setText("已取消扫描")
            return
        self.model.set_root(root)
        elapsed = time.monotonic() - self.scan_started
        text = f"扫描完成：共 {dir_count} 个文件夹，总占用 {format_size(root.size)}，用时 {elapsed:.1f} 秒"
        if error_count:
            text += f"；{error_count} 个文件夹无法读取（橙色显示，大小可能偏小）"
        self.status.setText(text)
        self.apply_filter()
        top = self.proxy.index(0, 0)
        self.tree.expand(top)
        self.tree.setCurrentIndex(top)

    def on_failed(self, message):
        self.status.setText("扫描失败")
        QMessageBox.warning(self, "扫描失败", message)

    def on_thread_finished(self):
        self.thread.deleteLater()
        self.thread = None
        self.set_scanning(False)


    # ---- 搜索与筛选 ----

    def apply_filter(self):
        min_size = int(self.size_spin.value() * SIZE_UNITS[self.unit_box.currentText()])
        before = None
        if self.before_check.isChecked():
            d = self.before_date.date()
            before = datetime(d.year(), d.month(), d.day()).timestamp()  # 当天 0 点
        self.proxy.set_filter(self.search_edit.text(), min_size, before)
        if not self.model.has_data():
            return
        if self.proxy.active:
            if self.count_rows(EXPAND_LIMIT + 1) <= EXPAND_LIMIT:
                self.tree.expandAll()  # 结果不多时全部展开，方便直接看到命中的文件夹
            matches = self.count_rows(10 ** 9)
            self.status.setText(f"筛选结果：{matches} 个文件夹（包含为显示层级而保留的上级文件夹）")
        else:
            self.tree.collapseAll()
            self.tree.expand(self.proxy.index(0, 0))

    def clear_filter(self):
        for widget in (self.search_edit, self.size_spin, self.before_check):
            widget.blockSignals(True)
        self.search_edit.clear()
        self.size_spin.setValue(0)
        self.before_check.setChecked(False)
        for widget in (self.search_edit, self.size_spin, self.before_check):
            widget.blockSignals(False)
        self.apply_filter()

    def count_rows(self, limit):
        """统计当前可见（通过筛选）的行数，到达 limit 就停止。"""
        count, stack = 0, [QModelIndex()]
        while stack and count < limit:
            parent = stack.pop()
            rows = self.proxy.rowCount(parent)
            count += rows
            stack.extend(self.proxy.index(r, 0, parent) for r in range(rows))
        return count

    # ---- 右键菜单 ----

    def path_of(self, proxy_index):
        return node_path(self.proxy.mapToSource(proxy_index).internalPointer())

    def show_menu(self, pos):
        index = self.tree.indexAt(pos)
        if not index.isValid():
            return
        path = self.path_of(index)
        menu = QMenu(self)
        open_action = menu.addAction("在文件管理器中打开")
        copy_action = menu.addAction("复制路径")
        chosen = menu.exec_(self.tree.viewport().mapToGlobal(pos))
        if chosen is open_action:
            self.open_in_file_manager(path)
        elif chosen is copy_action:
            QApplication.clipboard().setText(printable(path))

    def open_in_file_manager(self, path):
        if not os.path.isdir(path):
            QMessageBox.information(self, "无法打开", f"文件夹已不存在：\n{printable(path)}")
            return
        try:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            QMessageBox.warning(self, "无法打开", f"无法启动 xdg-open：{exc}")

    # ---- 导出 ----

    def visible_rows(self):
        """按界面当前的排序和筛选，深度优先收集可见的文件夹。"""
        rows, stack = [], [self.proxy.index(r, 0) for r in reversed(range(self.proxy.rowCount()))]
        while stack:
            index = stack.pop()
            rows.append(self.proxy.mapToSource(index).internalPointer())
            stack.extend(self.proxy.index(r, 0, index) for r in reversed(range(self.proxy.rowCount(index))))
        return rows

    def export(self):
        path, selected = QFileDialog.getSaveFileName(
            self, "导出", "文件夹占用空间.csv", "CSV 文件 (*.csv);;Excel 文件 (*.xlsx)")
        if not path:
            return
        if not path.lower().endswith((".csv", ".xlsx")):
            path += ".xlsx" if "xlsx" in selected else ".csv"
        header = ["名称", "占用空间（字节）", "占用空间", "直接项目数", "全部项目数", "修改时间", "路径"]
        rows = [[printable(n.name if n.parent.parent is not None else os.path.basename(n.name) or n.name),
                 n.size, format_size(n.size), n.direct, n.total, format_time(n.mtime),
                 printable(node_path(n))]
                for n in self.visible_rows()]
        try:
            if path.lower().endswith(".xlsx"):
                if len(rows) >= XLSX_MAX_ROWS:
                    raise ValueError(f"行数超过 Excel 上限（{XLSX_MAX_ROWS - 1}），请改用 CSV 或先筛选")
                write_xlsx(path, header, rows)
            else:
                write_csv(path, header, rows)
        except (OSError, ValueError, ImportError) as exc:
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        self.status.setText(f"已导出 {len(rows)} 行到 {path}")

    def closeEvent(self, event):
        if self.thread:
            self.thread.cancel()
            self.thread.wait()
        super().closeEvent(event)


def _safe_text(value):
    """文件夹名以 = + - @ 开头时，表格软件会当成公式执行；加一个单引号让它按文本显示。"""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig 让 Excel 正确识别中文
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows([_safe_text(c) for c in row] for row in rows)


def write_xlsx(path, header, rows):
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    wb = Workbook()
    ws = wb.active
    ws.title = "文件夹占用空间"
    ws.append(header)
    for row in rows:
        ws.append([ILLEGAL_CHARACTERS_RE.sub("", c) if isinstance(c, str) else c for c in row])
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"  # 强制按文本保存，不当作公式
    for column, width in zip("ABCDEFG", (40, 20, 14, 12, 12, 20, 80)):
        ws.column_dimensions[column].width = width
    ws.freeze_panes = "A2"
    wb.save(path)


def main():
    app = QApplication(sys.argv)
    translator = QTranslator()  # 让文件选择框等系统自带的按钮显示中文（找不到翻译文件时保持英文）
    if translator.load("qtbase_zh_CN", QLibraryInfo.location(QLibraryInfo.TranslationsPath)):
        app.installTranslator(translator)
    window = MainWindow()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
