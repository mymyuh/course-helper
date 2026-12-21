#!/usr/bin/env python3
"""Expand Luogu training lists / contests (题单/团队作业/比赛) into benchmark JSON."""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import requests

ROOT = Path(os.environ.get("LOCALJUDGE_HOME") or Path(__file__).resolve().parent).resolve()
TRAINING_ID_RE = re.compile(r"^(?:https?://www\.luogu\.com\.cn/training/(\d+).*|(\d+))$")
SOURCE_KEY_RE = re.compile(r"^(training|contest):(\d+)$", re.I)
CONTEXT_RE = re.compile(r'<script id="lentille-context"[^>]*>(.*?)</script>', re.S)
PID_RE = re.compile(r"^[PBUT]\d+$", re.I)
LABELS = {"training": "题单", "contest": "比赛"}


def parse_source(value):
    """Parse a training/contest link or internal key into (kind, id).

    Supported values:
      - https://www.luogu.com.cn/training/1062875 (optionally with #/path/query)
      - https://www.luogu.com.cn/contest/357697 (optionally with #problems etc.)
      - bare numeric id (treated as training for backwards compatibility)
      - internal keys ``training:1062875`` / ``contest:357697``
    """
    value = str(value or "").strip()
    key = SOURCE_KEY_RE.fullmatch(value)
    if key:
        return key.group(1).lower(), key.group(2)
    contest = re.search(r"luogu\.com\.cn/contest/(\d+)", value)
    if contest:
        return "contest", contest.group(1)
    training = re.search(r"luogu\.com\.cn/training/(\d+)", value)
    if training:
        return "training", training.group(1)
    if re.fullmatch(r"\d{6,}", value):
        return "training", value
    raise ValueError(f"不是有效的洛谷题单/比赛链接或编号: {value}")


def parse_training_id(value):
    """Backwards-compatible training-only parser."""
    kind, source_id = parse_source(value)
    if kind != "training":
        raise ValueError(f"不是有效的洛谷题单链接或编号: {value}")
    return source_id


def source_url(kind, source_id):
    if kind == "contest":
        return f"https://www.luogu.com.cn/contest/{source_id}"
    return f"https://www.luogu.com.cn/training/{source_id}"


def _context_data(html):
    match = CONTEXT_RE.search(html or "")
    if not match:
        return None, None
    try:
        payload = json.loads(match.group(1))
    except Exception:
        return None, None
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload, payload["data"]
    return payload, {}


def _has_list_data(html, kind="training"):
    """True when the page actually contains the training/contest problem list."""
    _, data = _context_data(html)
    if not isinstance(data, dict):
        return False
    if kind == "contest":
        return bool(data.get("contestProblems")) or (
            bool(data.get("problems")) and "contest" in data
        )
    training = data.get("training") or {}
    return bool(training.get("problems")) or bool(data.get("problems"))


def _has_training_data(html):
    return _has_list_data(html, "training")


def _page_error(html, kind, source_id):
    _, data = _context_data(html)
    data = data or {}
    label = LABELS.get(kind, "题单")
    message = str(data.get("errorMessage") or data.get("error") or "").strip()
    error_type = str(data.get("errorType") or "").strip()
    if kind == "contest" and (message or error_type):
        if any(word in message for word in ("权限", "forbidden", "Forbidden", "private")):
            return (f"没有权限访问比赛 {source_id}：请确认当前洛谷账号已加入对应团队并已报名，"
                    f"或比赛链接是否正确（{message}）")
        return f"无法读取比赛 {source_id}：{message or error_type}"
    if message:
        return f"{label} {source_id} 页面返回错误：{message}"
    return None


LOGIN_HINT = "洛谷账号未登录或登录已失效：请回到软件点「登录洛谷」完成登录后再运行。"
CAPTCHA_HINT = "洛谷弹出验证码/安全验证：请在弹出的浏览器窗口中完成验证后重试。"


CONTEST_RECORDS_JS = """async (url) => {
    const r = await fetch(url, {credentials: 'include', headers: {'x-lentille-request': 'content-only'}});
    if (!r.ok) return {__error: r.status};
    const j = await r.json();
    const recs = (j && j.data && j.data.records) || {};
    return {
        count: recs.count || 0,
        result: (recs.result || []).map(x => ({
            status: x.status,
            pid: x.problem ? x.problem.pid : null,
            contest: x.contest ? x.contest.id : null,
        })),
    };
}"""


def fetch_contest_accepted(page, uid, contest_id):
    """Read contest-scoped AC records of the logged-in user.

    Returns (set_of_accepted_pids, ok).  Only submissions made inside this
    contest count: a problem the user already AC'd in a training list shows up
    as globally accepted on the contest page, but has no contest submission
    record and must still be submitted here.
    """
    accepted = set()
    total = None
    fetched = 0
    page_no = 1
    while page_no <= 50:
        url = (f"https://www.luogu.com.cn/record/list?user={uid}&contestId={contest_id}"
               f"&page={page_no}&_contentOnly=1")
        payload = None
        for attempt in range(1, 4):
            try:
                payload = page.evaluate(CONTEST_RECORDS_JS, url)
            except Exception as exc:  # noqa: BLE001
                payload = None
                print(f"[比赛] {contest_id} 读取比赛提交记录失败（{exc}），重试…",
                      file=sys.stderr, flush=True)
            if isinstance(payload, dict) and isinstance(payload.get("result"), list):
                break
            payload = None
            try:
                page.wait_for_timeout(800 * attempt)
            except Exception:
                pass
        if payload is None:
            return accepted, False
        result = payload.get("result") or []
        if total is None:
            try:
                total = int(payload.get("count") or 0)
            except (TypeError, ValueError):
                total = 0
        for item in result:
            if not isinstance(item, dict):
                continue
            try:
                status = int(item.get("status"))
            except (TypeError, ValueError):
                status = -1
            pid = str(item.get("pid") or "").strip().upper()
            cid = item.get("contest")
            if status == 12 and pid and (cid is None or str(cid) == str(contest_id)):
                accepted.add(pid)
        fetched += len(result)
        if not result or fetched >= total:
            break
        page_no += 1
    return accepted, True


def fetch_via_browser(kind, source_id):
    """Open the training/contest page with the persistent logged-in profile."""
    from luogu_main import (captcha_visible, current_user, login_detected, open_context,
                            playwright_api, require_gui)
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
                if captcha_visible(page):
                    raise RuntimeError(CAPTCHA_HINT)
                raise RuntimeError(LOGIN_HINT)
            for attempt in range(1, 5):
                try:
                    page.goto(source_url(kind, source_id),
                              wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(2500 if attempt == 1 else 1500 * attempt)
                    if not login_detected(page):
                        if captcha_visible(page):
                            raise RuntimeError(CAPTCHA_HINT)
                        raise RuntimeError(LOGIN_HINT)
                    html = page.content()
                except RuntimeError:
                    raise
                except Exception as exc:  # transient navigation/page read failure
                    print(f"[{LABELS.get(kind, '题单')}] {source_id} 第 {attempt} 次读取页面失败（{exc}），重试…",
                          file=sys.stderr, flush=True)
                    continue
                if _has_list_data(html, kind):
                    break
                # 洛谷偶发返回“没有权限请求此资源”等瞬时错误页，刷新重试
                print(f"[{LABELS.get(kind, '题单')}] {source_id} 第 {attempt} 次未读到题目列表，重试…",
                      file=sys.stderr, flush=True)
            error = _page_error(html, kind, source_id)
            if error and not _has_list_data(html, kind):
                raise RuntimeError(error)
            info = parse_source_html(html, source_id, kind=kind)
            if kind == "contest":
                user = current_user(page)
                uid = user.get("uid") if isinstance(user, dict) else None
                accepted, ok = (fetch_contest_accepted(page, uid, source_id)
                                if uid else (set(), False))
                if not ok:
                    print(f"[比赛] {source_id} 无法确认本场比赛的提交记录，"
                          f"本次不跳过比赛题目", file=sys.stderr, flush=True)
                    accepted = set()
                info["accepted"] = [pid for pid in info["pids"] if pid in accepted]
        finally:
            context.close()
    return info


def fetch_contest_via_browser(contest_id):
    return fetch_via_browser("contest", contest_id)


def fetch_training_via_browser(training_id):
    """Open the training page with the persistent logged-in Playwright profile."""
    return fetch_via_browser("training", training_id)


def fetch_source(kind, source_id, cookie=None):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if cookie:
        headers["Cookie"] = cookie
    label = LABELS.get(kind, "题单")
    try:
        response = requests.get(source_url(kind, source_id), headers=headers, timeout=(10, 30))
    except requests.RequestException as exc:
        raise RuntimeError(f"{label} {source_id} 获取失败: {exc}") from exc
    if response.status_code != 200:
        if response.status_code in (401, 403):
            hint = "当前账号可能未加入对应团队或未报名该比赛" if kind == "contest" else "题单可能是团队私有题单"
            raise RuntimeError(
                f"{label} {source_id} 需要登录/权限 (HTTP {response.status_code})；{hint}。"
                "请使用已登录浏览器（--browser）或设置 LUOGU_COOKIE / --cookie"
            )
        raise RuntimeError(f"{label} {source_id} 获取失败 (HTTP {response.status_code})")
    return parse_source_html(response.text, source_id, kind=kind)


def fetch_training(training_id, cookie=None):
    return fetch_source("training", training_id, cookie=cookie)


def parse_source_html(html, source_id, kind="training"):
    label = LABELS.get(kind, "题单")
    match = CONTEXT_RE.search(html or "")
    if not match:
        raise RuntimeError(
            f"{label} {source_id} 页面里没有找到题目数据；可能是私有{label}、没有权限或页面结构已变"
        )
    try:
        payload = json.loads(match.group(1))
    except Exception as exc:
        raise RuntimeError(f"{label} {source_id} 页面数据解析失败: {exc}") from exc
    data = (payload or {}).get("data") or {}
    if not isinstance(data, dict):
        data = {}
    error = _page_error(html, kind, source_id)
    if error:
        raise RuntimeError(error)
    if kind == "contest":
        contest = data.get("contest") or {}
        items = data.get("contestProblems") or data.get("problems") or []
        pids = []
        accepted = []
        skipped = []
        for item in items:
            if not isinstance(item, dict):
                continue
            problem = item.get("problem") if isinstance(item.get("problem"), dict) else {}
            pid = str(problem.get("pid") or item.get("pid")
                      or item.get("problemId") or "").strip().upper()
            if PID_RE.fullmatch(pid):
                if pid not in pids:
                    pids.append(pid)
            elif pid:
                skipped.append(pid)
        header_count = contest.get("problemCount")
        if header_count is not None:
            try:
                header_count = int(header_count)
            except (TypeError, ValueError):
                header_count = None
        name = str(contest.get("name") or f"contest_{source_id}")
        return {
            "kind": "contest",
            "id": str(source_id),
            "name": name,
            "deadline": contest.get("endTime") or contest.get("deadline"),
            "problemCount": len(pids),
            "headerCount": header_count,
            "pids": pids,
            "accepted": accepted,
            "skipped": skipped,
        }
    training = data.get("training") or {}
    problems = training.get("problems") or data.get("problems") or []
    pids = []
    accepted = []
    skipped = []
    for item in problems:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("pid") or item.get("problemId") or "").strip().upper()
        if PID_RE.fullmatch(pid):
            if pid not in pids:
                pids.append(pid)
                if item.get("accepted"):
                    accepted.append(pid)
        elif pid:
            skipped.append(pid)
    name = str(training.get("name") or f"training_{source_id}")
    return {
        "kind": "training",
        "id": str(source_id),
        "name": name,
        "deadline": training.get("deadline"),
        "problemCount": training.get("problemCount"),
        "headerCount": None,
        "pids": pids,
        "accepted": accepted,
        "skipped": skipped,
    }


def parse_training_html(html, training_id):
    return parse_source_html(html, training_id, kind="training")


def safe_filename(text):
    return re.sub(r'[\\/:*?"<>|\s]+', "_", text).strip("_")[:60] or "training"


def benchmark_basename(info):
    prefix = "contest" if info.get("kind") == "contest" else "training"
    return safe_filename(f"{prefix}_{info['id']}_{info['name']}")


def build_benchmark(info):
    kind = info.get("kind") or "training"
    if kind == "contest":
        return {
            "name": benchmark_basename(info),
            "platform": "luogu",
            "source_contest": info["id"],
            "contest_id": info["id"],
            "problems": [{"id": pid, "contest_id": info["id"]} for pid in info["pids"]],
        }
    return {
        "name": benchmark_basename(info),
        "platform": "luogu",
        "source_training": info["id"],
        "problems": [{"id": pid} for pid in info["pids"]],
    }


def write_benchmark(info, out_dir):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    benchmark = build_benchmark(info)
    path = out_dir / f"{benchmark['name']}.json"
    path.write_text(json.dumps(benchmark, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path, benchmark


def main():
    parser = argparse.ArgumentParser(description="把洛谷题单/比赛展开成 benchmark JSON")
    parser.add_argument("sources", nargs="+", help="题单/比赛链接、数字编号或 contest:编号，可多个")
    parser.add_argument("--out-dir", default=str(ROOT / "benchmarks"))
    parser.add_argument("--cookie", default=os.environ.get("LUOGU_COOKIE", ""),
                        help="洛谷登录 Cookie（团队私有题单需要；默认读取 LUOGU_COOKIE）")
    parser.add_argument("--no-fetch-problems", action="store_true",
                        help="只生成清单，不预先抓取每道题面")
    parser.add_argument("--browser", action="store_true",
                        help="用已登录的持久化浏览器读取题单/比赛（团队私有内容用）")
    parser.add_argument("--emit-accepted", action="store_true",
                        help="额外输出一行 LUOGU_ACCEPTED:<json>，供任务面板识别账号已通过题目")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    failures = 0
    for raw in args.sources:
        try:
            kind, source_id = parse_source(raw)
            info = (fetch_via_browser(kind, source_id) if args.browser
                    else fetch_source(kind, source_id, args.cookie))
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] {raw}: {exc}", file=sys.stderr)
            failures += 1
            continue
        label = LABELS.get(info["kind"], "题单")
        if not info["pids"]:
            print(f"[警告] {label} {info['id']} 《{info['name']}》 没解析到题目", file=sys.stderr)
            failures += 1
            continue
        if info.get("headerCount") and info["headerCount"] != len(info["pids"]):
            print(f"[提示] {label} {info['id']} 页面标注 {info['headerCount']} 题，"
                  f"实际读取到 {len(info['pids'])} 题，按实际题目列表运行", file=sys.stderr)
        path, benchmark = write_benchmark(info, out_dir)
        print(f"[{label}] {info['id']} 《{info['name']}》 共 {len(info['pids'])} 题 -> {path}")
        if info["deadline"]:
            print(f"       截止时间: {info['deadline']}")
        if info["skipped"]:
            print(f"       跳过非 P/B/T/U 题号: {', '.join(info['skipped'][:10])}")
        if args.emit_accepted:
            print("LUOGU_ACCEPTED:" + json.dumps(info.get("accepted") or [],
                                                 ensure_ascii=False), flush=True)
        if not args.no_fetch_problems:
            import luogu
            ok = 0
            for pid in info["pids"]:
                try:
                    luogu.load_or_fetch(pid, contest_id=info["id"] if info["kind"] == "contest" else None)
                    ok += 1
                except Exception as exc:  # noqa: BLE001
                    print(f"[抓题失败] {pid}: {exc}", file=sys.stderr)
            print(f"[题面] 已缓存 {ok}/{len(info['pids'])} 道")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
