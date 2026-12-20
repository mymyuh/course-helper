#!/usr/bin/env python3
"""Expand Luogu training lists (题单/团队作业) into LocalJudgeAgent benchmark JSON."""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import requests

ROOT = Path(os.environ.get("LOCALJUDGE_HOME") or Path(__file__).resolve().parent).resolve()
TRAINING_ID_RE = re.compile(r"^(?:https?://www\.luogu\.com\.cn/training/(\d+).*|(\d+))$")
PID_RE = re.compile(r"^[PBUT]\d+$", re.I)
CONTEXT_RE = re.compile(r'<script id="lentille-context"[^>]*>(.*?)</script>', re.S)


def parse_training_id(value):
    match = TRAINING_ID_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f"不是有效的洛谷题单链接或编号: {value}")
    return match.group(1) or match.group(2)


def _has_training_data(html):
    """True when the page actually contains the training's problem list."""
    match = CONTEXT_RE.search(html)
    if not match:
        return False
    try:
        data = json.loads(match.group(1)).get("data", {})
    except Exception:
        return False
    training = data.get("training") or {}
    return bool(training.get("problems")) or bool(data.get("problems"))


LOGIN_HINT = ("洛谷账号未登录或登录已失效：请回到软件点「登录洛谷」完成登录后再运行。")

def fetch_training_via_browser(training_id):
    """Open the training page with the persistent logged-in Playwright profile."""
    from luogu_main import login_detected, open_context, playwright_api, require_gui
    require_gui()
    sync_playwright = playwright_api()
    with sync_playwright() as playwright:
        context = open_context(playwright)
        html = ""
        try:
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto("https://www.luogu.com.cn/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1800)
            except Exception:
                pass
            if not login_detected(page):
                raise RuntimeError(LOGIN_HINT)
            for attempt in range(1, 5):
                try:
                    page.goto(f"https://www.luogu.com.cn/training/{training_id}",
                              wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(2500 if attempt == 1 else 1500 * attempt)
                    if not login_detected(page):
                        raise RuntimeError(LOGIN_HINT)
                    html = page.content()
                except RuntimeError:
                    raise
                except Exception as exc:  # transient navigation/page read failure
                    print(f"[题单] {training_id} 第 {attempt} 次读取页面失败（{exc}），重试…",
                          file=sys.stderr, flush=True)
                    continue
                if _has_training_data(html):
                    break
                # 洛谷偶发返回“没有权限请求此资源”等瞬时错误页，刷新重试
                print(f"[题单] {training_id} 第 {attempt} 次未读到题单数据，重试…",
                      file=sys.stderr, flush=True)
        finally:
            context.close()
    return parse_training_html(html, training_id)


def fetch_training(training_id, cookie=None):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if cookie:
        headers["Cookie"] = cookie
    response = requests.get(
        f"https://www.luogu.com.cn/training/{training_id}",
        headers=headers, timeout=(10, 30),
    )
    if response.status_code != 200:
        if response.status_code in (401, 403):
            raise RuntimeError(
                f"题单 {training_id} 需要登录 (HTTP {response.status_code})；"
                "请加 --browser 使用已登录浏览器，或设置 LUOGU_COOKIE / --cookie"
            )
        raise RuntimeError(f"题单 {training_id} 获取失败 (HTTP {response.status_code})")
    return parse_training_html(response.text, training_id)


def parse_training_html(html, training_id):
    match = CONTEXT_RE.search(html)
    if not match:
        raise RuntimeError(
            f"题单 {training_id} 页面里没有找到题单数据；可能是私有题单或页面结构已变"
        )
    data = json.loads(match.group(1)).get("data", {})
    training = data.get("training") or {}
    problems = training.get("problems") or data.get("problems") or []
    pids = []
    skipped = []
    for item in problems:
        pid = str(item.get("pid") or item.get("problemId") or "").strip().upper()
        if PID_RE.fullmatch(pid):
            pids.append(pid)
        elif pid:
            skipped.append(pid)
    name = str(training.get("name") or f"training_{training_id}")
    return {
        "id": str(training_id),
        "name": name,
        "deadline": training.get("deadline"),
        "problemCount": training.get("problemCount"),
        "pids": pids,
        "skipped": skipped,
    }


def safe_filename(text):
    return re.sub(r'[\\/:*?"<>|\s]+', "_", text).strip("_")[:60] or "training"


def main():
    parser = argparse.ArgumentParser(description="把洛谷题单/团队作业展开成 benchmark JSON")
    parser.add_argument("trainings", nargs="+", help="题单链接或数字编号，可多个")
    parser.add_argument("--out-dir", default=str(ROOT / "benchmarks"))
    parser.add_argument("--cookie", default=os.environ.get("LUOGU_COOKIE", ""),
                        help="洛谷登录 Cookie（团队私有题单需要；默认读取 LUOGU_COOKIE）")
    parser.add_argument("--no-fetch-problems", action="store_true",
                        help="只生成清单，不预先抓取每道题面")
    parser.add_argument("--browser", action="store_true",
                        help="用已登录的持久化浏览器读取题单（团队私有题单用）")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    failures = 0
    for raw in args.trainings:
        try:
            training_id = parse_training_id(raw)
            info = (fetch_training_via_browser(training_id) if args.browser
                    else fetch_training(training_id, args.cookie))
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] {raw}: {exc}", file=sys.stderr)
            failures += 1
            continue
        if not info["pids"]:
            print(f"[警告] 题单 {info['id']} 《{info['name']}》 没解析到题目", file=sys.stderr)
            failures += 1
            continue
        safe_name = safe_filename(f"training_{info['id']}_{info['name']}")
        benchmark = {
            "name": safe_name,
            "platform": "luogu",
            "source_training": info["id"],
            "problems": [{"id": pid} for pid in info["pids"]],
        }
        path = out_dir / f"{safe_name}.json"
        path.write_text(
            json.dumps(benchmark, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"[题单] {info['id']} 《{info['name']}》 共 {len(info['pids'])} 题 -> {path}")
        if info["deadline"]:
            print(f"       截止时间: {info['deadline']}")
        if info["skipped"]:
            print(f"       跳过非 P/B/T/U 题号: {', '.join(info['skipped'][:10])}")
        if not args.no_fetch_problems:
            import luogu
            ok = 0
            for pid in info["pids"]:
                try:
                    luogu.load_or_fetch(pid)
                    ok += 1
                except Exception as exc:  # noqa: BLE001
                    print(f"[抓题失败] {pid}: {exc}", file=sys.stderr)
            print(f"[题面] 已缓存 {ok}/{len(info['pids'])} 道")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
