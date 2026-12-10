#!/usr/bin/env bash
# 磁盘空间查看器启动脚本：在项目文件夹下运行 ./start.sh 即可。
cd "$(dirname "$(readlink -f "$0")")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
    echo "未找到 python3，请先安装：sudo apt install python3" >&2
    exit 1
fi

if ! python3 -c "import PyQt5.QtWidgets" >/dev/null 2>&1; then
    echo "缺少 PyQt5，请先安装：" >&2
    echo "    sudo apt install python3-pyqt5" >&2
    echo "或者：pip install PyQt5" >&2
    exit 1
fi

# openpyxl 只用于导出 .xlsx，缺少时不影响查看和导出 CSV
if ! python3 -c "import openpyxl" >/dev/null 2>&1; then
    echo "提示：未安装 openpyxl，无法导出 Excel（.xlsx），CSV 不受影响。" >&2
    echo "    安装：sudo apt install python3-openpyxl" >&2
fi

# Wayland 下 Qt5 会反复打印 "Wayland does not support QWindow::requestActivate()"。
# 这是 Wayland 不允许程序自行抢占焦点的正常限制，不影响使用，这里只屏蔽这一类警告。
# 放在用户已有规则之前，用户自己设置的 QT_LOGGING_RULES 仍可覆盖它。
export QT_LOGGING_RULES="qt.qpa.wayland.warning=false${QT_LOGGING_RULES:+;$QT_LOGGING_RULES}"

exec python3 main.py "$@"
