#!/usr/bin/env python3
"""Luogu main-site adapter using a real persistent Playwright browser session."""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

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
DEFAULT_VISION_API_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_VISION_MODEL = "qwen3-vl-plus"
AI_CAPTCHA_MAX_ATTEMPTS = 3


class MainSiteError(Exception):
    pass


class LuoguCaptchaRequired(MainSiteError):
    pass


class LuoguCaptchaTimeout(MainSiteError):
    pass


class LuoguLoginRequired(MainSiteError):
    pass


def _read_app_config():
    try:
        data = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def configured_captcha_wait(explicit=None):
    """Seconds to wait for manual CAPTCHA completion; 0 means wait forever."""
    if explicit is not None:
        try:
            return max(0, int(explicit))
        except (TypeError, ValueError):
            pass
    candidates = [os.environ.get("LOCALJUDGE_CAPTCHA_WAIT"), _read_app_config().get("captcha_wait")]
    for value in candidates:
        if value is None or str(value).strip() == "":
            continue
        try:
            return max(0, int(float(value)))
        except (TypeError, ValueError):
            continue
    return DEFAULT_CAPTCHA_WAIT_SEC


def configured_captcha_auto():
    """Whether the experimental vision-model CAPTCHA solver is enabled."""
    raw = os.environ.get("LOCALJUDGE_CAPTCHA_AUTO")
    if raw is None or str(raw).strip() == "":
        raw = _read_app_config().get("captcha_auto")
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def vision_settings():
    """Resolve vision API settings; vision key falls back to the main API key."""
    cfg = _read_app_config()

    def pick(env_name, key, default=""):
        value = os.environ.get(env_name)
        if value is None or str(value).strip() == "":
            value = cfg.get(key)
        if value is None:
            return default
        return str(value).strip()

    main_base = pick("LOCALJUDGE_API_BASE", "api_base", "")
    api_key = pick("LOCALJUDGE_VISION_API_KEY", "vision_api_key", "") or pick(
        "LOCALJUDGE_API_KEY", "api_key", "")
    api_base = pick("LOCALJUDGE_VISION_API_BASE", "vision_api_base", "")
    if not api_base:
        api_base = main_base if "dashscope" in main_base.lower() else DEFAULT_VISION_API_BASE
    model = pick("LOCALJUDGE_VISION_MODEL", "vision_model", "") or DEFAULT_VISION_MODEL
    return {"api_key": api_key, "api_base": api_base.rstrip("/"), "model": model}


def _vision_chat_url(base):
    base = str(base or "").rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _normalize_vision_coord(value, image_size):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    text = str(value).strip()
    if text.endswith("%"):
        number = number / 100.0 * 1000.0
    elif 0 <= number <= 1 and ("." in text or isinstance(value, float)):
        number = number * 1000.0
    elif number > 1000:
        if image_size:
            number = number / float(image_size) * 1000.0
        else:
            return None
    return min(1000.0, max(0.0, number))


def parse_vision_point(content, image_width, image_height):
    """Parse model output into a 0-1000 relative point (x, y)."""
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part)
                          for part in content)
    text = str(content or "").strip()
    data = None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    for candidate in (cleaned,):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                data = parsed
                break
        except ValueError:
            pass
    if data is None:
        match = re.search(r"\{.*\}", text, re.S)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    data = parsed
            except ValueError:
                data = None
    if data is None:
        raise ValueError(f"视觉模型未返回可解析的坐标: {text[:120]}")
    x = y = None
    box = data.get("box")
    if isinstance(box, (list, tuple)) and len(box) == 4:
        xs = []
        ys = []
        for index, value in enumerate(box):
            size = image_width if index % 2 == 0 else image_height
            norm = _normalize_vision_coord(value, size)
            if norm is None:
                xs, ys = [], []
                break
            (xs if index % 2 == 0 else ys).append(norm)
        if len(xs) == 2 and len(ys) == 2 and max(xs) - min(xs) < 400 and max(ys) - min(ys) < 400:
            x = sum(xs) / 2.0
            y = sum(ys) / 2.0
    if (x is None or y is None) and data.get("x") is not None and data.get("y") is not None:
        px = _normalize_vision_coord(data.get("x"), image_width)
        py = _normalize_vision_coord(data.get("y"), image_height)
        if px is not None and py is not None:
            x, y = px, py
    if (x is None or y is None) and isinstance(data.get("point"), (list, tuple)) and len(data["point"]) >= 2:
        px = _normalize_vision_coord(data["point"][0], image_width)
        py = _normalize_vision_coord(data["point"][1], image_height)
        if px is not None and py is not None:
            x, y = px, py
    if x is None or y is None:
        raise ValueError(f"视觉模型返回缺少坐标: {text[:120]}")
    return {"x": x, "y": y, "raw": data}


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


CAPTCHA_REGION_JS = r"""
() => {
  const keywords = ['请完成验证', '安全验证', '请点击', '请选择', '请选出', '请依次点击', '请找出', '拖动',
                    '相同颜色', '朝向相同', '大小写', '颜色相同', '请从图中'];
  const hasBackgroundImage = (el) => {
    for (const node of [el, ...el.querySelectorAll('*')]) {
      const style = getComputedStyle(node);
      const bg = style.backgroundImage || '';
      if (bg && bg !== 'none' && bg.indexOf('url(') !== -1) return true;
    }
    return false;
  };
  const candidates = [];
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('script,style,noscript')) continue;
    const txt = (el.innerText || '').trim();
    if (!txt || txt.length > 600) continue;
    if (!keywords.some(k => txt.indexOf(k) !== -1)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 120 || r.height < 80) continue;
    if (r.width >= window.innerWidth * 0.98 && r.height >= window.innerHeight * 0.98) continue;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') continue;
    const media = !!el.querySelector('canvas, img, video') || hasBackgroundImage(el);
    candidates.push({score: r.width * r.height * (media ? 1 : 1.6), r, txt});
  }
  if (!candidates.length) return null;
  candidates.sort((a, b) => a.score - b.score);
  const best = candidates[0];
  const pad = 8;
  const x = Math.max(0, Math.floor(best.r.left - pad));
  const y = Math.max(0, Math.floor(best.r.top - pad));
  const x2 = Math.min(window.innerWidth, Math.ceil(best.r.right + pad));
  const y2 = Math.min(window.innerHeight, Math.ceil(best.r.bottom + pad));
  let instruction = '';
  const lines = best.txt.split(/\n+/).map(s => s.trim()).filter(Boolean);
  for (const line of lines) {
    if (line.length <= 80 && /请|点击|选择|选出|找出|相同|不同|朝向|颜色|依次/.test(line)) {
      instruction = line;
      break;
    }
  }
  if (!instruction) {
    const m = best.txt.match(/请[^\n]{1,60}/);
    instruction = m ? m[0] : '';
  }
  return {x: x, y: y, width: Math.max(1, x2 - x), height: Math.max(1, y2 - y),
          text: best.txt.slice(0, 500), instruction: instruction};
}
"""

VISION_CAPTCHA_PROMPT = """这是网页上的人机验证弹窗截图。图中会有一段中文提示，说明要点击哪个字符。
提示的措辞、涉及的字符和条件都不固定，可能是任意字符（任意大小写英文字母、数字、汉字、符号），
也可能是任意形式的描述，例如但不限于：
- 直接指定颜色、大小写或字符（如“请点击红色大写R”“点击蓝色数字7”“点击最小的字母”）；
- 指定与图中另一个字符的关系（如“与 f 相同颜色的 r”“与 y 朝向相同的 r”“与 M 大小写相同的 k”），
  参照字符和目标是哪个字母/是否大小写都可能变化；
- 上述条件的组合（如“与 f 相同颜色的大写 R”“与 y 朝向相同的蓝色 r”）。
请完全以图中实际写出的提示为准，不要假设字符一定来自某个固定集合（例如不要默认只有 R、r、F、f、Y、y）。
特别注意：
- 英文字母严格区分大小写：R 和 r 是两个不同的字符，f 和 F、y 和 Y 同理，绝不能混用；
- 参照字符（与…相同…）本身不是要点击的目标，除非提示明确要求点击它；
- “颜色相同/不同”“朝向相同/不同”“大小写相同/不同”都是独立条件，需要逐个核对；
- 若提示要求按顺序点击多个字符（如“请依次点击…”），只返回当前应该点击的下一个字符。
要求：
1. 颜色、大小写、字符形状、朝向（倾斜方向）都必须与提示完全匹配；
2. 返回 0 到 1000 的相对坐标（0,0 是截图左上角，1000,1000 是右下角）；
3. 如果能确定目标字符的外接框，请一并给出框的左上角和右下角；
4. 只输出一行 JSON，不要任何解释：{"target": "提示要求点击的目标字符及简要理由", "x": 中心x, "y": 中心y, "box": [x1, y1, x2, y2]}"""


def captcha_region(page):
    """Locate the visible CAPTCHA dialog; fall back to the whole viewport."""
    width, height = 1280, 720
    try:
        viewport = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})") or {}
        width = int(viewport.get("w") or width)
        height = int(viewport.get("h") or height)
    except Exception:
        pass
    region = None
    try:
        region = page.evaluate(CAPTCHA_REGION_JS)
    except Exception:
        region = None
    if isinstance(region, dict) and region.get("width", 0) >= 80 and region.get("height", 0) >= 80:
        x = max(0, min(int(region.get("x") or 0), max(0, width - 1)))
        y = max(0, min(int(region.get("y") or 0), max(0, height - 1)))
        w = max(1, min(int(region.get("width") or width), width - x))
        h = max(1, min(int(region.get("height") or height), height - y))
        return {"x": x, "y": y, "width": w, "height": h,
                "instruction": str(region.get("instruction") or ""),
                "text": str(region.get("text") or "")}
    return {"x": 0, "y": 0, "width": width, "height": height, "instruction": "", "text": ""}


def vision_locate_captcha(image_bytes, instruction, settings, image_width, image_height,
                           page_text=""):
    """Ask an OpenAI-compatible vision model where to click."""
    if not settings.get("api_key"):
        raise RuntimeError("未配置视觉 API Key")
    encoded = base64.b64encode(image_bytes).decode("ascii")
    prompt = VISION_CAPTCHA_PROMPT
    if page_text:
        prompt += f"\n页面识别到的文字（供参考，以截图为准）：{page_text}"
    elif instruction:
        prompt += f"\n页面识别到的提示文字：{instruction}"
    payload = {
        "model": settings.get("model") or DEFAULT_VISION_MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}},
            ],
        }],
        "temperature": 0,
        "max_tokens": 400,
    }
    response = requests.post(
        _vision_chat_url(settings.get("api_base")), json=payload, timeout=(10, 60),
        headers={"Authorization": "Bearer " + settings["api_key"]})
    if response.status_code != 200:
        raise RuntimeError(f"视觉 API HTTP {response.status_code}: {response.text[:160]}")
    try:
        content = response.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"视觉 API 返回格式异常: {response.text[:160]}") from exc
    point = parse_vision_point(content, image_width, image_height)
    raw = point.get("raw") or {}
    point["target"] = str(raw.get("target") or "")[:60]
    return point


def auto_solve_captcha(page):
    """Try up to AI_CAPTCHA_MAX_ATTEMPTS vision-guided clicks on the CAPTCHA."""
    settings = vision_settings()
    if not settings.get("api_key"):
        print("[Luogu] 自动验证码失败：未配置视觉 API Key", flush=True)
        return False
    for attempt in range(1, AI_CAPTCHA_MAX_ATTEMPTS + 1):
        if not captcha_visible(page):
            return True
        print(f"CAPTCHA_AI_TRY:{attempt}", flush=True)
        region = captcha_region(page)
        clip = {"x": region["x"], "y": region["y"], "width": region["width"], "height": region["height"]}
        try:
            shot = page.screenshot(clip=clip, type="png", timeout=15000)
        except Exception as exc:
            print(f"[Luogu] 自动验证码截图失败：{exc}", flush=True)
            return False
        try:
            point = vision_locate_captcha(shot, region.get("instruction") or "", settings,
                                          clip["width"], clip["height"],
                                          page_text=region.get("instruction") or region.get("text") or "")
        except Exception as exc:
            print(f"[Luogu] 视觉模型识别失败：{exc}", flush=True)
            return False
        abs_x = clip["x"] + point["x"] / 1000.0 * clip["width"]
        abs_y = clip["y"] + point["y"] / 1000.0 * clip["height"]
        target = point.get("target") or "目标"
        print(f"[Luogu] 视觉模型定位{target}：({abs_x:.0f}, {abs_y:.0f})，第 {attempt} 次点击", flush=True)
        try:
            page.mouse.click(abs_x, abs_y)
        except Exception as exc:
            print(f"[Luogu] 自动点击失败：{exc}", flush=True)
            return False
        page.wait_for_timeout(1600)
        if not captcha_visible(page):
            return True
        page.wait_for_timeout(700)
        if not captcha_visible(page):
            return True
    return False


def captcha_visible(page):
    text = page.get_by_text(re.compile(r"(验证码|安全验证|请完成验证|captcha|challenge)", re.I))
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
    if configured_captcha_auto():
        print("[Luogu] 自动验证码（实验性）已开启，正在尝试用视觉模型完成验证…", flush=True)
        try:
            if auto_solve_captcha(page):
                print("CAPTCHA_AI_SOLVED", flush=True)
                print("CAPTCHA_SOLVED", flush=True)
                print("[Luogu] 验证码已自动完成，继续提交…", flush=True)
                return True
            print("CAPTCHA_AI_FAILED", flush=True)
            print("[Luogu] 自动验证码未成功，改为等待人工输入…", flush=True)
        except Exception as exc:
            print("CAPTCHA_AI_FAILED", flush=True)
            print(f"[Luogu] 自动验证码异常：{exc}", flush=True)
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
