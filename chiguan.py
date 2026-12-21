#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""池馆听力助手（pointhouse.cn）核心模块。

做题逻辑（五级）：
  0. 账号 / 本地进度里已完成的任务直接跳过
  1. 标准答案：answer.value、题干内嵌 {{_}}[答案]
  2. 解析参考答案：analysis 里的 Suggested answer
  3. 纯文字题 / 有 transcript 的听力题 → 文本模型作答
  4. 无 transcript 的听力题 → 下载音频交给音频转写模型，再交给文本模型
  5. 仍无法作答（或只接受录音/图片/视频）→ 记为“需人工”，不阻塞后续

提交始终走真实浏览器页面：打开任务页 → 填 DOM → 停留 → 点页面提交按钮。
"""

import base64
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import credentials as creds_mod

ROOT = Path(os.environ.get("LOCALJUDGE_HOME") or Path(__file__).resolve().parent).resolve()
BOOK = ROOT / "taskbook_chiguan.txt"
PROGRESS_FILE = ROOT / "chiguan_progress.json"
PROFILE_DIR = ROOT / "chiguan_browser"
RUNS_DIR = ROOT / "runs_chiguan"

WEB_BASE = "https://www.pointhouse.cn"
API_BASE = WEB_BASE + "/api"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

LINK_URL_RE = re.compile(r"https?://[^\s]+", re.I)
LINK_SECTION_RE = re.compile(r"/courses/(\d+)/contents/(\d+)", re.I)
LINK_COURSE_RE = re.compile(r"/courses/(\d+)(?:[/?#]|$)", re.I)
BLANK_RE = re.compile(r"\{\{__?\}\}(?:\[([^\]]*)\])?")
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
CHOICE_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

PACE_PRESETS = {
    "slow": {"base": 90, "perq": 15, "max": 300, "label": "保守"},
    "standard": {"base": 60, "perq": 10, "max": 180, "label": "标准"},
    "fast": {"base": 20, "perq": 5, "max": 60, "label": "快速"},
    # 极端档位：不等待，填完立刻提交（可能触发平台风控，仅供明确知情的用户选择）
    "instant": {"base": 0, "perq": 0, "max": 0, "label": "不等待"},
}


class ChiguanError(Exception):
    pass


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def mask_secret(text):
    s = str(text or "")
    return re.sub(r"sk-[A-Za-z0-9_-]{6,}", "sk-***", s)


def http_json(url, method="GET", headers=None, body=None, timeout=30, raw=False):
    hdrs = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    hdrs.update(headers or {})
    data = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content = resp.read()
            if raw:
                return resp.status, content
            text = content.decode("utf-8", "replace")
            try:
                return resp.status, json.loads(text)
            except Exception:
                return resp.status, text
    except urllib.error.HTTPError as exc:
        content = exc.read()
        text = content.decode("utf-8", "replace")
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = text
        return exc.code, parsed
    except Exception as exc:  # noqa: BLE001
        raise ChiguanError(f"网络请求失败：{mask_secret(exc)}") from exc


def api_get(path, token=None, timeout=30):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    url = path if path.startswith("http") else API_BASE + path
    return http_json(url, headers=headers, timeout=timeout)


def api_get_json(path, token=None, timeout=30):
    code, data = api_get(path, token=token, timeout=timeout)
    if code != 200 or not isinstance(data, (list, dict)):
        snippet = str(data)[:160].replace("\n", " ")
        raise ChiguanError(f"接口返回异常 HTTP {code}：{snippet}")
    return data


def strip_html(value):
    text = str(value or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|tr|h\d|table)>", "\n", text)
    text = re.sub(r"(?i)</t[dh]>", " | ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


# --------------------------------------------------------------------------
# 链接解析 / 目录树
# --------------------------------------------------------------------------

def parse_link(text):
    """把一条输入解析成 {url, kind, course_id, content_id, classroom_id}。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    m = LINK_URL_RE.search(raw)
    url = m.group(0) if m else raw
    url = url.rstrip(").,;，。；")
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query or "")
    classroom_id = (qs.get("classroomId") or [""])[0].strip()
    m = LINK_SECTION_RE.search(url)
    if m:
        return {
            "url": url,
            "kind": "section",
            "course_id": m.group(1),
            "content_id": m.group(2),
            "classroom_id": classroom_id,
            "key": f"section:{m.group(1)}:{m.group(2)}",
        }
    m = LINK_COURSE_RE.search(url)
    if m:
        return {
            "url": url,
            "kind": "book",
            "course_id": m.group(1),
            "content_id": "",
            "classroom_id": classroom_id,
            "key": f"book:{m.group(1)}",
        }
    raise ChiguanError("无法识别链接：请粘贴池馆课程或小节页面地址（…/courses/255 或 …/courses/255/contents/20571）")


def read_links(text=None):
    if text is None:
        try:
            text = BOOK.read_text(encoding="utf-8", errors="replace")
        except Exception:
            text = ""
    links, seen = [], set()
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            item = parse_link(line)
        except ChiguanError:
            continue
        if item and item["key"] not in seen:
            seen.add(item["key"])
            links.append(item)
    return links


def fetch_course(course_id, token=None):
    data = api_get_json(f"/courses/{course_id}", token=token)
    if isinstance(data, dict):
        return {"id": data.get("id") or int(course_id), "name": str(data.get("name") or "")}
    return {"id": int(course_id), "name": ""}


def fetch_course_tree(course_id, token=None):
    return api_get_json(f"/courses/{course_id}/course-contents", token=token)


def parse_tree(tree, course_name=""):
    """把目录树展开成有序的目录项（每项 = 一个小节/单元末尾任务组）。

    每项：{unit, part, section, content_id, tasks:[{id,name,type}]}
    """
    entries = []

    def ex_tasks(node):
        out = []
        for t in node.get("tasks") or []:
            if str(t.get("type") or "") == "exercise":
                out.append({"id": int(t["id"]), "name": str(t.get("name") or ""), "type": "exercise"})
        return out

    def walk_unit(unit):
        for part in unit.get("children") or []:
            own = ex_tasks(part)
            if own:
                entries.append({
                    "unit": str(unit.get("name") or "").strip(),
                    "part": str(part.get("name") or "").strip(),
                    "section": str(part.get("name") or "").strip(),
                    "content_id": int(part["id"]),
                    "tasks": own,
                    "course_name": course_name,
                })
            for sec in part.get("children") or []:
                tasks = ex_tasks(sec)
                if tasks:
                    entries.append({
                        "unit": str(unit.get("name") or "").strip(),
                        "part": str(part.get("name") or "").strip(),
                        "section": str(sec.get("name") or "").strip(),
                        "content_id": int(sec["id"]),
                        "tasks": tasks,
                        "course_name": course_name,
                    })
                # 更深层（极少见）也递归收集
                for sub in sec.get("children") or []:
                    sub_tasks = ex_tasks(sub)
                    if sub_tasks:
                        entries.append({
                            "unit": str(unit.get("name") or "").strip(),
                            "part": str(part.get("name") or "").strip(),
                            "section": str(sub.get("name") or "").strip(),
                            "content_id": int(sub["id"]),
                            "tasks": sub_tasks,
                            "course_name": course_name,
                        })

    for unit in tree or []:
        walk_unit(unit)
    # 目录项级任务（例如某些单元直属）
    for unit in tree or []:
        own = ex_tasks(unit)
        if own:
            entries.append({
                "unit": str(unit.get("name") or "").strip(),
                "part": "",
                "section": str(unit.get("name") or "").strip(),
                "content_id": int(unit["id"]),
                "tasks": own,
                "course_name": course_name,
            })
    return entries


def resolve_link(link):
    """解析链接 → {kind, course, entries, entry, tasks, title}"""
    course = fetch_course(link["course_id"])
    tree = fetch_course_tree(link["course_id"])
    entries = parse_tree(tree, course.get("name") or "")
    if link["kind"] == "book":
        return {
            "kind": "book",
            "course": course,
            "entries": entries,
            "entry": None,
            "tasks": [],
            "title": course.get("name") or f"课程 {link['course_id']}",
            "classroom_id": link.get("classroom_id") or "",
        }
    content_id = int(link["content_id"])
    entry = next((e for e in entries if e["content_id"] == content_id), None)
    if not entry:
        raise ChiguanError(f"课程目录里没有找到小节 {content_id}（可能链接有误或该章节没有练习任务）")
    return {
        "kind": "section",
        "course": course,
        "entries": entries,
        "entry": entry,
        "tasks": entry["tasks"],
        "title": entry["section"],
        "classroom_id": link.get("classroom_id") or "",
    }


def task_page_url(course_id, content_id, classroom_id=""):
    url = f"{WEB_BASE}/courses/{course_id}/contents/{content_id}"
    if classroom_id:
        url += "?classroomId=" + urllib.parse.quote(str(classroom_id))
    return url


# --------------------------------------------------------------------------
# 题目获取与作答规划
# --------------------------------------------------------------------------

def fetch_questions(task_id, token=None):
    data = api_get_json(f"/course-tasks/{task_id}/questions", token=token)
    return data if isinstance(data, list) else []


def fetch_completed_task_ids(content_id, token=None):
    """返回该小节下用户已提交过的任务 id 集合（依据远端课程内容接口的 courseTaskRecords）。"""
    code, data = api_get(f"/user/course-contents/{int(content_id)}", token=token, timeout=30)
    if code != 200 or not isinstance(data, dict):
        snippet = str(data)[:120].replace("\n", " ")
        raise ChiguanError(f"读取已完成状态失败 HTTP {code}：{snippet}")
    done = set()
    for t in data.get("courseTasks") or []:
        if t.get("id") is not None and (t.get("courseTaskRecords") or []):
            done.add(str(t["id"]))
    return done


def blank_values(title):
    out = []
    for m in BLANK_RE.finditer(title or ""):
        raw = m.group(1)
        out.append(None if raw is None or raw == "" else str(raw).split("|")[0].split(";")[0].strip())
    return out


def extract_suggested(analysis):
    text = strip_html(analysis)
    if not text:
        return ""
    m = re.search(r"Suggested\s+answer\s*[:：]?\s*(.+)", text, re.I | re.S)
    if m:
        val = m.group(1).strip()
        return val
    return ""


def question_context_text(q):
    title = strip_html(q.get("title") or "")
    parts = [title]
    body = q.get("body") or {}
    if isinstance(body, dict):
        choices = body.get("choices")
        if isinstance(choices, list) and choices:
            parts.append("Choices: " + " | ".join(f"{CHOICE_LETTERS[i]}. {strip_html(c)}" for i, c in enumerate(choices)))
    analysis = strip_html(q.get("analysis") or "")
    if analysis:
        parts.append("Reference/analysis: " + analysis[:1500])
    transcript = strip_html(q.get("transcript") or "")
    if transcript:
        parts.append("Audio transcript: " + transcript[:4000])
    return "\n".join(p for p in parts if p)


def _parse_json_loose(text):
    s = str(text or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
    s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except Exception:
        pass
    m = re.search(r"\{.*\}", s, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass
    return None


def _join_url(base, suffix):
    base = str(base or "").rstrip("/")
    if base.endswith("/chat/completions") and suffix == "/chat/completions":
        return base
    return base + suffix


def _extract_chat_text(data):
    if isinstance(data, dict):
        choices = data.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                return "".join(str(x.get("text") or "") for x in content if isinstance(x, dict))
            if isinstance(content, str):
                return content
        out = data.get("output")
        if isinstance(out, dict) and isinstance(out.get("text"), str):
            return out["text"]
        if isinstance(data.get("text"), str):
            return data["text"]
    return ""


def call_text_model(cred, model, system_prompt, user_prompt, timeout=90, temperature=0.2):
    if not cred or not cred.get("api_key"):
        raise ChiguanError("文本模型未配置可用接口")
    url = _join_url(cred.get("base_url"), "/chat/completions")
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
    }
    code, data = http_json(url, method="POST", headers={
        "Authorization": "Bearer " + cred["api_key"],
        "Content-Type": "application/json",
    }, body=body, timeout=timeout)
    if code != 200:
        raise ChiguanError(f"文本模型请求失败 HTTP {code}：{mask_secret(str(data))[:200]}")
    text = _extract_chat_text(data)
    if not text:
        raise ChiguanError("文本模型返回为空")
    return text.strip()


def _is_transcription_endpoint(model):
    m = str(model or "").lower()
    if "qwen" in m or "omni" in m or "gpt-4o-audio" in m:
        return False
    return any(k in m for k in ("whisper", "transcribe", "sensevoice", "telespeech", "paraformer", "fun-asr"))


def _transcribe_multipart(cred, model, audio_bytes, filename="audio.mp3", timeout=120):
    url = _join_url(cred.get("base_url"), "/audio/transcriptions")
    boundary = "----kczy" + base64.urlsafe_b64encode(os.urandom(12)).decode().strip("=")
    parts = []
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{model}\r\n".encode())
    parts.append(
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
         f"Content-Type: audio/mpeg\r\n\r\n").encode() + audio_bytes + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    payload = b"".join(parts)
    code, data = http_json(url, method="POST", headers={
        "Authorization": "Bearer " + cred["api_key"],
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }, body=payload, timeout=timeout)
    if code != 200:
        raise ChiguanError(f"音频转写请求失败 HTTP {code}：{mask_secret(str(data))[:200]}")
    if isinstance(data, dict) and data.get("text"):
        return str(data["text"]).strip()
    raise ChiguanError("音频转写返回为空")


def _transcribe_chat(cred, model, audio_bytes, instruction=True, timeout=180):
    url = _join_url(cred.get("base_url"), "/chat/completions")
    data_uri = "data:audio/mpeg;base64," + base64.b64encode(audio_bytes).decode()
    content = [{"type": "input_audio", "input_audio": {"data": data_uri}}]
    if instruction:
        content.append({
            "type": "text",
            "text": ("Transcribe the English audio verbatim. Output only the transcript text, "
                     "without translation, summary, notes or quotation marks."),
        })
    body = {"model": model, "messages": [{"role": "user", "content": content}], "temperature": 0}
    code, data = http_json(url, method="POST", headers={
        "Authorization": "Bearer " + cred["api_key"],
        "Content-Type": "application/json",
    }, body=body, timeout=timeout)
    if code != 200:
        raise ChiguanError(f"音频模型请求失败 HTTP {code}：{mask_secret(str(data))[:200]}")
    text = _extract_chat_text(data)
    if not text:
        raise ChiguanError("音频模型返回为空")
    return text.strip()


def transcribe_audio(cred, model, audio_url, timeout=120):
    if not cred or not cred.get("api_key"):
        raise ChiguanError("音频转写模型未配置可用接口")
    code, raw = http_json(audio_url, headers={"User-Agent": UA}, timeout=60, raw=True)
    if code != 200 or not raw:
        raise ChiguanError(f"音频下载失败 HTTP {code}")
    if _is_transcription_endpoint(model):
        return _transcribe_multipart(cred, model, raw, timeout=timeout)
    # qwen3-asr-flash 不需要额外指令；omni / qwen-audio 需要明确要求逐字转写
    m = str(model or "").lower()
    instruction = not ("qwen3-asr" in m or "qwen-audio-asr" in m)
    return _transcribe_chat(cred, model, raw, instruction=instruction, timeout=timeout)


def plan_direct(q):
    """不看 AI 能直接确定的答案；返回 dict 或 None（需要 AI / 人工）。"""
    qid = int(q.get("id"))
    qtype = str(q.get("type") or "")
    ans = q.get("answer") or {}
    title = q.get("title") or ""
    if qtype == "single_choice":
        v = ans.get("value") if isinstance(ans, dict) else None
        if isinstance(v, int):
            return {"qid": qid, "type": qtype, "mode": "radio", "values": [str(v)],
                    "source": "answer", "display": [CHOICE_LETTERS[v] if 0 <= v < len(CHOICE_LETTERS) else str(v)]}
    elif qtype == "multiple_choices":
        vals = ans.get("value") if isinstance(ans, dict) else None
        if isinstance(vals, list) and vals:
            try:
                ints = [int(x) for x in vals]
                return {"qid": qid, "type": qtype, "mode": "radio", "values": [str(x) for x in ints],
                        "source": "answer", "display": [CHOICE_LETTERS[x] for x in ints if 0 <= x < len(CHOICE_LETTERS)]}
            except Exception:
                pass
    elif qtype == "true_false":
        v = ans.get("value") if isinstance(ans, dict) else None
        if isinstance(v, bool):
            tf = "T" if v else "F"
        elif str(v).strip().upper() in ("T", "TRUE", "F", "FALSE"):
            tf = "T" if str(v).strip().upper() in ("T", "TRUE") else "F"
        else:
            tf = ""
        if tf:
            return {"qid": qid, "type": qtype, "mode": "radio", "values": [tf],
                    "source": "answer", "display": [tf]}
    elif "fill_in_the_blank" in qtype:
        blanks = blank_values(title)
        if blanks and all(v is not None and v != "" for v in blanks):
            return {"qid": qid, "type": qtype, "mode": "text", "values": blanks,
                    "source": "answer", "display": blanks}
    elif qtype in ("free_form", "translation", "composition"):
        sug = extract_suggested(q.get("analysis"))
        if sug:
            return {"qid": qid, "type": qtype, "mode": "text", "values": [sug],
                    "source": "analysis", "display": [sug[:80]]}
    # 其它题型若 analysis 明确写了 Suggested answer 也可直接用
    sug = extract_suggested(q.get("analysis"))
    if sug and qtype not in ("single_choice", "multiple_choices", "true_false"):
        return {"qid": qid, "type": qtype, "mode": "text", "values": [sug],
                "source": "analysis", "display": [sug[:80]]}
    return None


def question_needs_audio_help(q, direct):
    """在没有直接答案时，是否只有听音频才能答。"""
    if direct:
        return False
    qtype = str(q.get("type") or "")
    if qtype in ("free_form", "translation", "composition"):
        return False  # 观点/写作为主，直接让文本模型按题目生成
    if strip_html(q.get("transcript")):
        return False
    return bool(q.get("audioUrl"))


def build_task_plan(task, cfg, token=None, log=None, stop_event=None):
    """返回 (task_meta, questions, plans_by_qid, stats, transcript_used)。"""
    log = log or (lambda *_: None)
    qs = fetch_questions(task["id"], token=token)
    plans = {}
    unresolved = []
    for q in qs:
        d = plan_direct(q)
        if d:
            plans[int(q["id"])] = d
        else:
            unresolved.append(q)

    transcript = ""
    for q in qs:
        t = strip_html(q.get("transcript") or "")
        if t and t not in transcript:
            transcript = (transcript + "\n" + t).strip()
    audio_urls = []
    for q in qs:
        u = str(q.get("audioUrl") or "").strip()
        if u and u not in audio_urls:
            audio_urls.append(u)

    stats = {"standard": 0, "reference": 0, "ai_text": 0, "ai_asr": 0, "manual": 0}
    for d in plans.values():
        if d["source"] == "answer":
            stats["standard"] += 1
        elif d["source"] == "analysis":
            stats["reference"] += 1

    if unresolved:
        text_cred, text_model = creds_mod.resolve_slot(cfg, "chiguan_text")
        audio_cred, audio_model = creds_mod.resolve_slot(cfg, "chiguan_audio")
        used_asr = False
        transcript_source = "transcript" if transcript else ""

        def needs_asr():
            if transcript:
                return False
            return any(question_needs_audio_help(q, None) or "fill_in_the_blank" in str(q.get("type") or "")
                       for q in unresolved)

        if not transcript and audio_urls and needs_asr():
            if not (audio_cred and audio_cred.get("api_key") and audio_model):
                log("⚠ 该任务需要听音频，但未配置音频转写模型")
            else:
                log(f"🎧 音频转写（{audio_model}）…")
                chunks = []
                for u in audio_urls[:4]:
                    if stop_event is not None and stop_event.is_set():
                        raise ChiguanError("已停止")
                    try:
                        chunks.append(transcribe_audio(audio_cred, audio_model, u))
                    except Exception as exc:  # noqa: BLE001
                        log("⚠ 音频转写失败：" + mask_secret(str(exc))[:120])
                transcript = "\n".join(c for c in chunks if c).strip()
                if transcript:
                    transcript_source = "asr"
                    used_asr = True
                    log(f"✓ 转写完成，共 {len(transcript)} 字符")

        for q in unresolved:
            if stop_event is not None and stop_event.is_set():
                raise ChiguanError("已停止")
            qid = int(q["id"])
            qtype = str(q.get("type") or "")
            title = strip_html(q.get("title") or "")
            analysis = strip_html(q.get("analysis") or "")
            # 不接受文字输入的题型直接人工
            body = q.get("body") if isinstance(q.get("body"), dict) else {}
            types = body.get("types") if isinstance(body.get("types"), list) else []
            if qtype == "free_form" and types and "text" not in types:
                plans[qid] = {"qid": qid, "type": qtype, "mode": "manual", "values": [],
                              "source": "manual", "display": [], "note": "仅接受录音/图片/视频"}
                stats["manual"] += 1
                continue

            context = [f"Question ({qtype}): {title}", f"Reference/analysis: {analysis[:1200]}"]
            if transcript:
                context.append("Audio transcript:\n" + transcript[:5000])
            if body.get("choices"):
                context.append("Choices: " + " | ".join(
                    f"{CHOICE_LETTERS[i]}. {strip_html(c)}" for i, c in enumerate(body["choices"])))
            ctx = "\n".join(x for x in context if str(x).strip())

            try:
                if qtype == "free_form":
                    sys_p = ("You are helping answer an English textbook open question. Write a natural, "
                             "specific English answer in 2-4 sentences. Output only the answer text.")
                    ans = call_text_model(text_cred, text_model, sys_p, ctx)
                    ans = ans.strip().strip('"').strip("“”")
                    if not ans:
                        raise ChiguanError("模型返回空答案")
                    plans[qid] = {"qid": qid, "type": qtype, "mode": "text", "values": [ans],
                                  "source": "ai_asr" if (used_asr and not transcript_source == "transcript") else "ai_text",
                                  "display": [ans[:80]]}
                elif "fill_in_the_blank" in qtype:
                    blanks = blank_values(title)
                    n = len(blanks)
                    if n == 0:
                        # 典型的纯图片/说明题：题面没有可填空位，页面上也没有对应输入框，平台不要求作答
                        plans[qid] = {"qid": qid, "type": qtype, "mode": "skip", "values": [],
                                      "source": "skip", "display": [], "note": "题面无可填空位（说明/图片题），跳过"}
                        continue
                    sys_p = ("Return strict JSON only: {\"answers\": [...]}. Fill each blank with a short "
                             f"English word or phrase. There are exactly {n} blanks. No explanations.")
                    raw = call_text_model(text_cred, text_model, sys_p, ctx + f"\n\nThere are {n} blanks.")
                    parsed = _parse_json_loose(raw) or {}
                    vals = parsed.get("answers") if isinstance(parsed, dict) else None
                    if not isinstance(vals, list) or len(vals) != n or any(not str(v).strip() for v in vals):
                        # 重试一次
                        raw = call_text_model(text_cred, text_model, sys_p,
                                              ctx + f"\n\nThe previous answer was invalid. Return exactly {n} answers in JSON.")
                        parsed = _parse_json_loose(raw) or {}
                        vals = parsed.get("answers") if isinstance(parsed, dict) else None
                    if not isinstance(vals, list) or len(vals) != n:
                        raise ChiguanError("AI 填空答案数量与空位不一致")
                    vals = [str(v).strip() for v in vals]
                    plans[qid] = {"qid": qid, "type": qtype, "mode": "text", "values": vals,
                                  "source": "ai_asr" if (used_asr and transcript_source == "asr") else "ai_text",
                                  "display": vals}
                elif qtype == "single_choice":
                    sys_p = ("Return strict JSON only: {\"indices\": [number]} with the one best choice index "
                             "(0-based). No explanation.")
                    raw = call_text_model(text_cred, text_model, sys_p, ctx)
                    parsed = _parse_json_loose(raw) or {}
                    idxs = parsed.get("indices") if isinstance(parsed, dict) else None
                    if not isinstance(idxs, list) or not idxs:
                        raise ChiguanError("模型未返回选项下标")
                    idx = int(idxs[0])
                    plans[qid] = {"qid": qid, "type": qtype, "mode": "radio", "values": [str(idx)],
                                  "source": "ai_asr" if (used_asr and transcript_source == "asr") else "ai_text",
                                  "display": [CHOICE_LETTERS[idx] if 0 <= idx < len(CHOICE_LETTERS) else str(idx)]}
                elif qtype == "multiple_choices":
                    sys_p = "Return strict JSON only: {\"indices\": [number, ...]} with all correct choice indices (0-based)."
                    raw = call_text_model(text_cred, text_model, sys_p, ctx)
                    parsed = _parse_json_loose(raw) or {}
                    idxs = parsed.get("indices") if isinstance(parsed, dict) else None
                    if not isinstance(idxs, list) or not idxs:
                        raise ChiguanError("模型未返回选项下标")
                    idxs = [int(x) for x in idxs]
                    plans[qid] = {"qid": qid, "type": qtype, "mode": "radio",
                                  "values": [str(x) for x in idxs],
                                  "source": "ai_asr" if (used_asr and transcript_source == "asr") else "ai_text",
                                  "display": [CHOICE_LETTERS[x] for x in idxs if 0 <= x < len(CHOICE_LETTERS)]}
                elif qtype == "true_false":
                    sys_p = "Return strict JSON only: {\"tf\": \"T\"} or {\"tf\": \"F\"}."
                    raw = call_text_model(text_cred, text_model, sys_p, ctx)
                    parsed = _parse_json_loose(raw) or {}
                    tf = str(parsed.get("tf") or "").strip().upper()[:1]
                    if tf not in ("T", "F"):
                        raise ChiguanError("模型未返回 T/F")
                    plans[qid] = {"qid": qid, "type": qtype, "mode": "radio", "values": [tf],
                                  "source": "ai_asr" if (used_asr and transcript_source == "asr") else "ai_text",
                                  "display": [tf]}
                else:
                    raise ChiguanError(f"暂不支持的题型 {qtype}")
                src = plans[qid]["source"]
                if src == "ai_asr":
                    stats["ai_asr"] += 1
                elif src == "ai_text":
                    stats["ai_text"] += 1
            except Exception as exc:  # noqa: BLE001
                log(f"⚠ 题目 {qid} 需人工：{mask_secret(str(exc))[:140]}")
                plans[qid] = {"qid": qid, "type": qtype, "mode": "manual", "values": [],
                              "source": "manual", "display": [], "note": mask_secret(str(exc))[:120]}
                stats["manual"] += 1

    if not unresolved and stats["manual"] == 0 and stats["ai_text"] == 0 and stats["ai_asr"] == 0:
        pass
    meta = {
        "task_id": int(task["id"]),
        "task_name": task.get("name") or "",
        "question_count": len(qs),
        "transcript_used": bool(transcript),
        "stats": stats,
    }
    return meta, qs, plans, stats, transcript


# --------------------------------------------------------------------------
# 进度文件
# --------------------------------------------------------------------------

def load_progress():
    try:
        data = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "tasks": {}}


def save_progress(data):
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROGRESS_FILE.with_name(PROGRESS_FILE.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, PROGRESS_FILE)


def progress_is_done(prog, task_id):
    entry = (prog.get("tasks") or {}).get(str(task_id)) or {}
    return entry.get("status") == "DONE"


def mark_progress(prog, task_id, status, **fields):
    entry = (prog.get("tasks") or {}).get(str(task_id)) or {}
    if status != "FAILED" and "error" not in fields:
        entry.pop("error", None)  # 重做成功后清掉上次失败留下的错误
    entry.update(fields)
    entry["status"] = status
    entry["time"] = now_str()
    prog.setdefault("tasks", {})[str(task_id)] = entry
    save_progress(prog)


# --------------------------------------------------------------------------
# 浏览器自动化
# --------------------------------------------------------------------------

FILL_JS = r"""
(payload) => {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const clickNode = (el) => {
    if (!el) return false;
    ['pointerdown','mousedown','pointerup','mouseup','click'].forEach((ev) => {
      try { el.dispatchEvent(new MouseEvent(ev, { bubbles: true, cancelable: true, view: window })); } catch (e) {}
    });
    try { el.click(); } catch (e) {}
    return true;
  };
  const setNativeValue = (el, v) => {
    if (!el) return false;
    if (el.getAttribute && el.getAttribute('contenteditable') === 'true') {
      el.focus();
      el.innerText = v;
      try { el.dispatchEvent(new InputEvent('input', { bubbles: true, data: v, inputType: 'insertText' })); } catch (e) {}
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    }
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, v); else el.value = v;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.dispatchEvent(new Event('blur', { bubbles: true }));
    return true;
  };
  const BAD = ['radio','checkbox','hidden','submit','button','file','search','range','color'];
  const curVal = (el) => (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT')
    ? String(el.value || '') : String(el.innerText || '');
  const isBodyHelper = (el) => !!el && el.tagName === 'TEXTAREA' && el.parentElement === document.body
    && !el.id && !el.getAttribute('name') && !el.className && !el.getAttribute('placeholder');
  const fillPool = () => [...document.querySelectorAll('input, textarea, [contenteditable=true]')].filter((el) => {
    if (!visible(el)) return false;
    if (isBodyHelper(el)) return false;
    const t = (el.getAttribute('type') || '').toLowerCase();
    if (BAD.includes(t)) return false;
    if (el.readOnly || el.disabled) return false;
    return true;
  });
  const pool = fillPool();
  const used = new Set();
  const radiosDone = [];
  const textsDone = [];
  const missing = [];

  for (const [qid, plan] of Object.entries(payload.answers || {})) {
    if (plan.mode === 'radio') {
      const inputs = [...document.querySelectorAll(`input[name="${qid}"]`)].filter((el) => visible(el) && !el.disabled);
      if (!inputs.length) { missing.push(qid); continue; }
      let ok = 0;
      for (const v of plan.values || []) {
        const inp = inputs.find((x) => String(x.value) === String(v));
        if (!inp) continue;
        const box = inp.closest('label, [role=radio], [role=checkbox], li, .ant-radio-wrapper, .ant-checkbox-wrapper') || inp.parentElement;
        clickNode(box || inp);
        try { inp.click(); } catch (e) {}
        if (inp.checked) ok++;
      }
      if (ok === (plan.values || []).length && ok > 0) radiosDone.push(qid); else missing.push(qid);
    } else if (plan.mode === 'text') {
      const vals = plan.values || [];
      if (!vals.length) { missing.push(qid); continue; }
      let named = [...document.querySelectorAll(
        `input[name="${qid}"], input[name^="${qid}-"], textarea[name="${qid}"], textarea[name^="${qid}-"]`
      )].filter((el) => visible(el) && !el.disabled && !el.readOnly);
      if (plan.type === 'free_form') {
        // 官网自由文本题（Warm-up 等）的 textarea 没有 name，不能只按 qid 找：
        // 按页面顺序取“下一个还没用过”的可见文本框，多个空题依次填入，避免第二题重复写到第一题框里
        const anyTa = [...document.querySelectorAll('textarea, [contenteditable=true]')].filter((el) =>
          visible(el) && !el.disabled && !el.readOnly && !isBodyHelper(el));
        const unnamedFree = anyTa.filter((el) => !used.has(el));
        const emptyFree = unnamedFree.filter((el) => !curVal(el).trim());
        const ta = named.find((el) => el.tagName === 'TEXTAREA' || el.getAttribute('contenteditable') === 'true');
        named = ta && !used.has(ta) ? [ta] : (emptyFree.length ? emptyFree.slice(0, 1) : unnamedFree.slice(0, 1));
      }
      let targets = named;
      if (!targets.length) {
        const free = pool.filter((el) => !used.has(el) && !curVal(el).trim());
        targets = free.slice(0, vals.length);
      }
      let ok = 0;
      for (let i = 0; i < vals.length && i < targets.length; i++) {
        const el = targets[i];
        if (!el || used.has(el)) continue;
        setNativeValue(el, vals[i]);
        used.add(el);
        if (curVal(el).length > 0) ok++;
      }
      if (ok === vals.length) textsDone.push(qid); else missing.push(qid);
    } else if (plan.mode === 'manual') {
      missing.push(qid);
    } else if (plan.mode === 'skip') {
      // 无可填空位的说明/图片题：页面确实没有对应输入框就跳过；若页面存在输入框则不能提交
      const fields = [...document.querySelectorAll(
        `input[name="${qid}"], input[name^="${qid}-"], textarea[name="${qid}"], textarea[name^="${qid}-"]`
      )].filter(visible);
      if (fields.length) missing.push(qid);
    }
  }
  const btns = [...document.querySelectorAll('button,a,[role=button]')].filter(visible);
  const btnText = (b) => norm(b.innerText || b.textContent || '').replace(/\s+/g, '');
  const btnDisabled = (b) => !!(b.disabled || b.getAttribute('aria-disabled') === 'true'
    || /(^|\s)ant-btn-disabled/.test(String(b.className || '')) || b.hasAttribute('disabled'));
  const submitBtn = btns.find((b) => {
    const t = btnText(b);
    return /提交|交卷|保存并提交/.test(t) && !/已提交|提交成功|提交中|重新提交/.test(t) && !btnDisabled(b);
  }) || null;
  const nextBtn = btns.find((b) => /^(下一题|下一步|下一页|Next|继续|Continue)$/i.test(norm(b.innerText || b.textContent)))
    || btns.find((b) => /(下一题|下一步|下一页)/.test(b.innerText || b.textContent || '')) || null;
  return {
    radios: radiosDone, texts: textsDone, missing,
    poolSize: pool.length,
    submit: submitBtn ? norm(submitBtn.innerText || submitBtn.textContent) : null,
    next: nextBtn ? norm(nextBtn.innerText || nextBtn.textContent) : null,
  };
}
"""

CLICK_TEXT_JS = r"""
(payload) => {
  const matches = (txt, needle) => String(txt || '').replace(/\s+/g, ' ').trim().includes(needle);
  const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  if (payload.kind === 'next') {
    const btns = [...document.querySelectorAll('button,a,[role=button]')].filter(visible);
    const b = btns.find((x) => /^(下一题|下一步|下一页|Next|继续|Continue)$/i.test(String(x.innerText || '').trim()))
      || btns.find((x) => /(下一题|下一步|下一页)/.test(x.innerText || ''));
    if (b) { b.click(); return true; }
    return false;
  }
  if (payload.kind === 'submit') {
    const btns = [...document.querySelectorAll('button,a,[role=button]')].filter(visible);
    const compact = (b) => String(b.innerText || b.textContent || '').replace(/\s+/g, '');
    const disabled = (b) => !!(b.disabled || b.getAttribute('aria-disabled') === 'true'
      || /(^|\s)ant-btn-disabled/.test(String(b.className || '')) || b.hasAttribute('disabled'));
    const b = btns.find((x) => /提交|交卷/.test(compact(x)) && !/已提交|提交成功|提交中|重新提交/.test(compact(x)) && !disabled(x));
    if (b) { b.click(); return true; }
    return false;
  }
  if (payload.kind === 'task') {
    // 精确切换任务标签（Ant Design Tabs）：只点一次内层 role=tab；
    // 已是当前激活标签时绝不点击；当前标签里有未提交的填写内容时不切换，避免被网站重置答案
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const tabText = (t) => {
      // 去掉 Ant Design 角标（未做题目数量）再做比较，避免 "Task 1" 与 "Task 12" 混淆
      const el = t.getAttribute('role') === 'tab' ? t : (t.querySelector('[role=tab]') || t);
      const clone = el.cloneNode(true);
      clone.querySelectorAll('sup, .ant-scroll-number, .ant-badge-count, .ant-badge-status-dot').forEach((n) => n.remove());
      return clean(clone.textContent);
    };
    const name = clean(payload.text);
    const tabs = [...document.querySelectorAll('[role=tab], .ant-tabs-tab')].filter(visible);
    const isActive = (el) => !!(el.classList.contains('ant-tabs-tab-active')
      || el.getAttribute('aria-selected') === 'true'
      || (el.closest && el.closest('.ant-tabs-tab') && el.closest('.ant-tabs-tab').classList.contains('ant-tabs-tab-active')));
    const scored = tabs.filter((t) => tabText(t) === name)
      .map((t) => ({ t, s: 1 })).filter((x) => x.s > 0);
    scored.sort((a, b) => (a.t.getAttribute('role') === 'tab' ? 0 : 1) - (b.t.getAttribute('role') === 'tab' ? 0 : 1));
    if (!scored.length) return { found: false, switched: false };
    const target = scored[0].t;
    if (isActive(target)) return { found: true, switched: false, already: true };
    const activeTab = tabs.find((t) => isActive(t));
    // 官网的题目区并不在 ant-tabs-tabpane 容器里（panel 高度为 0），直接看页面上当前可见的已填内容：
    // 文本框有内容或已选中带 name 的选项，就视为有未提交草稿，不切换
    const draftEls = [
      ...[...document.querySelectorAll('#root textarea, #root [contenteditable=true]')].filter(visible)
        .filter((el) => String(el.value || el.innerText || '').trim().length > 0),
      ...[...document.querySelectorAll('#root input[type=radio][name]:checked, #root input[type=checkbox][name]:checked')]
        .filter(visible),
    ];
    // 官网提交成功后仍会保留已选答案：答题控件变成 disabled、按钮显示「已提交/提交成功」。
    // 这种“已锁定/已提交”的内容不是未提交草稿，切到下一个任务不会丢答案（也未提交过），可以安全切换；
    // 只有还能编辑的已填内容（未提交草稿）才拦截。
    const btnCompact = (b) => clean(b.innerText || b.textContent || '').replace(/\s+/g, '');
    const btnDisabled = (b) => !!(b.disabled || b.getAttribute('aria-disabled') === 'true'
      || /(^|\s)ant-btn-disabled/.test(String(b.className || '')) || b.hasAttribute('disabled'));
    const submitBtns = [...document.querySelectorAll('#root button, #root [role=button]')].filter(visible)
      .filter((b) => /提交|交卷|保存并提交/.test(btnCompact(b)));
    const doneFlag = submitBtns.some((b) => /已提交|提交成功|已完成|重新提交/.test(btnCompact(b)))
      || [...document.querySelectorAll('#root button, #root [role=button]')].filter(visible)
        .some((b) => /^(已提交|提交成功|已完成|已交卷)$/.test(btnCompact(b)));
    const allLocked = draftEls.length > 0 && draftEls.every((el) => btnDisabled(el));
    if (draftEls.length && !(doneFlag || allLocked)) {
      return { found: true, switched: false, blocked: true, active: activeTab ? tabText(activeTab) : '' };
    }
    target.click();
    return { found: true, switched: true, submitted: draftEls.length > 0 };
  }
  if (payload.kind === 'confirm') {
    const wraps = [...document.querySelectorAll('.ant-modal-wrap, .ant-modal-root, [role=dialog]')].filter(visible);
    for (const w of wraps) {
      const bs = [...w.querySelectorAll('button')].filter(visible);
      const b = bs.find((x) => /^(确定|确认|确认提交|继续提交|提交)$/.test(String(x.innerText || '').replace(/\s+/g, '')));
      if (b && !b.disabled) { b.click(); return true; }
    }
    return false;
  }
  const candidates = [...document.querySelectorAll('div,span,li,a,button,label,p')].filter((el) => visible(el) && matches(el.innerText, payload.text));
  candidates.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
  const hit = candidates.find((el) => (el.innerText || '').trim().length < payload.text.length + 40);
  if (hit) { hit.click(); return true; }
  return false;
}
"""

TASK_READY_JS = r"""
(payload) => {
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const tabText = (t) => {
    const el = t.getAttribute('role') === 'tab' ? t : (t.querySelector('[role=tab]') || t);
    const clone = el.cloneNode(true);
    clone.querySelectorAll('sup, .ant-scroll-number, .ant-badge-count, .ant-badge-status-dot').forEach((n) => n.remove());
    return clean(clone.textContent);
  };
  const tabs = [...document.querySelectorAll('.ant-tabs-tab, [role=tab]')].filter(visible);
  const active = tabs.find((t) => t.classList.contains('ant-tabs-tab-active') || t.getAttribute('aria-selected') === 'true');
  const tabOk = !tabs.length || !payload.text || (active && tabText(active) === clean(payload.text));
  const qids = payload.qids || [];
  const hasNamed = qids.some((id) => !!document.querySelector(
    `input[name="${id}"], input[name^="${id}-"], textarea[name="${id}"], textarea[name^="${id}-"]`));
  // 自由文本题 textarea 没有 name，改看页面是否已出现可见文本框
  const hasFreeText = [...document.querySelectorAll('#root textarea, #root [contenteditable=true]')].filter(visible).length > 0;
  return tabOk && (qids.length ? (hasNamed || hasFreeText) : true);
}
"""

SCAN_TOKEN_JS = r"""
() => {
  const isJwt = (s) => typeof s === 'string' && /^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/.test(s.trim());
  const scan = (st) => {
    try {
      for (let i = 0; i < st.length; i++) {
        const k = st.key(i), v = st.getItem(k);
        if (!v) continue;
        if (isJwt(v)) return v.trim();
        if (v.length < 8000 && (v.startsWith('{') || v.startsWith('['))) {
          try {
            const obj = JSON.parse(v);
            const stack = [obj];
            while (stack.length) {
              const cur = stack.pop();
              if (typeof cur === 'string' && isJwt(cur)) return cur.trim();
              if (cur && typeof cur === 'object') for (const vv of Object.values(cur)) stack.push(vv);
            }
          } catch (e) {}
        }
      }
    } catch (e) {}
    return null;
  };
  const token = scan(localStorage) || scan(sessionStorage);
  if (token) return token;
  try {
    const m = document.cookie.match(/(?:^|;\s*)auth=([^;]+)/);
    if (m) {
      const raw = decodeURIComponent(m[1]);
      const obj = JSON.parse(raw);
      const t = obj && obj.state && obj.state.token;
      if (isJwt(t)) return String(t).trim();
    }
  } catch (e) {}
  return null;
}
"""


def _launch_context(pw, headless=False):
    """尽量用本机真实 Chrome；失败则退回 Playwright Chromium。"""
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    common = dict(
        user_data_dir=str(PROFILE_DIR),
        headless=headless,
        viewport={"width": 1280, "height": 860},
        args=["--disable-blink-features=AutomationControlled", "--no-first-run", "--no-default-browser-check"],
    )
    last_err = None
    for channel in ("chrome", "msedge", None):
        try:
            kw = dict(common)
            if channel:
                kw["channel"] = channel
            ctx = pw.chromium.launch_persistent_context(**kw)
            try:
                ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => false});")
            except Exception:
                pass
            return ctx
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            continue
    raise ChiguanError(f"无法启动浏览器：{last_err}")


def _check_token(token):
    if not token:
        return False
    try:
        code, _ = api_get("/users/me", token=token, timeout=20)
        return code == 200
    except Exception:
        return False


def _inject_auth_cookie(ctx, token):
    """把令牌写入官网前端使用的 auth Cookie。

    官网当前版本的前端从 Cookie auth（JSON）读取登录态，但 SSO 登录只把令牌
    写进了 localStorage 的 AUTH_TOKEN，导致页面仍显示「未登录/没有权限」。
    这里按官网前端的格式补写一次 Cookie，使页面和接口的登录态一致。
    """
    if not token:
        return False
    try:
        state = {"state": {"token": token, "loading": False}, "version": 0}
        value = urllib.parse.quote(json.dumps(state, separators=(",", ":")), safe="")
        try:
            ctx.add_cookies([{"name": "auth", "value": value, "url": "https://www.pointhouse.cn/"}])
        except Exception:
            ctx.add_cookies([{"name": "auth", "value": value, "domain": "www.pointhouse.cn", "path": "/"}])
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# 运行管理器（供 taskboard 调用）
# --------------------------------------------------------------------------

class ChiguanManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.worker = None
        self.stop_event = threading.Event()
        self.login_worker = None
        self.state = {
            "busy": False,
            "stopping": False,
            "stage": "idle",
            "message": "",
            "rows": [],
            "current": None,
            "stats": {"standard": 0, "reference": 0, "ai_text": 0, "ai_asr": 0, "manual": 0,
                      "done_tasks": 0, "skipped_tasks": 0},
            "logs": [],
            "login": {"state": "unknown", "message": "尚未检查池馆登录状态"},
        }
        self.token = ""
        self._browser_ctx_owner = None

    # ---- 状态 ----
    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.state, ensure_ascii=False))

    def _log(self, msg):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {mask_secret(str(msg))}"
        with self.lock:
            logs = self.state.setdefault("logs", [])
            logs.append(line)
            if len(logs) > 300:
                del logs[:-300]
        print("[chiguan]", mask_secret(str(msg)), flush=True)

    def _update(self, **kwargs):
        with self.lock:
            self.state.update(kwargs)

    def _set_login(self, state, message):
        with self.lock:
            self.state["login"] = {"state": state, "message": message}

    def _set_row(self, row):
        with self.lock:
            rows = self.state.setdefault("rows", [])
            for i, r in enumerate(rows):
                if r.get("id") == row.get("id"):
                    rows[i] = row
                    break
            else:
                rows.append(row)
            self.state["current"] = row

    # ---- 登录 ----
    def start_login(self):
        with self.lock:
            if self.login_worker and self.login_worker.is_alive():
                return {"ok": True, "started": False, "message": "登录窗口已经打开，请在弹出的浏览器里完成登录"}
            if self.state.get("busy"):
                return {"ok": False, "error": "正在运行池馆任务，请先停止"}
            self._set_login("waiting", "请在弹出的浏览器窗口中登录池馆（最多等待 5 分钟）")
        self.login_worker = threading.Thread(target=self._login_thread, daemon=True)
        self.login_worker.start()
        return {"ok": True, "started": True, "message": "已打开池馆登录窗口，请在浏览器里完成登录"}

    def _login_thread(self):
        from playwright.sync_api import sync_playwright
        ctx = None
        try:
            with sync_playwright() as pw:
                ctx = _launch_context(pw, headless=False)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                # 注意：官网旧地址 /login 目前打开是空白页，真实登录入口在 /sso/login
                page.goto(f"{WEB_BASE}/sso/login?redirect=%2F", wait_until="domcontentloaded", timeout=60000)
                deadline = time.time() + 300
                while time.time() < deadline:
                    time.sleep(2)
                    try:
                        if page.is_closed() or not ctx.pages:
                            self._set_login("none", "登录窗口已关闭，尚未完成登录；如已登录可点「刷新状态」")
                            return
                        token = page.evaluate(SCAN_TOKEN_JS)
                    except Exception:
                        token = None
                    if token and _check_token(token):
                        self.token = token
                        _inject_auth_cookie(ctx, token)
                        self._set_login("logged_in", "已登录池馆，登录态保存在本机浏览器的独立配置里")
                        self._log("✓ 池馆登录成功")
                        return
                self._set_login("failed", "等待登录超时，请重新点击「登录池馆」")
        except Exception as exc:  # noqa: BLE001
            self._set_login("failed", "打开登录窗口失败：" + mask_secret(str(exc))[:160])
        finally:
            try:
                if ctx is not None:
                    ctx.close()
            except Exception:
                pass

    def check_login(self):
        """无窗口检查登录态（读取持久化浏览器里的 token）。"""
        with self.lock:
            if self.login_worker and self.login_worker.is_alive():
                return {"ok": True, "state": "waiting", "message": "登录窗口已打开，请先完成登录"}
        token = self.token
        if token and _check_token(token):
            self._set_login("logged_in", "已登录池馆")
            return {"ok": True, "state": "logged_in", "message": "已登录池馆"}
        ctx = None
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                ctx = _launch_context(pw, headless=True)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(WEB_BASE, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(1200)
                token = page.evaluate(SCAN_TOKEN_JS)
                if token and _check_token(token):
                    self.token = token
                    _inject_auth_cookie(ctx, token)
                    self._set_login("logged_in", "已登录池馆")
                    return {"ok": True, "state": "logged_in", "message": "已登录池馆"}
            self._set_login("none", "未登录池馆或登录已失效，请点击「登录池馆」")
            return {"ok": True, "state": "none", "message": "未登录池馆或登录已失效，请点击「登录池馆」"}
        except Exception as exc:  # noqa: BLE001
            msg = "检查登录状态失败：" + mask_secret(str(exc))[:140]
            self._set_login("unknown", msg)
            return {"ok": False, "state": "unknown", "message": msg}
        finally:
            try:
                if ctx is not None:
                    ctx.close()
            except Exception:
                pass

    # ---- 启动 / 停止 ----
    def start(self, links_text=None, cfg=None, fill_only=None):
        cfg = creds_mod.normalize_config(cfg if cfg is not None else {})
        links = read_links(links_text)
        if not links:
            return {"ok": False, "error": "请先填写至少一个池馆课程或小节链接"}
        with self.lock:
            if self.state.get("busy"):
                return {"ok": False, "error": "池馆任务正在运行"}
            if self.login_worker and self.login_worker.is_alive():
                return {"ok": False, "error": "正在等待池馆登录，请先完成登录"}
            text_cred, text_model = creds_mod.resolve_slot(cfg, "chiguan_text")
            if not (text_cred and text_cred.get("api_key") and text_model):
                return {"ok": False, "error": "请先在池馆面板为文本模型绑定可用接口并填写模型"}
            self.stop_event.clear()
            self.state.update({
                "busy": True, "stopping": False, "stage": "expanding", "message": "准备中…",
                "rows": [], "current": None,
                "stats": {"standard": 0, "reference": 0, "ai_text": 0, "ai_asr": 0, "manual": 0,
                          "done_tasks": 0, "skipped_tasks": 0},
                "logs": [],
            })
        self.worker = threading.Thread(target=self._run, args=(links, cfg, fill_only), daemon=True)
        self.worker.start()
        return {"ok": True, "started": True}

    def stop(self):
        with self.lock:
            if not self.state.get("busy"):
                return {"ok": True, "stopping": False}
            self.state["stopping"] = True
            self.stop_event.set()
            self.state["message"] = "正在停止…"
        return {"ok": True, "stopping": True}

    # ---- 运行主流程 ----
    def _run(self, links, cfg, fill_only):
        from playwright.sync_api import sync_playwright
        ctx = None
        try:
            self._log("开始池馆听力任务")
            self._update(stage="login", message="检查池馆登录态…")
            token = self.token
            ctx = None
            with sync_playwright() as pw:
                self._log("启动浏览器…")
                ctx = _launch_context(pw, headless=False)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(WEB_BASE, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(1000)
                token = page.evaluate(SCAN_TOKEN_JS) or token
                if not (token and _check_token(token)):
                    self._set_login("none", "未登录池馆或登录已失效")
                    raise ChiguanError("池馆未登录或登录已失效，请先点击「登录池馆」完成登录")
                self.token = token
                if _inject_auth_cookie(ctx, token):
                    self._log("已同步登录态到页面 Cookie")
                self._set_login("logged_in", "已登录池馆")
                prog = load_progress()
                pace = PACE_PRESETS.get(str(cfg.get("chiguan_pace") or "standard"), PACE_PRESETS["standard"])
                if pace["base"] <= 0 and pace["perq"] <= 0:
                    self._log("当前提交节奏：不等待（0 秒，填完立刻提交）")
                else:
                    self._log(f"当前提交节奏：{pace['label']}（基础 {pace['base']} 秒 + 每题 {pace['perq']} 秒，上限 {pace['max']} 秒）")
                fill_only = bool(cfg.get("chiguan_fill_only")) if fill_only is None else bool(fill_only)
                if fill_only:
                    self._log("当前为「只填不提交」模式：填好答案并停留后不会点提交")

                for idx, link in enumerate(links):
                    if self.stop_event.is_set():
                        break
                    self._process_link(page, ctx, link, cfg, prog, token, pace, fill_only)

            self._finish("stopped" if self.stop_event.is_set() else "done",
                         "已停止" if self.stop_event.is_set() else "全部任务处理完成")
        except Exception as exc:  # noqa: BLE001
            if self.stop_event.is_set():
                self._finish("stopped", "已停止")
            else:
                self._log("运行出错：" + mask_secret(str(exc))[:240])
                self._finish("failed", "运行出错：" + mask_secret(str(exc))[:160])
        finally:
            try:
                if ctx is not None:
                    ctx.close()
            except Exception:
                pass

    def _finish(self, stage, message):
        with self.lock:
            self.state["busy"] = False
            self.state["stopping"] = False
            self.state["stage"] = stage
            self.state["message"] = message
            for r in self.state.get("rows", []):
                if r.get("status") == "running":
                    r["status"] = "stopped" if stage == "stopped" else ("failed" if stage == "failed" else "done")

    def _process_link(self, page, ctx, link, cfg, prog, token, pace, fill_only):
        row_id = link["key"]
        row = {
            "id": row_id, "url": link["url"], "mode": link["kind"],
            "title": "", "unit": "", "part": "", "section": "",
            "status": "running",
            "unit_kind": "section" if link["kind"] == "book" else "question",
            "total": 0, "done": 0,
            "total_questions": 0, "done_questions": 0,
            "current": None, "stats": {"standard": 0, "reference": 0, "ai_text": 0, "ai_asr": 0, "manual": 0},
            "message": "解析链接…",
        }
        self._set_row(row)
        self._update(stage="expanding", message="解析 " + link["url"])
        resolved = resolve_link(link)
        row["title"] = resolved["title"]
        row["course"] = resolved.get("course", {}).get("name") or ""
        row["classroom_id"] = resolved.get("classroom_id") or ""
        course_id = link["course_id"]
        remote_cache = {}

        if link["kind"] == "section":
            entry = resolved["entry"]
            row.update({"unit": entry["unit"], "part": entry["part"], "section": entry["section"]})
            tasks = entry["tasks"]
            # 先查远端提交记录：用户手动做过的题目自动识别为已完成并跳过
            done_ids = self._remote_done_ids(entry.get("content_id") or link["content_id"], token, remote_cache)
            self._sync_remote_done(prog, tasks, entry, done_ids)
            # 预取题目数，得到总小题进度
            task_qcounts = {}
            for t in tasks:
                try:
                    task_qcounts[t["id"]] = len(fetch_questions(t["id"], token=token))
                except Exception:
                    task_qcounts[t["id"]] = 0
            row["total"] = sum(task_qcounts.values())
            row["total_questions"] = row["total"]
            row["done_questions"] = 0
            row["tasks_total"] = len(tasks)
            row["tasks_done"] = 0
            # 已完成的题直接从进度里扣除并计入 done
            for t in tasks:
                if progress_is_done(prog, t["id"]):
                    row["done_questions"] += task_qcounts.get(t["id"], 0)
                    row["tasks_done"] += 1
            row["done"] = row["done_questions"]
            row["message"] = f"共 {len(tasks)} 个任务 / {row['total']} 小题"
            self._set_row(row)
            todo = [(ti, t) for ti, t in enumerate(tasks) if not progress_is_done(prog, t["id"])]
            if not todo:
                row["status"] = "done"
                row["done"] = row["total"]
                row["done_questions"] = row["total"]
                row["message"] = "该小节已完成，跳过"
                self._set_row(row)
                return
            for ti, t in todo:
                if self.stop_event.is_set():
                    row["status"] = "stopped"
                    self._set_row(row)
                    return
                row["current"] = {
                    "unit": entry["unit"], "part": entry["part"], "section": entry["section"],
                    "task": t["name"], "task_index": ti + 1, "task_total": len(tasks),
                    "q_index": 0, "q_total": 0, "q_total_in_task": 0,
                    "section_index": 1, "section_total": 1,
                }
                self._set_row(row)
                qcount = task_qcounts.get(t["id"], 0)
                status = self._process_task(page, ctx, row, resolved, entry, t, cfg, prog, token, pace, fill_only)
                answered = int(row.pop("answered_this_task", 0) or 0)
                if status == "DONE":
                    row["tasks_done"] += 1
                    row["done_questions"] = min(row["total"], row["done_questions"] + answered)
                    row["done"] = row["done_questions"]
                elif status == "FILLED":
                    row["tasks_done"] += 1
                    row["done"] = row["done_questions"]
                self._set_row(row)
            row["status"] = "done" if row["done"] >= row["total"] else "partial"
            row["message"] = f"完成 {row['done']}/{row['total']} 小题"
            self._set_row(row)
            return

        # ---- 整本书：主进度按目录项（小节）计 ----
        entries = resolved["entries"]
        row["total"] = len(entries)
        row["total_questions"] = 0
        for e in entries:
            row["total_questions"] += sum(len(entry["tasks"]) for entry in [e])
        row["total_tasks"] = sum(len(e["tasks"]) for e in entries)
        row["message"] = f"共 {len(entries)} 节 / {row['total_tasks']} 个任务"
        self._set_row(row)
        for e_idx, entry in enumerate(entries):
            if self.stop_event.is_set():
                row["status"] = "stopped"
                self._set_row(row)
                return
            tasks = entry["tasks"]
            done_ids = self._remote_done_ids(entry.get("content_id"), token, remote_cache)
            self._sync_remote_done(prog, tasks, entry, done_ids)
            all_done = all(progress_is_done(prog, t["id"]) for t in tasks)
            if all_done:
                row["done"] += 1
                row["done_questions"] += 0
                self._set_row(row)
                continue
            row.update({"unit": entry["unit"], "part": entry["part"], "section": entry["section"],
                        "message": f"第 {e_idx + 1}/{len(entries)} 节 · {entry['section']}"})
            row["current"] = {
                "unit": entry["unit"], "part": entry["part"], "section": entry["section"],
                "task": "", "task_index": 0, "task_total": len(tasks),
                "q_index": 0, "q_total": 0, "q_total_in_task": 0,
                "section_index": e_idx + 1, "section_total": len(entries),
            }
            self._set_row(row)
            for ti, t in enumerate(tasks):
                if self.stop_event.is_set():
                    row["status"] = "stopped"
                    self._set_row(row)
                    return
                if progress_is_done(prog, t["id"]):
                    continue
                row["current"]["task"] = t["name"]
                row["current"]["task_index"] = ti + 1
                self._set_row(row)
                self._process_task(page, ctx, row, resolved, entry, t, cfg, prog, token, pace, fill_only)
            row["done"] += 1
            row["done_questions"] += 1
            row["message"] = f"已完成第 {e_idx + 1}/{len(entries)} 节"
            self._set_row(row)
        row["status"] = "done" if row["done"] >= row["total"] else "partial"
        row["message"] = f"完成 {row['done']}/{row['total']} 节"
        self._set_row(row)

    def _remote_done_ids(self, content_id, token, cache):
        key = str(content_id)
        if key in cache:
            return cache[key]
        try:
            ids = fetch_completed_task_ids(content_id, token)
        except Exception as exc:  # noqa: BLE001
            self._log("读取远端已完成状态失败（改用本地进度）：" + mask_secret(str(exc))[:120])
            ids = set()
        cache[key] = ids
        return ids

    def _sync_remote_done(self, prog, tasks, entry, done_ids):
        changed = 0
        for t in tasks:
            tid = str(t.get("id"))
            if tid in done_ids and not progress_is_done(prog, tid):
                prog.setdefault("tasks", {})[tid] = {
                    "status": "DONE", "source": "remote", "task_name": t.get("name") or "",
                    "unit": entry.get("unit") or "", "part": entry.get("part") or "",
                    "section": entry.get("section") or "", "content_id": entry.get("content_id"),
                    "time": now_str(), "note": "远端已有提交记录，自动识别为已完成",
                }
                changed += 1
        if changed:
            save_progress(prog)
            names = "、".join(t.get("name") or str(t.get("id")) for t in tasks if str(t.get("id")) in done_ids)
            self._log(f"✓ 远端已完成 {changed} 个任务，自动跳过：{entry.get('section') or ''} / {names}")

    def _process_task(self, page, ctx, row, resolved, entry, task, cfg, prog, token, pace, fill_only):
        task_id = int(task["id"])
        row["current"] = {
            "unit": entry["unit"], "part": entry["part"], "section": entry["section"],
            "task": task["name"], "task_index": row["current"]["task_index"] if row.get("current") else 1,
            "task_total": row["current"]["task_total"] if row.get("current") else len(entry["tasks"]),
            "q_index": 0, "q_total": 0, "q_total_in_task": 0,
            "section_index": row["current"]["section_index"] if row.get("current") else 1,
            "section_total": row["current"]["section_total"] if row.get("current") else 1,
        }
        self._set_row(row)
        self._update(stage="running", message=f"取题：{entry['section']} / {task['name']}")
        try:
            meta, qs, plans, stats, transcript = build_task_plan(
                task, cfg, token=token, log=self._log, stop_event=self.stop_event)
        except Exception as exc:  # noqa: BLE001
            self._log(f"✗ {entry['section']} / {task['name']} 取题或作答失败：{mask_secret(str(exc))[:160]}")
            mark_progress(prog, task_id, "FAILED", error=mask_secret(str(exc))[:200],
                          unit=entry["unit"], part=entry["part"], section=entry["section"],
                          content_id=entry["content_id"], task_name=task["name"], mode=row["mode"])
            row["stats"]["standard"] += 0
            return "FAILED"

        qtotal = len(qs)
        if qtotal == 0:
            msg = "该任务没有题目（可能是纯音视频/说明页），已自动跳过"
            self._log(f"ℹ {entry['section']} / {task['name']}：{msg}")
            mark_progress(prog, task_id, "DONE", task_name=task["name"], unit=entry["unit"], part=entry["part"],
                          section=entry["section"], content_id=entry["content_id"], mode=row["mode"],
                          answered=0, questions=0, source="empty", note=msg)
            return "DONE"
        row["current"]["q_total_in_task"] = qtotal
        row["current"]["q_total"] = qtotal
        row["current"]["q_index"] = 0
        self._set_row(row)
        self._log(f"▶ {entry['unit']} · {entry['part']} · {entry['section']} / {task['name']}（{qtotal} 小题；"
                  f"标准 {stats['standard']}、参考 {stats['reference']}、AI {stats['ai_text']}、ASR {stats['ai_asr']}、人工 {stats['manual']}）")

        answers_payload = {
            str(qid): {
                "mode": p["mode"], "values": p.get("values") or [], "type": p.get("type") or "",
            }
            for qid, p in plans.items() if p.get("mode") in ("radio", "text", "skip")
        }
        manual_count = sum(1 for p in plans.values() if p.get("mode") == "manual")
        answered_count = sum(1 for p in plans.values() if p.get("mode") in ("radio", "text"))

        url = task_page_url(resolved["course"]["id"], entry["content_id"], resolved.get("classroom_id"))
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2500)
        except Exception as exc:  # noqa: BLE001
            self._log("打开任务页失败：" + mask_secret(str(exc))[:140])
            mark_progress(prog, task_id, "FAILED", error="页面打开失败",
                          unit=entry["unit"], part=entry["part"], section=entry["section"],
                          content_id=entry["content_id"], task_name=task["name"], mode=row["mode"])
            return "FAILED"

        no_perm = ""
        try:
            body_text = page.inner_text("body") or ""
            if "没有权限" in body_text or "请登录后查看课程内容" in body_text:
                no_perm = "页面提示没有权限：登录态未生效，或该账号没有此课程权限"
        except Exception:
            pass
        if no_perm:
            self._log("✗ " + no_perm)
            mark_progress(prog, task_id, "FAILED", error=no_perm[:200],
                          unit=entry["unit"], part=entry["part"], section=entry["section"],
                          content_id=entry["content_id"], task_name=task["name"], mode=row["mode"])
            return "FAILED"

        # 多任务小节默认打开第一个任务标签：只有当前不在目标任务标签时才切换（已是目标标签绝不点击），
        # 因为官网切标签会清空未提交的填写内容
        qids = [str(k) for k in plans.keys()]
        tab_info = {"found": False, "switched": False}
        try:
            tab_info = page.evaluate(CLICK_TEXT_JS, {"kind": "task", "text": task["name"]}) or tab_info
        except Exception:
            pass
        if isinstance(tab_info, dict):
            if tab_info.get("blocked"):
                msg = (f"当前标签「{tab_info.get('active') or '原标签'}」还有未提交的填写内容，"
                       f"为避免切换标签把答案重置，未切换到「{task['name']}」")
                self._log("⚠ " + msg)
                mark_progress(prog, task_id, "FAILED", error=msg[:200],
                              unit=entry["unit"], part=entry["part"], section=entry["section"],
                              content_id=entry["content_id"], task_name=task["name"], mode=row["mode"])
                return "FAILED"
            if tab_info.get("switched"):
                self._log(f"已切换到任务标签：{task['name']}")
            elif tab_info.get("already"):
                self._log(f"当前已显示「{task['name']}」，不点击标签切换")
        ready = False
        deadline = time.time() + 8
        while time.time() < deadline:
            if self.stop_event.is_set():
                raise ChiguanError("已停止")
            try:
                ready = bool(page.evaluate(TASK_READY_JS, {"qids": qids, "text": task["name"]}))
            except Exception:
                ready = False
            if ready:
                break
            page.wait_for_timeout(300)
        if not ready:
            self._log(f"⚠ 未检测到 {task['name']} 的题目控件，仍尝试填写")

        filled_radio, filled_text = 0, 0
        done_radio_ids, done_text_ids = set(), set()
        for attempt in range(20):
            if self.stop_event.is_set():
                raise ChiguanError("已停止")
            try:
                res = page.evaluate(FILL_JS, {"answers": answers_payload})
            except Exception as exc:  # noqa: BLE001
                self._log("页面脚本执行失败：" + mask_secret(str(exc))[:120])
                res = None
            if res:
                # 用 qid 集合统计，重试不会重复计数
                for x in res.get("radios") or []:
                    done_radio_ids.add(str(x))
                for x in res.get("texts") or []:
                    done_text_ids.add(str(x))
                filled_radio, filled_text = len(done_radio_ids), len(done_text_ids)
                missing = set(str(x) for x in (res.get("missing") or []))
                row["current"]["q_index"] = min(qtotal, filled_radio + filled_text)
                if row.get("mode") == "section":
                    row["done"] = min(row.get("total") or qtotal, (row.get("done_questions") or 0) + filled_radio + filled_text)
                self._set_row(row)
                if res.get("submit") and not missing:
                    break
                if res.get("next") and (filled_radio + filled_text) > 0:
                    page.evaluate(CLICK_TEXT_JS, {"kind": "next"})
                    page.wait_for_timeout(1800)
                    continue
                if not missing:
                    break
            page.wait_for_timeout(500)

        row["current"]["q_index"] = min(qtotal, filled_radio + filled_text)
        row["current"]["q_total"] = qtotal
        row["answered_this_task"] = min(qtotal, filled_radio + filled_text)
        if row.get("mode") == "section":
            row["done"] = min(row.get("total") or qtotal, (row.get("done_questions") or 0) + filled_radio + filled_text)
        self._set_row(row)
        self._log(f"已填：选择/判断 {filled_radio} 题、文本 {filled_text} 题、需人工 {manual_count} 题")
        for key, val in stats.items():
            row["stats"][key] = row["stats"].get(key, 0) + val
        with self.lock:
            st = self.state["stats"]
            for key, val in stats.items():
                st[key] = st.get(key, 0) + val

        method = {
            "task_name": task["name"], "unit": entry["unit"], "part": entry["part"],
            "section": entry["section"], "content_id": entry["content_id"], "mode": row["mode"],
            "answered": filled_radio + filled_text, "questions": qtotal,
            "source_counts": dict(stats), "manual": manual_count,
        }

        if fill_only:
            # 只填不交：停留一小会儿便于查看，然后换下一任务（不记完成）
            self._log("只填不提交模式：已停在当前页面，3 秒后继续下一任务（本题不会记为完成）")
            page.wait_for_timeout(3000)
            mark_progress(prog, task_id, "FILLED", **method)
            return "FILLED"

        filled_now = filled_radio + filled_text
        if filled_now < answered_count:
            msg = (f"已填 {filled_now}/{qtotal} 题，还有 {qtotal - filled_now} 题未填入页面"
                   f"（平台要求全部完成才能提交，未点击提交）")
            self._log("⚠ " + msg)
            mark_progress(prog, task_id, "FAILED", error=msg, **method)
            return "FAILED"
        if manual_count > 0:
            msg = f"有 {manual_count} 题需人工处理，平台要求全部完成才能提交，未点击提交"
            self._log("⚠ " + msg)
            mark_progress(prog, task_id, "FAILED", error=msg, **method)
            return "FAILED"
        if filled_now == 0:
            self._log("⚠ 页面上没有找到可填的题目，跳过提交")
            mark_progress(prog, task_id, "FAILED", error="未找到可填题目", **method)
            return "FAILED"

        hold = min(max(pace["base"] + qtotal * pace["perq"], pace["base"]), pace["max"])
        hold = max(0, int(hold))
        if hold <= 0:
            self._update(stage="holding", message=f"不等待，立即提交（{entry['section']} / {task['name']}）")
            self._log("「不等待」档位：填完直接提交")
        else:
            self._update(stage="holding", message=f"等待 {hold} 秒后提交（{entry['section']} / {task['name']}）")
            self._log(f"停留 {hold} 秒后提交…")
            end = time.time() + hold
            last_log = 0
            while time.time() < end:
                if self.stop_event.is_set():
                    mark_progress(prog, task_id, "STOPPED", **method)
                    raise ChiguanError("已停止")
                time.sleep(1)
                if time.time() - last_log >= 20:
                    last_log = time.time()
                    self._log(f"提交倒计时 {max(0, int(end - time.time()))} 秒")

        clicked = False
        try:
            clicked = bool(page.evaluate(CLICK_TEXT_JS, {"kind": "submit"}))
        except Exception:
            clicked = False
        if not clicked:
            try:
                btns = page.locator("button:not([disabled])")
                for i in range(min(btns.count(), 40)):
                    b = btns.nth(i)
                    txt = re.sub(r"\s+", "", (b.inner_text() or ""))
                    if re.search(r"提交|交卷", txt) and not re.search(r"已提交|提交成功|提交中|重新提交", txt):
                        b.click(timeout=4000)
                        clicked = True
                        break
            except Exception:
                clicked = False
        if not clicked:
            self._log("⚠ 没找到可用的页面提交按钮（页面可能已提交过），本题记为失败")
            mark_progress(prog, task_id, "FAILED", error="未找到可用的提交按钮", **method)
            return "FAILED"

        # 提交后如弹出确认框，点击确认
        page.wait_for_timeout(800)
        try:
            if page.evaluate(CLICK_TEXT_JS, {"kind": "confirm"}):
                self._log("检测到提交确认框，已点击确认")
        except Exception:
            pass

        # 以远端提交记录为准确认是否真的提交成功，避免“已提交”按钮导致的误记完成
        verified = None
        for i in range(8):
            page.wait_for_timeout(1500)
            try:
                done_now = fetch_completed_task_ids(entry["content_id"], token)
            except Exception as exc:  # noqa: BLE001
                self._log("提交后核对记录失败：" + mask_secret(str(exc))[:120])
                verified = None
                break
            if str(task_id) in done_now:
                verified = True
                break
            verified = False
        if verified is False:
            self._log(f"⚠ 已点击提交但未查到提交记录：{entry['section']} / {task['name']}，记为失败待核对")
            mark_progress(prog, task_id, "FAILED", error="点击提交后未确认到提交记录", **method)
            return "FAILED"

        self._log(f"✓ 已提交并确认：{entry['section']} / {task['name']}")
        mark_progress(prog, task_id, "DONE", **method)
        with self.lock:
            self.state["stats"]["done_tasks"] += 1
        self._update(stage="running", message=f"已提交 {entry['section']} / {task['name']}")
        return "DONE"


CHIGUAN = ChiguanManager()
