# -*- coding: utf-8 -*-
"""HTML 界面版开发入口（pywebview 桌面内嵌 WebView2，不是浏览器窗口）。

用法（在 Python源码_v1.1.3 目录下）：
    python tools\\run_webui.py            # 打开完整界面（托盘 + 热键全部生效）
    python tools\\run_webui.py --smoke    # 冒烟自测：开窗→验证渲染/桥接→自动关闭

生产入口是根目录的 AutoTyper.pyw（含单实例 / --hidden / --settings）。
"""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 开发运行时把数据隔离到 webui_test_data，不碰正式部署目录
os.environ.setdefault("AUTOTYPER_DATA_DIR", os.path.join(ROOT, "webui_test_data"))

from autotyper.webview_gui import run_webui  # noqa: E402


def main() -> int:
    smoke = "--smoke" in sys.argv
    if not smoke:
        print("=" * 58)
        print("打字助手 · HTML 界面版（开发运行）")
        print("  测试数据目录：%s" % os.environ["AUTOTYPER_DATA_DIR"])
        print("  关闭窗口即退出；打包版请双击「打字助手.exe」")
        print("=" * 58)
    return run_webui(smoke=smoke)


if __name__ == "__main__":
    sys.exit(main())
