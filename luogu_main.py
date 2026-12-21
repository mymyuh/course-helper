#!/usr/bin/env python3
"""Luogu main-site adapter using a real persistent Playwright browser session."""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path


HOME_URL = "https://www.luogu.com.cn/"
if os.name == "nt":
    PROFILE_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "LocalJudgeAgent" / "luogu-profile"
else:
    PROFILE_DIR = Path.home() / ".local" / "share" / "LocalJudgeAgent" / "luogu-profile"
ROOT = Path(os.environ.get("LOCALJUDGE_HOME") or Path(__file__).resolve().parent).resolve()
JUDGE_TIMEOUT_SEC = 180
POLL_INTERVAL_SEC = 1.5
MAX_CAPTCHA_RESUMES = 5
DEFAULT_CAPTCHA_WAIT_SEC = 60


class MainSiteError(Exception):
    pass


class LuoguCaptchaRequired(MainSiteError):
    pass


class LuoguCaptchaTimeout(MainSiteError):
    pass


class LuoguLoginRequired(MainSiteError):
    pass


def configured_captcha_wait(explicit=None):
    """Seconds to wait for manual CAPTCHA completion; 0 means wait forever."""
    if explicit is not None:
        try:
            return max(0, int(explicit))
        except (TypeError, ValueError):
            pass
    candidates = [os.environ.get("LOCALJUDGE_CAPTCHA_WAIT")]
    try:
        config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        candidates.append(config.get("captcha_wait"))
    except Exception:
        pass
    for value in candidates:
        if value is None or str(value).strip() == "":
            continue
        try:
            return max(0, int(float(value)))
        except (TypeError, ValueError):
            continue
    return DEFAULT_CAPTCHA_WAIT_SEC


def require_gui():
    if os.name == "nt":
        return
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        raise MainSiteError("GUI session unavailable")


def playwright_api():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise MainSiteError(
            "Playwright is not installed. Install it and its Chromium runtime first."
        ) from exc
    return sync_playwright


def open_context(playwright, headless=False):
    """Launch a persistent browser context.

    Prefer the Playwright-managed Chromium; if it has not been downloaded on this
    machine (e.g. a user who only unzipped the app without running
    ``playwright install``), fall back to a locally installed Microsoft Edge or
    Google Chrome so the login window still opens out of the box.
    """
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    viewport = {"width": 1400, "height": 900}
    errors = []
    try:
        return playwright.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=headless, viewport=viewport
        )
    except Exception as exc:
        errors.append(f"chromium: {exc}")
    for channel in ("msedge", "chrome"):
        try:
            return playwright.chromium.launch_persistent_context(
                str(PROFILE_DIR), headless=headless, channel=channel, viewport=viewport
            )
        except Exception as exc:
            errors.append(f"{channel}: {exc}")
    joined = " || ".join(errors)
    if "Executable doesn't exist" in joined and os.name == "nt":
        raise MainSiteError(
            "无法启动浏览器：本机没有可用的 Chromium，且未找到 Microsoft Edge / Google Chrome。"
            "请安装 Edge 或 Chrome 后重试。"
        ) from None
    raise MainSiteError(f"Unable to start browser: {joined[:400]}") from None


def current_user(page):
    """Return the logged-in Luogu user dict from the page, or None when signed out."""
    try:
        return page.evaluate(
            "() => { const el = document.querySelector('script#lentille-context');"
            " if (!el) return null;"
            " try { const j = JSON.parse(el.textContent); return (j && j.user) || null; }"
            " catch (e) { return null; } }"
        )
    except Exception:
        return None


def user_display_name(user):
    if not isinstance(user, dict):
        return ""
    for key in ("name", "nickname", "username", "uname"):
        value = str(user.get(key) or "").strip()
        if value:
            return value
    uid = user.get("uid") or user.get("id")
    return f"UID {uid}" if uid else ""


def login_detected(page):
    try:
        login_link = page.locator('a[href="/auth/login"]')
        if login_link.count() and login_link.first.is_visible():
            return False
    except Exception:
        pass
    user = current_user(page)
    if isinstance(user, dict) and (user.get("uid") or user_display_name(user)):
        return True
    try:
        login_controls = page.get_by_text(re.compile(r"^(登录|Login)$"))
        if login_controls.count() and login_controls.first.is_visible():
            return False
    except Exception:
        pass
    try:
        user_links = page.locator('a[href^="/user/"]')
        return any(user_links.nth(index).is_visible() for index in range(user_links.count()))
    except Exception:
        return False


def login():
    require_gui()
    sync_playwright = playwright_api()
    with sync_playwright() as playwright:
        context = open_context(playwright)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
            if not login_detected(page):
                print("[Luogu] 请在弹出的浏览器窗口中登录洛谷账号（登录成功后会自动保存）…", flush=True)
                deadline = time.time() + 600
                try:
                    while time.time() < deadline:
                        page.wait_for_timeout(1500)
                        if login_detected(page):
                            break
                    else:
                        raise MainSiteError("Login timed out after 5 minutes.")
                    page.wait_for_timeout(2000)
                except MainSiteError:
                    raise
                except Exception as exc:
                    raise MainSiteError("登录窗口已关闭，登录未完成。") from exc
            if not login_detected(page):
                raise MainSiteError("Login could not be confirmed.")
            name = user_display_name(current_user(page)) or "已登录"
            print(f"[Luogu] Login session saved ({name}).", flush=True)
        finally:
            context.close()


def get_login_status(headless=True):
    """Probe the persistent browser profile and return {logged_in, name}."""
    require_gui()
    sync_playwright = playwright_api()
    with sync_playwright() as playwright:
        context = open_context(playwright, headless=headless)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_timeout(1800)
            except Exception:
                pass
            logged = login_detected(page)
            if not logged and captcha_visible(page):
                return {"logged_in": None, "name": "",
                        "error": "洛谷页面出现验证码/安全验证，请点击「登录洛谷」在浏览器中完成验证后重试"}
            user = current_user(page) if logged else None
            return {"logged_in": bool(logged), "name": user_display_name(user)}
        finally:
            context.close()


def check_login(json_output=False):
    try:
        info = get_login_status(headless=True)
    except MainSiteError as exc:
        if json_output:
            print("LUOGU_LOGIN_STATUS:" + json.dumps(
                {"logged_in": None, "name": "", "error": str(exc)}, ensure_ascii=False
            ), flush=True)
        raise
    if json_output:
        print("LUOGU_LOGIN_STATUS:" + json.dumps(info, ensure_ascii=False), flush=True)
    if not info["logged_in"]:
        raise MainSiteError("Luogu login session is not available.")
    name = info.get("name") or ""
    print(f"[Luogu] Persistent login session confirmed{f' ({name})' if name else ''}.", flush=True)


def save_debug(page, debug_dir, name):
    debug_dir.mkdir(parents=True, exist_ok=True)
    try:
        page.screenshot(path=str(debug_dir / f"{name}.png"), full_page=True)
        (debug_dir / f"{name}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass


def visible(locator):
    return locator.count() > 0 and locator.first.is_visible()


def last_visible(locator):
    for index in range(locator.count() - 1, -1, -1):
        if locator.nth(index).is_visible():
            return locator.nth(index)
    return None


def open_submission_form(page, problem_id, contest_id=None):
    url = f"https://www.luogu.com.cn/problem/{problem_id}"
    if contest_id:
        url += f"?contestId={contest_id}"
    page.goto(url, wait_until="domcontentloaded", timeout=30000)
    if not re.search(rf"/problem/{re.escape(problem_id)}(?:$|[?#])", page.url):
        raise MainSiteError("PROBLEM_ID_MISMATCH")
    candidates = [
        page.get_by_role("button", name=re.compile(r"^(提交答案|提交|提交代码|Submit)$", re.I)),
        page.get_by_role("link", name=re.compile(r"^(提交答案|提交|提交代码|Submit)$", re.I)),
        page.get_by_text(re.compile(r"^(提交答案|提交|提交代码)$")),
    ]
    for attempt in range(24):
        for candidate in candidates:
            entry = last_visible(candidate)
            if entry is not None:
                name = " ".join(entry.inner_text().split())
                entry.click()
                page.wait_for_timeout(800)
                if "#submit" not in page.url:
                    raise MainSiteError("Submission entry did not open the submit area.")
                return name
        page.wait_for_timeout(500)
    raise MainSiteError("Could not locate the problem submission entry.")


def ensure_code_mode(page):
    tab = page.get_by_text("提交代码", exact=True)
    if not visible(tab):
        raise MainSiteError("Code submission mode is unavailable.")
    tab.first.click()
    page.wait_for_timeout(500)
    return True


def locate_language(page):
    labels = re.compile(r"(GNU\s*C\+\+\s*17|C\+\+\s*17)", re.I)
    selects = page.locator("select")
    for index in range(selects.count()):
        select = selects.nth(index)
        options = select.locator("option")
        for option_index in range(options.count()):
            text = options.nth(option_index).inner_text()
            if labels.search(text):
                return ("select", select, options.nth(option_index).get_attribute("value"))
    named_combos = page.get_by_role("combobox", name=re.compile(r"(语言|language)", re.I))
    if visible(named_combos):
        return ("combobox", named_combos.first, labels)
    combos = page.get_by_role("combobox")
    visible_combos = [combos.nth(index) for index in range(combos.count())
                      if combos.nth(index).is_visible()]
    if len(visible_combos) == 1:
        return ("combobox", visible_combos[0], labels)
    current = page.get_by_text(re.compile(r"^C\+\+\d+(?:\s*\([^)]*\))?$", re.I))
    current_control = last_visible(current)
    if current_control is not None:
        return ("custom", current_control, labels)
    raise MainSiteError("Could not locate the language selector.")


def cpp17_option(page, language):
    kind, control, value = language
    if kind == "select":
        return True
    control.click()
    page.wait_for_timeout(300)
    option = page.get_by_role("option", name=value)
    if not visible(option):
        option = page.get_by_text(re.compile(r"^C\+\+17(?:\s*\([^)]*\))?$", re.I))
    if not visible(option):
        page.keyboard.press("Escape")
        raise MainSiteError("GNU C++17 is not available in the language selector.")
    return option.first


def choose_cpp17(page, language):
    kind, control, value = language
    if kind == "select":
        control.select_option(value=value)
    else:
        try:
            option = cpp17_option(page, language)
        except MainSiteError as exc:
            raise MainSiteError("LANGUAGE_SELECTION_FAILED") from exc
        option.click()
    page.wait_for_timeout(300)
    selected = page.get_by_text(re.compile(r"^C\+\+17(?:\s*\([^)]*\))?$", re.I))
    if not visible(selected):
        raise MainSiteError("LANGUAGE_SELECTION_FAILED")


def locate_editor(page):
    candidates = [
        page.locator('[contenteditable="true"][role="textbox"]'),
        page.locator(".monaco-editor textarea"),
        page.locator(".CodeMirror textarea"),
        page.get_by_role("textbox", name=re.compile(r"(代码|code)", re.I)),
        page.locator("textarea"),
    ]
    for candidate in candidates:
        if visible(candidate):
            return candidate.first
    raise MainSiteError("Could not locate the code editor.")


def locate_final_submit(page):
    candidates = [
        page.get_by_role("button", name=re.compile(r"^(提交评测|Submit)$", re.I)),
        page.locator('button[type="submit"]'),
    ]
    for candidate in candidates:
        matches = [candidate.nth(index) for index in range(candidate.count())
                   if candidate.nth(index).is_visible()]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise MainSiteError("Submit button is not uniquely identified.")
    raise MainSiteError("Could not locate the final submit button.")


def normalized_code(text):
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def editor_text(editor):
    lines = editor.locator(".cm-line")
    if lines.count():
        return "\n".join(lines.nth(index).text_content() or "" for index in range(lines.count()))
    return editor.inner_text()


def fill_editor(editor, code):
    editor.click()
    editor.press("Control+A")
    editor.page.keyboard.insert_text(code)
    editor.page.wait_for_timeout(300)
    actual = editor_text(editor)
    if normalized_code(actual) != normalized_code(code):
        raise MainSiteError("CODE_EDITOR_FILL_FAILED")
    return hashlib.sha256(normalized_code(actual).encode("utf-8")).hexdigest()


def inspect_submission_form(problem_id, code_path, debug_dir, dry_fill=False):
    require_gui()
    sync_playwright = playwright_api()
    with sync_playwright() as playwright:
        context = open_context(playwright)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            if not login_detected(page):
                page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
            if not login_detected(page):
                raise MainSiteError("Luogu login session is not available.")
            entry_name = open_submission_form(page, problem_id)
            ensure_code_mode(page)
            language = locate_language(page)
            option = cpp17_option(page, language)
            page.keyboard.press("Escape")
            editor = locate_editor(page)
            submit_button = locate_final_submit(page)
            print("[Luogu] Problem page: OK")
            print(f"[Luogu] Submission entry: {entry_name}")
            print("[Luogu] Code submission mode: OK")
            print("[Luogu] Language control: OK")
            print("[Luogu] C++17 option: OK")
            print("[Luogu] CodeMirror 6 editor: OK")
            print(f"[Luogu] Submit button: {' '.join(submit_button.inner_text().split())}")
            if dry_fill:
                page.reload(wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(500)
                ensure_code_mode(page)
                choose_cpp17(page, locate_language(page))
                editor = locate_editor(page)
                locate_final_submit(page)
                code = code_path.read_text(encoding="utf-8")
                fill_editor(editor, code)
                print("[Luogu] Dry fill language: C++17")
                print("[Luogu] Dry fill code verification: PASS")
            print("[Luogu] Inspection PASS")
            print("[Luogu] No submission performed.")
        except Exception as exc:
            save_debug(page, debug_dir, "inspect_failed")
            if isinstance(exc, MainSiteError):
                raise
            raise MainSiteError(f"Submission-form inspection failed: {exc}") from exc
        finally:
            context.close()


def record_ids(page):
    ids = set()
    links = page.locator('a[href*="/record/"]')
    for index in range(links.count()):
        match = re.search(r"/record/(\d+)", links.nth(index).get_attribute("href") or "")
        if match:
            ids.add(match.group(1))
    match = re.search(r"/record/(\d+)", page.url)
    if match:
        ids.add(match.group(1))
    return ids


def captcha_visible(page):
    text = page.get_by_text(re.compile(r"(验证码|安全验证|captcha|challenge)", re.I))
    frames = page.locator('iframe[src*="captcha"], iframe[src*="challenge"]')
    return visible(text) or frames.count() > 0


def wait_for_human_captcha(page, problem_id, digest, resume_number, wait_seconds=None):
    """Keep the browser open while the user solves the CAPTCHA.

    ``wait_seconds == 0`` waits indefinitely until the CAPTCHA disappears (or the
    browser window is closed).  Otherwise raises ``LuoguCaptchaTimeout`` once
    the timeout expires without a solution.
    """
    if resume_number > MAX_CAPTCHA_RESUMES:
        raise LuoguCaptchaTimeout("LUOGU_CAPTCHA_TOO_MANY")
    if wait_seconds is None:
        wait_seconds = configured_captcha_wait()
    wait_seconds = max(0, int(wait_seconds))
    limit_text = "一直等待直到输完" if wait_seconds == 0 else f"最多等待 {wait_seconds} 秒"
    print("=" * 60, flush=True)
    print("LUOGU CAPTCHA REQUIRED", flush=True)
    print(f"[Luogu] 遇到验证码：请在浏览器窗口中完成验证（{limit_text}）", flush=True)
    print(f"Problem: {problem_id}", flush=True)
    print(f"Attempt: {resume_number}", flush=True)
    print(f"Source SHA256: {digest}", flush=True)
    print("Complete the CAPTCHA in the current browser window; submission will continue automatically.", flush=True)
    print("=" * 60, flush=True)
    deadline = None if wait_seconds == 0 else time.monotonic() + wait_seconds
    last_report = None
    while True:
        try:
            if page.is_closed() or not page.context.pages:
                print("CAPTCHA_TIMEOUT", flush=True)
                raise LuoguCaptchaTimeout("浏览器窗口被关闭，验证码未完成")
            if not captcha_visible(page):
                page.wait_for_timeout(400)
                if not captcha_visible(page):
                    print("CAPTCHA_SOLVED", flush=True)
                    print("[Luogu] 验证码已完成，继续提交…", flush=True)
                    return True
        except LuoguCaptchaTimeout:
            raise
        except Exception as exc:
            message = str(exc)
            if ("Target page, context or browser has been closed" in message
                    or "Target closed" in message):
                print("CAPTCHA_TIMEOUT", flush=True)
                raise LuoguCaptchaTimeout("浏览器窗口被关闭，验证码未完成") from exc
        now = time.monotonic()
        remaining = None if deadline is None else max(0, int(round(deadline - now)))
        if deadline is not None and now >= deadline:
            print("CAPTCHA_TIMEOUT", flush=True)
            raise LuoguCaptchaTimeout(f"等待验证码超过 {wait_seconds} 秒")
        if remaining is not None and remaining != last_report and (last_report is None or last_report - remaining >= 5 or remaining % 5 == 0):
            last_report = remaining
            print(f"CAPTCHA_WAIT:{remaining}", flush=True)
        elif deadline is None and last_report is None:
            last_report = 0
            print("CAPTCHA_WAIT:INF", flush=True)
        try:
            page.wait_for_timeout(1000)
        except Exception as exc:
            if ("closed" in str(exc).lower() or "Target closed" in str(exc)):
                print("CAPTCHA_TIMEOUT", flush=True)
                raise LuoguCaptchaTimeout("浏览器窗口被关闭，验证码未完成") from exc
            time.sleep(0.5)


def wait_for_record(page, previous_ids):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if captcha_visible(page):
            print("[Luogu] CAPTCHA requires manual completion.", flush=True)
            raise LuoguCaptchaRequired("LUOGU_CAPTCHA_REQUIRED")
        match = re.search(r"/record/(\d+)", page.url)
        if match and match.group(1) not in previous_ids:
            return match.group(1)
        try:
            body = page.inner_text("body")
            for needle, message in (
                ("比赛已结束", "比赛已结束，无法提交"),
                ("竞赛已结束", "比赛已结束，无法提交"),
                ("未报名", "当前账号未报名该比赛，无法提交"),
                ("提交过于频繁", "提交过于频繁，请稍后再试"),
            ):
                if needle in body:
                    raise MainSiteError(f"MAIN_SUBMIT_FAILED: {message}")
        except MainSiteError:
            raise
        except Exception:
            pass
        page.wait_for_timeout(1000)
    raise MainSiteError("MAIN_SUBMIT_FAILED: no new judge record was confirmed.")


def page_status(page):
    labels = (
        ("OJ_AC", "Accepted"), ("OJ_AC", "AC"), ("OJ_AC", "答案正确"),
        ("OJ_WA", "Wrong Answer"), ("OJ_WA", "WA"), ("OJ_WA", "答案错误"),
        ("OJ_TLE", "Time Limit Exceeded"), ("OJ_TLE", "TLE"), ("OJ_TLE", "运行时间超限"),
        ("OJ_MLE", "Memory Limit Exceeded"), ("OJ_MLE", "MLE"), ("OJ_MLE", "内存超限"),
        ("OJ_RE", "Runtime Error"), ("OJ_RE", "RE"), ("OJ_RE", "运行时错误"),
        ("OJ_CE", "Compile Error"), ("OJ_CE", "CE"), ("OJ_CE", "编译失败"),
        ("OJ_PC", "Partially Correct"), ("OJ_PC", "PC"), ("OJ_PC", "部分正确"),
        (None, "Waiting"), (None, "Judging"), (None, "等待"), (None, "评测中"),
    )
    visible_labels = []
    for normalized, name in labels:
        locator = page.get_by_text(name, exact=True)
        for index in range(locator.count()):
            item = locator.nth(index)
            box = item.bounding_box() if item.is_visible() else None
            if box:
                visible_labels.append((box["y"], normalized, name))
    if visible_labels:
        _, normalized, raw = min(visible_labels, key=lambda item: item[0])
        return None if normalized is None else (normalized, raw)
    return "OJ_UNKNOWN", "UNKNOWN"


def goto_tolerant(page, url):
    """Navigate while tolerating the page's own redirect aborting our goto()."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Exception as exc:
        message = str(exc)
        if "ERR_ABORTED" in message or "interrupted by another navigation" in message.lower():
            page.wait_for_timeout(800)
        else:
            raise


def wait_for_result(page, record_id):
    url = f"https://www.luogu.com.cn/record/{record_id}"
    started = time.perf_counter()
    deadline = time.monotonic() + JUDGE_TIMEOUT_SEC
    need_reload = True
    last_reload = 0.0
    while time.monotonic() < deadline:
        if need_reload:
            try:
                goto_tolerant(page, url)
                last_reload = time.monotonic()
                need_reload = False
            except Exception as exc:
                message = str(exc)
                if ("ERR_ABORTED" in message
                        or "interrupted by another navigation" in message.lower()
                        or "Execution context was destroyed" in message):
                    page.wait_for_timeout(500)
                    continue
                raise
            # The record page renders its verdict through JS. Reading right after
            # domcontentloaded returns UNKNOWN and used to trigger an endless
            # reload loop (which replays Luogu's AC animation every time).
            page.wait_for_timeout(1200)
        try:
            status = page_status(page)
        except Exception as exc:
            message = str(exc)
            if ("ERR_ABORTED" in message
                    or "interrupted by another navigation" in message.lower()
                    or "Execution context was destroyed" in message):
                page.wait_for_timeout(500)
                need_reload = True
                continue
            raise
        if status is not None and status[0] != "OJ_UNKNOWN":
            normalized, raw = status
            score_match = re.search(r"(?:得分|Score)\s*[:：]?\s*(\d+(?:\.\d+)?)",
                                    page.inner_text("body"), re.I)
            score = float(score_match.group(1)) if score_match else (100 if normalized == "OJ_AC" else None)
            return normalized, raw, score, time.perf_counter() - started
        # Not judged yet: keep polling the loaded page; only refresh occasionally.
        if time.monotonic() - last_reload >= 6.0:
            need_reload = True
        page.wait_for_timeout(700)
    return "OJ_UNKNOWN", "OJ_RESULT_TIMEOUT", None, time.perf_counter() - started


def submit_and_wait(problem_id, code, debug_dir, skip_captcha=False, contest_id=None,
                    captcha_wait=None):
    require_gui()
    digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
    wait_seconds = configured_captcha_wait(captcha_wait)
    sync_playwright = playwright_api()
    with sync_playwright() as playwright:
        context = open_context(playwright)
        submitted_at = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            page = context.pages[0] if context.pages else context.new_page()
            captcha_resumes = 0
            while True:
                page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
                if not login_detected(page):
                    if captcha_visible(page):
                        if skip_captcha:
                            raise LuoguCaptchaRequired("LUOGU_CAPTCHA_REQUIRED")
                        captcha_resumes += 1
                        wait_for_human_captcha(page, problem_id, digest, captcha_resumes,
                                               wait_seconds=wait_seconds)
                        continue
                    if skip_captcha:
                        raise LuoguLoginRequired("LUOGU_LOGIN_REQUIRED")
                    print("=" * 60)
                    print("LUOGU LOGIN REQUIRED")
                    print("Please log in using the persistent Luogu browser, then press Enter.")
                    print("=" * 60)
                    input()
                    continue
                try:
                    open_submission_form(page, problem_id, contest_id=contest_id)
                except MainSiteError:
                    if not captcha_visible(page):
                        raise
                    if skip_captcha:
                        raise LuoguCaptchaRequired("LUOGU_CAPTCHA_REQUIRED")
                    captcha_resumes += 1
                    wait_for_human_captcha(page, problem_id, digest, captcha_resumes,
                                           wait_seconds=wait_seconds)
                    continue
                ensure_code_mode(page)
                if not re.search(rf"/problem/{re.escape(problem_id)}(?:$|[?#])", page.url):
                    raise MainSiteError("PROBLEM_ID_MISMATCH")
                previous_ids = record_ids(page)
                language = locate_language(page)
                editor = locate_editor(page)
                submit_button = locate_final_submit(page)
                choose_cpp17(page, language)
                fill_editor(editor, code)
                submit_button.click()
                try:
                    record_id = wait_for_record(page, previous_ids)
                    break
                except LuoguCaptchaRequired:
                    if skip_captcha:
                        raise
                    captcha_resumes += 1
                    wait_for_human_captcha(page, problem_id, digest, captcha_resumes,
                                           wait_seconds=wait_seconds)
            status, raw_status, score, judge_time = wait_for_result(page, record_id)
            return {
                "provider": "luogu-main", "submitted": True, "record_id": record_id,
                "status": status, "raw_status": raw_status, "score": score,
                "submission_sha256": digest, "submitted_at": submitted_at,
                "contest_id": str(contest_id) if contest_id else None,
                "judge_time_sec": round(judge_time, 6),
            }
        except Exception as exc:
            save_debug(page, debug_dir, "submit_failed")
            if isinstance(exc, MainSiteError):
                raise
            raise MainSiteError(f"Browser submission failed: {exc}") from exc
        finally:
            context.close()


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--login", action="store_true")
    modes.add_argument("--check-login", action="store_true")
    modes.add_argument("--inspect", metavar="PROBLEM_ID")
    parser.add_argument("--code", type=Path)
    parser.add_argument("--dry-fill", action="store_true",
                        help="select C++17 and verify editor fill without submitting")
    parser.add_argument("--debug-dir", type=Path, default=Path("browser_debug"))
    parser.add_argument("--json", action="store_true",
                        help="with --check-login: print one machine-readable status line")
    args = parser.parse_args()
    if args.dry_fill and not args.inspect:
        parser.error("--dry-fill requires --inspect")
    try:
        if args.login:
            login()
        elif args.check_login:
            check_login(json_output=args.json)
        else:
            if not args.code or not args.code.is_file():
                parser.error("--inspect requires an existing --code file")
            inspect_submission_form(args.inspect, args.code, args.debug_dir, args.dry_fill)
    except MainSiteError as exc:
        print(f"[Luogu] {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
