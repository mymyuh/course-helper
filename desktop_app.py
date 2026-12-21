#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""课业助手 v2.0 · 桌面版入口

开发模式运行:   python desktop_app.py
打包后运行:     课业助手.exe

冻结（PyInstaller）模式下同一个 exe 还负责执行子脚本：
    exe [-u] path/to/script.py [args...]
这样 batch.py 里现有的 sys.executable + 脚本路径 调用方式无需改动。
"""

import os
import runpy
import sys
import threading
import time
from pathlib import Path

APP_TITLE = "课业助手"


def app_home():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def ensure_stdio():
    """在 windowed 打包模式下补齐 stdout/stderr，避免 print 报错。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
        else:
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass
    if sys.stdin is None:
        sys.stdin = open(os.devnull, "r", encoding="utf-8")


def configure_browser_path():
    """冻结后 Playwright 默认去 exe 内部找浏览器，这里指回本机已安装的浏览器目录。"""
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return
    candidates = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "ms-playwright")
    candidates.append(Path.home() / "AppData" / "Local" / "ms-playwright")
    for candidate in candidates:
        if candidate.is_dir():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(candidate)
            return


def dispatch_script(argv):
    """冻结模式下把 `exe [-u] xxx.py args` 当作执行 Python 脚本。"""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg.startswith("-"):
            if arg in ("-c", "-m"):
                return False
            i += 1
            continue
        break
    if i >= len(argv):
        return False
    candidate = argv[i]
    if not candidate.lower().endswith(".py"):
        return False
    script = Path(candidate)
    if not script.is_absolute():
        script = (Path.cwd() / script).resolve()
    if not script.is_file():
        return False
    os.environ["LOCALJUDGE_HOME"] = str(app_home())
    sys.argv = [str(script)] + argv[i + 1:]
    script_dir = str(script.parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    runpy.run_path(str(script), run_name="__main__")
    return True


def run_desktop():
    home = app_home()
    os.environ["LOCALJUDGE_HOME"] = str(home)
    if str(home) not in sys.path:
        sys.path.insert(0, str(home))

    import taskboard

    ui_path = home / "desktop_ui.html"
    if ui_path.is_file():
        taskboard.PAGE_TEMPLATE = ui_path.read_text(encoding="utf-8")

    board = taskboard.Board()
    board.auto = False  # 桌面版由用户手动点“开始运行”
    taskboard.BOARD = board

    stop_event = threading.Event()
    threading.Thread(target=taskboard.watcher_loop, args=(stop_event,), daemon=True).start()

    preferred = int(os.environ.get("LOCALJUDGE_DESKTOP_PORT") or 8765)
    port = taskboard.find_free_port(preferred)
    server = taskboard.ThreadingHTTPServer(("127.0.0.1", port), taskboard.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"

    if os.environ.get("LOCALJUDGE_DESKTOP_HEADLESS") == "1":
        print(f"[{APP_TITLE}] server only: {url}", flush=True)
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            stop_event.set()
            if board.worker_alive:
                board.stop()
            server.shutdown()
        return

    import webview

    window = webview.create_window(
        APP_TITLE,
        url,
        width=1280,
        height=840,
        min_size=(1000, 660),
        background_color="#eef2f8",
    )

    def any_task_running():
        return bool(board.worker_alive or taskboard.CHIGUAN.snapshot().get("busy"))

    def stop_all_tasks():
        if board.worker_alive:
            board.stop()
        if taskboard.CHIGUAN.snapshot().get("busy"):
            taskboard.CHIGUAN.stop()

    def on_closing():
        if any_task_running():
            try:
                return bool(window.create_confirmation_dialog(
                    "任务正在运行",
                    "关闭窗口会立即停止当前任务并退出软件，确定要退出吗？"))
            except Exception:
                return True
        return True

    try:
        window.events.closing += on_closing
    except Exception:
        pass

    try:
        webview.start(debug=False)
    finally:
        stop_event.set()
        stop_all_tasks()
        if board.worker_alive:
            for _ in range(30):
                if not board.worker_alive:
                    break
                time.sleep(0.1)
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass


def main():
    ensure_stdio()
    configure_browser_path()
    if getattr(sys, "frozen", False):
        if dispatch_script(sys.argv[1:]):
            return
    run_desktop()


if __name__ == "__main__":
    main()
