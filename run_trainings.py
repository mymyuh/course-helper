#!/usr/bin/env python3
"""One-shot batch runner: expand several Luogu training links, then run each
with LocalJudgeAgent (solve -> compile -> sample -> submit -> wait verdict).

Usage:
    python run_trainings.py https://www.luogu.com.cn/training/1062907 1062908 ...
"""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from winutil import HIDDEN_CREATIONFLAGS

ROOT = Path(os.environ.get("LOCALJUDGE_HOME") or Path(__file__).resolve().parent).resolve()
sys.path.insert(0, str(ROOT))

from fetch_training import fetch_via_browser, parse_source, write_benchmark  # noqa: E402


def expand(raw):
    kind, source_id = parse_source(raw)
    info = fetch_via_browser(kind, source_id)
    if not info["pids"]:
        raise RuntimeError(f"{'比赛' if kind == 'contest' else '题单'} {source_id} 没有解析到题目")
    path, _ = write_benchmark(info, ROOT / "benchmarks")
    return info, path


def main():
    parser = argparse.ArgumentParser(description="批量完成多个洛谷团队题单/比赛")
    parser.add_argument("trainings", nargs="+", help="题单/比赛链接或数字编号，可多个")
    parser.add_argument("--dry-run", action="store_true", help="只展开题单，不提交")
    args = parser.parse_args()

    results = []
    for raw in args.trainings:
        started = time.time()
        print("=" * 70)
        print(f"[题单] {raw}", flush=True)
        try:
            info, bench = expand(raw)
        except Exception as exc:  # noqa: BLE001
            print(f"[失败] 展开题单: {exc}", flush=True)
            results.append((raw, "EXPAND_FAILED", str(exc)))
            continue
        print(f"[题单] 《{info['name']}》 共 {len(info['pids'])} 题", flush=True)
        if info.get("deadline"):
            print(f"[题单] 截止: {info['deadline']}", flush=True)
        if args.dry_run:
            results.append((raw, info["name"], f"{len(info['pids'])} 题 (dry-run)"))
            continue
        proc = subprocess.run(
            [sys.executable, "-u", str(ROOT / "batch.py"), str(bench), "--real-oj"],
            cwd=str(ROOT), check=False, creationflags=HIDDEN_CREATIONFLAGS,
        )
        elapsed = time.time() - started
        status = "DONE" if proc.returncode == 0 else f"EXIT {proc.returncode}"
        results.append((raw, info["name"], f"{len(info['pids'])} 题, {status}, {elapsed:.0f}s"))

    print("=" * 70)
    print("批量完成情况：")
    for raw, name, detail in results:
        print(f"  - {raw} | {name} | {detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
