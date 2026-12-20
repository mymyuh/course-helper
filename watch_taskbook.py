#!/usr/bin/env python3
"""任务本守护进程：监视 taskbook.txt，自动跑完新粘贴的洛谷题单链接。

启动方式：双击 启动任务本.bat，或运行
    python watch_taskbook.py
可选参数：
    --dry-run   只展开题单，不提交（测试用）
    --once      扫一遍就退出（不常驻）
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(os.environ.get("LOCALJUDGE_HOME") or Path(__file__).resolve().parent).resolve()
sys.path.insert(0, str(ROOT))

BOOK = ROOT / "taskbook.txt"
STATE = ROOT / "taskbook_state.json"
LOG = ROOT / "taskbook_log.md"
BATCH_RUNS = ROOT / "batch_runs"

URL_RE = re.compile(r"training/(\d+)")
BARE_ID_RE = re.compile(r"^\s*(\d{6,})\s*$")


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log_line(text):
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def parse_entries(text):
    """按行提取题单编号，支持完整链接、带说明的链接、纯数字编号。"""
    entries = []
    seen = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = URL_RE.search(line) or BARE_ID_RE.match(line)
        if not m:
            continue
        tid = m.group(1)
        if tid in seen:
            continue
        seen.add(tid)
        entries.append((tid, line))
    return entries


def load_state():
    if STATE.is_file():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}
    return {}


def save_state(state):
    STATE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def append_log(title, lines):
    block = [f"\n## {now_str()}  {title}\n"]
    block += [f"- {line}\n" for line in lines]
    with LOG.open("a", encoding="utf-8") as fh:
        fh.writelines(block)


def expand(tid):
    from fetch_training import fetch_training_via_browser, safe_filename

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
    path.write_text(json.dumps(benchmark, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return info, path


def newest_batch_dir(before):
    if not BATCH_RUNS.is_dir():
        return None
    new_dirs = [p for p in BATCH_RUNS.iterdir()
                if p.is_dir() and p.name not in before]
    if not new_dirs:
        return None
    return max(new_dirs, key=lambda p: p.stat().st_mtime)


def run_one(tid, dry_run=False):
    """返回 (ok, 摘要文本列表)。"""
    try:
        info, bench = expand(tid)
    except Exception as exc:  # noqa: BLE001
        log_line(f"题单 {tid} 展开失败: {exc}")
        return False, [f"展开失败: {exc}（已记录，删除 taskbook_state.json 里该编号可重试）"]

    name = info["name"]
    total = len(info["pids"])
    log_line(f"题单 {tid} 《{name}》 共 {total} 题，开始执行")
    if info.get("deadline"):
        log_line(f"截止时间: {info['deadline']}")
    if dry_run:
        log_line(f"[dry-run] 已展开 -> {bench}")
        return True, [f"《{name}》 {total} 题 (dry-run，未提交)"]

    before = set(p.name for p in BATCH_RUNS.iterdir()) if BATCH_RUNS.is_dir() else set()
    started = time.time()
    proc = subprocess.run(
        [sys.executable, "-u", str(ROOT / "batch.py"), str(bench), "--real-oj"],
        cwd=str(ROOT), check=False,
    )
    elapsed = time.time() - started
    batch_dir = newest_batch_dir(before)
    lines = [f"《{name}》 共 {total} 题，用时 {elapsed:.0f}s，退出码 {proc.returncode}"]
    if batch_dir:
        summary_path = batch_dir / "batch_summary.json"
        if summary_path.is_file():
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            counts = summary.get("counts") or summary
            lines.append("批次汇总: " + json.dumps(counts, ensure_ascii=False))
        lines.append(f"批次目录: {batch_dir}")
    ok = proc.returncode == 0
    log_line("完成: " + "；".join(lines))
    return ok, lines


def process_book(dry_run=False):
    if not BOOK.is_file():
        log_line(f"找不到任务本文件 {BOOK}，请先创建并粘贴链接")
        return 0
    entries = parse_entries(BOOK.read_text(encoding="utf-8", errors="ignore"))
    state = load_state()
    processed = 0
    for tid, raw in entries:
        if tid in state:
            continue
        log_line(f"发现新题单 {tid}: {raw}")
        ok, lines = run_one(tid, dry_run=dry_run)
        state[tid] = {
            "status": "DONE" if ok else "FAILED",
            "time": now_str(),
            "detail": "；".join(lines),
        }
        save_state(state)
        append_log(f"题单 {tid}", lines)
        processed += 1
    return processed


def main():
    parser = argparse.ArgumentParser(description="洛谷团队作业任务本守护进程")
    parser.add_argument("--dry-run", action="store_true", help="只展开题单，不提交")
    parser.add_argument("--once", action="store_true", help="扫描一遍后退出")
    args = parser.parse_args()

    print("=" * 60)
    print("洛谷任务本守护进程已启动")
    print(f"任务本: {BOOK}")
    print("把题单链接粘贴进 taskbook.txt 并保存，程序会自动开始跑。")
    print("按 Ctrl+C 停止。")
    print("=" * 60)
    try:
        while True:
            try:
                process_book(dry_run=args.dry_run)
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001
                log_line(f"扫描异常（继续等待）: {exc}")
            if args.once:
                break
            time.sleep(3)
    except KeyboardInterrupt:
        print("\n已停止监视。")


if __name__ == "__main__":
    main()
