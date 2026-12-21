#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键打包桌面版：生成 dist/课业助手/ 文件夹。"""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_NAME = "课业助手"
DIST = ROOT / "dist"
BUILD = ROOT / "build"

# 子进程会用 exe 直接执行这些脚本，因此它们要放在 exe 旁边
RUNTIME_FILES = [
    "agent.py",
    "batch.py",
    "luogu.py",
    "luogu_main.py",
    "fetch_training.py",
    "oj.py",
    "codeforces.py",
    "codeforces_main.py",
    "summarize.py",
    "taskboard.py",
    "chiguan.py",
    "credentials.py",
    "desktop_ui.html",
    "winutil.py",
    "使用说明.txt",
]

HIDDEN_IMPORTS = [
    "agent",
    "batch",
    "luogu",
    "luogu_main",
    "fetch_training",
    "oj",
    "codeforces",
    "codeforces_main",
    "summarize",
    "winutil",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "webview.platforms.win32",
]


def main():
    lite = "--lite" in sys.argv[1:]
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onedir", "--windowed",
        "--name", APP_NAME,
        "--distpath", str(DIST),
        "--workpath", str(BUILD),
        "--specpath", str(BUILD),
        "--collect-all", "playwright",
        "--hidden-import", "webview",
    ]
    for name in HIDDEN_IMPORTS:
        args += ["--hidden-import", name]
    args.append(str(ROOT / "desktop_app.py"))

    print("Running PyInstaller ...", flush=True)
    result = subprocess.run(args, cwd=str(ROOT))
    if result.returncode != 0:
        print("PyInstaller failed with code", result.returncode, flush=True)
        return result.returncode

    app_dir = DIST / APP_NAME
    if not app_dir.is_dir():
        print("dist folder not found:", app_dir, flush=True)
        return 1

    for name in RUNTIME_FILES:
        src = ROOT / name
        if src.is_file():
            shutil.copy2(src, app_dir / name)
            print("copied", name, flush=True)
        else:
            print("WARN missing", name, flush=True)

    mingw_src = ROOT / "mingw64"
    mingw_dst = app_dir / "mingw64"
    if lite:
        print("lite build: skipping bundled mingw64", flush=True)
    elif mingw_src.is_dir() and (mingw_src / "bin" / "g++.exe").is_file():
        if mingw_dst.exists():
            shutil.rmtree(mingw_dst)
        shutil.copytree(mingw_src, mingw_dst)
        print("bundled mingw64 ->", mingw_dst, flush=True)
    else:
        print("WARN mingw64 not found at", mingw_src, "-> building without bundled g++", flush=True)

    exe = app_dir / f"{APP_NAME}.exe"
    print("=" * 60)
    print("Build done:", exe, "exists:", exe.is_file())
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
