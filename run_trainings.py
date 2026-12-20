#!/usr/bin/env python3
"""One-shot batch runner: expand several Luogu training links, then run each
with LocalJudgeAgent (solve -> compile -> sample -> submit -> wait verdict).

Usage:
    python run_trainings.py https://www.luogu.com.cn/training/1062907 1062908 ...
"""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("LOCALJUDGE_HOME") or Path(__file__).resolve().parent).resolve()
sys.path.insert(0, str(ROOT))

from fetch_training import fetch_training_via_browser, parse_training_id, safe_filename  # noqa: E402


def expand(raw):
    tid = parse_training_id(raw)
    info = fetch_training_via_browser(tid)
    if not info["pids"]:
        raise RuntimeError(f"题单 {tid} 没有解析到题目")
    safe_name = safe_filename(f"training_{tid}_{info['name']}")
    benchmark = {
        "name": safe_name,
        "platform": "luogu",
        "source_training": info["id"],
        "problems": [{"id": pid} for pid in info["pids"]],
    }
    out_dir = ROOT / "benchmarks"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{safe_name}.json"
    path.write_text(
        __import__("json").dumps(benchmark, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return info, path


def main():
    parser = argparse.ArgumentParser(description="批量完成多个洛谷团队题单")
    parser.add_argument("trainings", nargs="+", help="题单链接或数字编号，可多个")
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
            cwd=str(ROOT), check=False,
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
