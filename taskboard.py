#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""洛谷团队作业 · 任务本进度面板（本地网页控制台）

启动后会在浏览器打开 http://127.0.0.1:8765/ ：
  - 监视 taskbook.txt，粘贴题单链接保存后自动出现进度条
  - 按钮 / 热键 F8 开始运行；可勾选"粘贴后自动开始"
  - 每个题单一条进度条，跑完后留在页面上
  - 从 taskbook.txt 删掉链接，对应进度条自动消失
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from winutil import HIDDEN_CREATIONFLAGS
import credentials as creds_mod
import chiguan as chiguan_mod
CHIGUAN = chiguan_mod.CHIGUAN

ROOT = Path(os.environ.get("LOCALJUDGE_HOME") or Path(__file__).resolve().parent).resolve()
PY = sys.executable
BOOK = ROOT / "taskbook.txt"
STATE = ROOT / "taskbook_state.json"
PROGRESS = ROOT / "problem_progress.json"
CONFIG_FILE = ROOT / "config.json"
BENCH_DIR = ROOT / "benchmarks"
BATCH_RUNS = ROOT / "batch_runs"
# 池馆听力模块使用独立数据文件，避免与洛谷题单/比赛数据混在一起
CHIGUAN_BOOK = ROOT / "taskbook_chiguan.txt"

DEFAULT_API_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_VISION_API_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_VISION_MODEL = "qwen3.8-omni-flash"

URL_RE = re.compile(r"(training|contest)/(\d+)")
BARE_ID_RE = re.compile(r"^\s*(\d{6,})\s*$")
PROG_RE = re.compile(r"\[(\d+)/(\d+)\]\s+(\S+)")
CAPTCHA_WAIT_RE = re.compile(r"CAPTCHA_WAIT:(\d+|INF)")
SUBMIT_RATE_LIMIT_RE = re.compile(r"SUBMIT_RATE_LIMIT:(\d+)")
SUBMIT_RATE_WAIT_RE = re.compile(r"SUBMIT_RATE_WAIT:(\d+)")
LUOGU_ACCEPTED_MARKER = "LUOGU_ACCEPTED:"
RESULT_RE = re.compile(r"^\[Result\]\s+(.+?)\s*$")
FAIL_WITH_REASON_RE = re.compile(r"^FAIL\s*\((.+)\)$")
DEFAULT_CAPTCHA_WAIT = 60
CAPTCHA_WAIT_CHOICES = (0, 15, 30, 45, 60, 90)
CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

STATUS_CN = {
    "OJ_AC": "AC",
    "OJ_WA": "评测 WA（答案错误）",
    "OJ_TLE": "评测 TLE（运行超时）",
    "OJ_MLE": "评测 MLE（内存超限）",
    "OJ_RE": "评测 RE（运行错误）",
    "OJ_CE": "评测 CE（编译错误）",
    "OJ_PC": "评测部分正确",
    "OJ_UNKNOWN": "等待评测结果超时或状态未知",
    "CAPTCHA_TIMEOUT": "验证码超时未验证",
    "CAPTCHA_SKIPPED": "遇到验证码已跳过",
    "LOGIN_REQUIRED": "洛谷登录失效",
    "FAILED": "未通过",
    "SUBMISSION_BLOCKED": "提交被拦截",
    "MANUAL_SUBMISSION_TIMEOUT": "提交后未确认结果",
}
REASON_CN = {
    "MAX_REPAIRS_EXCEEDED": "多次修复后样例仍未通过",
    "LOCAL_VALIDATION_ERROR": "本地校验失败",
    "CODE_EXTRACTION_ERROR": "模型回复中没有可用代码",
    "MODEL_ERROR": "AI 接口调用失败",
    "GXX_NOT_FOUND": "找不到 g++ 编译器",
    "LUOGU_CAPTCHA_REQUIRED": "遇到验证码未完成",
    "LUOGU_CAPTCHA_TIMEOUT": "验证码超时未验证",
    "LUOGU_LOGIN_REQUIRED": "洛谷登录失效",
    "MAIN_SUBMIT_FAILED": "提交失败（未确认到新提交）",
    "OJ_RESULT_TIMEOUT": "等待评测结果超时",
    "MAX_OJ_REPAIRS_EXCEEDED": "多次修改后仍未通过评测",
    "AGENT_RECORD_MISSING": "未生成答题记录",
    "CE": "本地编译失败",
    "WA": "样例答案错误",
    "RE": "样例运行错误",
    "TLE": "样例运行超时",
}


def split_tid(tid):
    """Return (kind, source_id) from a taskbook key."""
    if str(tid).startswith("contest:"):
        return "contest", str(tid).split(":", 1)[1]
    if str(tid).startswith("training:"):
        return "training", str(tid).split(":", 1)[1]
    return "training", str(tid)


def parse_accepted_marker(output):
    """Extract accepted problem IDs emitted by fetch_training.

    Returns (accepted_set, marker_found).  For contests the list contains only
    problems accepted by a submission inside that contest; for trainings it is
    the account-wide accepted status from the training page.
    """
    accepted = set()
    found = False
    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line.startswith(LUOGU_ACCEPTED_MARKER):
            continue
        payload = line[len(LUOGU_ACCEPTED_MARKER):].strip()
        try:
            values = json.loads(payload)
        except Exception:
            continue
        if isinstance(values, list):
            found = True
            for value in values:
                pid = str(value or "").strip().upper()
                if pid:
                    accepted.add(pid)
    return accepted, found


def normalize_captcha_wait(value, default=DEFAULT_CAPTCHA_WAIT):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    if number <= 0:
        return 0
    return number if number in CAPTCHA_WAIT_CHOICES else default


def verdict_cn(value):
    return REASON_CN.get(str(value or "").upper(), str(value or ""))


def describe_failure(status, reason=None, local_reason=None):
    status = str(status or "")
    reason = str(reason or "")
    if status == "OJ_AC":
        return ""
    reason_key = reason or status
    upper_reason = reason_key.upper()
    if upper_reason == "MAX_REPAIRS_EXCEEDED" and local_reason:
        return f"多次修复后样例仍未通过（最后一次：{verdict_cn(local_reason)}）"
    if upper_reason in REASON_CN:
        return REASON_CN[upper_reason]
    if status in STATUS_CN:
        return STATUS_CN[status]
    return reason_key or "未通过"


LOG_FILE = ROOT / "taskboard.log"


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    line = f"[{now_str()}] {msg}"
    print(line, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def session_kwargs():
    """Make child processes killable together with their descendants."""
    if os.name == "nt":
        return {}
    return {"start_new_session": True}


def kill_process_tree(proc):
    """Force-kill a child process and everything it spawned (Windows + POSIX)."""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15,
                           creationflags=HIDDEN_CREATIONFLAGS)
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except Exception:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
    except Exception as exc:  # noqa: BLE001
        log(f"kill process {pid} failed: {exc}")
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


class LoginManager:
    """Tracks the Luogu login session stored in the persistent Playwright profile."""

    def __init__(self):
        self.lock = threading.RLock()
        self.logged_in = None        # True / False / None (not checked yet)
        self.name = ""
        self.login_running = False
        self.login_proc = None
        self.checking = False
        self.checked_at = 0.0
        self.message = ""

    def _snapshot_locked(self):
        return {
            "logged_in": self.logged_in,
            "name": self.name,
            "login_running": self.login_running,
            "checking": self.checking,
            "message": self.message,
            "checked_at": self.checked_at,
        }

    def public(self):
        with self.lock:
            return self._snapshot_locked()

    def mark_logged_out(self, message="洛谷账号未登录或登录已失效，请点击「登录洛谷」重新登录"):
        with self.lock:
            self.logged_in = False
            self.name = ""
            self.checked_at = time.time()
            self.message = message

    def check(self, refresh=False, timeout=90):
        """Probe the persistent profile in a headless child process."""
        with self.lock:
            if self.login_running:
                return self._snapshot_locked()
            already = self.checking
            if not already:
                if (not refresh and self.logged_in is not None
                        and time.time() - self.checked_at < 30):
                    return self._snapshot_locked()
                if BOARD.worker_alive:
                    return self._snapshot_locked()
                self.checking = True
        if already:
            deadline = time.time() + 60
            while time.time() < deadline:
                with self.lock:
                    if not self.checking:
                        return self._snapshot_locked()
                time.sleep(0.25)
            return self.public()

        info = {"logged_in": None, "name": ""}
        message = ""
        try:
            proc = subprocess.Popen(
                [PY, "-u", str(ROOT / "luogu_main.py"), "--check-login", "--json"],
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", env=CHILD_ENV,
                creationflags=HIDDEN_CREATIONFLAGS,
                **session_kwargs(),
            )
            try:
                out, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                kill_process_tree(proc)
                out = ""
                message = "检测登录状态超时，请点击「刷新状态」重试"
            for line in (out or "").splitlines():
                if line.startswith("LUOGU_LOGIN_STATUS:"):
                    try:
                        info = json.loads(line.split(":", 1)[1])
                    except Exception:
                        pass
            if info.get("error") and not message:
                message = f"检测登录状态失败：{str(info.get('error'))[:160]}"
            elif info.get("logged_in") is None and not message:
                message = "检测登录状态失败，请点击「刷新状态」重试"
        except Exception as exc:  # noqa: BLE001
            message = f"检测登录状态失败: {exc}"
        logged = info.get("logged_in")
        name = str(info.get("name") or "")
        with self.lock:
            self.checking = False
            self.checked_at = time.time()
            if logged is not None:
                self.logged_in = bool(logged)
                self.name = name if logged else ""
                self.message = "" if logged else "尚未登录洛谷，请点击「登录洛谷」完成登录"
            elif message:
                self.message = message
            result = self._snapshot_locked()
        log(f"login check: logged_in={result['logged_in']} name={result['name']!r} "
            f"msg={result['message']!r}")
        return result

    def check_async(self):
        with self.lock:
            if self.checking or self.login_running or BOARD.worker_alive:
                return
        threading.Thread(target=self.check, kwargs={"refresh": True}, daemon=True).start()

    def start_login(self):
        with self.lock:
            if self.login_running:
                return {"ok": True, "started": False, **self._snapshot_locked()}
            if BOARD.worker_alive:
                return {"ok": False, "started": False,
                        "error": "任务正在运行，请先点「停止」再重新登录",
                        **self._snapshot_locked()}
            self.login_running = True
            self.logged_in = None
            self.message = "正在打开浏览器，请在弹出的窗口中完成洛谷登录…"
        try:
            proc = subprocess.Popen(
                [PY, "-u", str(ROOT / "luogu_main.py"), "--login"],
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", env=CHILD_ENV,
                creationflags=HIDDEN_CREATIONFLAGS,
                **session_kwargs(),
            )
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                self.login_running = False
                self.logged_in = False
                self.checked_at = time.time()
                self.message = f"无法启动登录浏览器: {exc}"
            return {"ok": False, "started": False, "error": self.message, **self.public()}
        with self.lock:
            self.login_proc = proc
        threading.Thread(target=self._watch_login, args=(proc,), daemon=True).start()
        log(f"login started pid={proc.pid}")
        return {"ok": True, "started": True, **self.public()}

    def _watch_login(self, proc):
        out = ""
        try:
            out, _ = proc.communicate(timeout=660)
        except Exception:  # noqa: BLE001
            kill_process_tree(proc)
        rc = proc.returncode
        with self.lock:
            self.login_running = False
            self.login_proc = None
        log(f"login finished rc={rc} out={(out or '')[-200:]!r}")
        if rc == 0:
            with self.lock:
                self.logged_in = True
                self.checked_at = time.time()
                self.message = "已登录洛谷，可以开始运行了"
            try:
                self.check(refresh=True)
            except Exception:  # noqa: BLE001
                pass
        else:
            detail = ""
            for line in (out or "").splitlines():
                line = line.strip()
                if line.startswith("[Luogu]"):
                    detail = line[len("[Luogu]"):].strip()
            with self.lock:
                self.logged_in = False
                self.checked_at = time.time()
                if detail and ("浏览器" in detail or "browser" in detail.lower()
                               or "Executable" in detail):
                    self.message = f"无法打开登录浏览器：{detail[:160]}"
                else:
                    self.message = "登录未完成（浏览器窗口被关闭或超时），请重新点击「登录洛谷」"


LOGIN = LoginManager()


class Board:
    def __init__(self):
        self.lock = threading.RLock()
        self.rows = {}            # tid -> row dict
        self.order = []           # tids, in taskbook order
        self.running = None       # tid currently being worked on
        self.auto = True
        self.worker_alive = False
        self.current_proc = None  # active fetch_training.py / batch.py child
        self.stop_requested = False
        self.stopping = False
        self.auto_paused = False  # set after stop(): no auto-restart until explicit start
        self.state = self._load_state()
        self.progress = self._load_progress()  # tid -> {problem_id: {status: OJ_AC, ...}}
        self._hydrate_progress()

    # ---------- persistence ----------
    def _load_state(self):
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_state(self):
        try:
            tmp = STATE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
            tmp.replace(STATE)
        except Exception as exc:  # noqa: BLE001
            print("[state] 保存失败:", exc, flush=True)

    def _load_progress(self):
        try:
            data = json.loads(PROGRESS.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        tasks = data.get("tasks") if isinstance(data.get("tasks"), dict) else data
        cleaned = {}
        for tid, bucket in tasks.items():
            if not isinstance(bucket, dict):
                continue
            entries = {}
            for pid, info in bucket.items():
                if isinstance(info, dict):
                    entries[str(pid).strip().upper()] = dict(info)
            if entries:
                cleaned[str(tid)] = entries
        return cleaned

    def _save_progress(self):
        with self.lock:
            try:
                tmp = PROGRESS.with_suffix(".json.tmp")
                tmp.write_text(json.dumps({"version": 1, "tasks": self.progress},
                                          ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
                tmp.replace(PROGRESS)
            except Exception as exc:  # noqa: BLE001
                print("[progress] 保存失败:", exc, flush=True)

    def _hydrate_progress(self):
        """Seed completed (AC) problems from historical batch records once."""
        if not BATCH_RUNS.is_dir():
            return
        dirty = False
        with self.lock:
            for rec_path in BATCH_RUNS.glob("*/batch_record.json"):
                try:
                    rec = json.loads(rec_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                match = re.match(r"^(training|contest)_(\d+)(?:_|$)",
                                 str(rec.get("benchmark") or ""))
                if not match:
                    continue
                tid = (f"contest:{match.group(2)}" if match.group(1) == "contest"
                       else match.group(2))
                bucket = self.progress.setdefault(tid, {})
                for p in rec.get("problems") or []:
                    if not isinstance(p, dict):
                        continue
                    status = p.get("status") or p.get("final_status") or ""
                    pid = str(p.get("problem_id") or "").strip().upper()
                    if status != "OJ_AC" or not pid:
                        continue
                    history = p.get("oj_history") or []
                    record_id = ""
                    if history and isinstance(history[-1], dict):
                        record_id = str(history[-1].get("record_id") or "")
                    entry = bucket.get(pid)
                    if not entry or entry.get("status") != "OJ_AC":
                        bucket[pid] = {"status": "OJ_AC",
                                       "time": p.get("finished_at") or rec.get("finished_at") or "",
                                       "record_id": record_id}
                        dirty = True
                    elif record_id and not entry.get("record_id"):
                        entry["record_id"] = record_id
                        dirty = True
                if not bucket:
                    self.progress.pop(tid, None)
            if dirty:
                self._save_progress()

    def _mark_problem_ac(self, tid, problem_id, record_id=None, time_text=None, save=True,
                         source=None):
        pid = str(problem_id or "").strip().upper()
        if not pid:
            return False
        with self.lock:
            bucket = self.progress.setdefault(tid, {})
            entry = bucket.get(pid)
            changed = False
            if not entry or entry.get("status") != "OJ_AC":
                entry = {"status": "OJ_AC", "time": time_text or now_str(),
                         "record_id": str(record_id or "")}
                if source:
                    entry["source"] = source
                bucket[pid] = entry
                changed = True
            else:
                if record_id and not entry.get("record_id"):
                    entry["record_id"] = str(record_id)
                    changed = True
                if time_text and not entry.get("time"):
                    entry["time"] = time_text
                    changed = True
            if changed and save:
                self._save_progress()
            return changed

    def _completed_ids(self, tid):
        with self.lock:
            bucket = self.progress.get(tid) or {}
            return {pid for pid, info in bucket.items()
                    if isinstance(info, dict) and info.get("status") == "OJ_AC"}

    # ---------- taskbook parsing ----------
    def parse_book(self):
        try:
            text = BOOK.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return []
        out = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = URL_RE.search(line)
            if m:
                kind, source_id = m.group(1).lower(), m.group(2)
                tid = f"contest:{source_id}" if kind == "contest" else source_id
            else:
                bare = BARE_ID_RE.match(line)
                if not bare:
                    continue
                tid = bare.group(1)
            if tid not in out:
                out.append(tid)
        return out

    def _contest_state_needs_recheck(self, tid):
        """Old versions stored global AC of a contest problem as contest completion.

        Those entries carry source='luogu' in a contest bucket; they must be
        re-checked against contest-scoped submission records.
        """
        if not str(tid).startswith("contest:"):
            return False
        with self.lock:
            bucket = self.progress.get(tid) or {}
            return any(isinstance(info, dict) and info.get("source") == "luogu"
                       for info in bucket.values())

    # ---------- periodic scan ----------
    def scan(self):
        ids = self.parse_book()
        with self.lock:
            for tid in ids:
                if tid in self.rows:
                    continue
                st = self.state.get(tid) or {}
                kind, source_id = split_tid(tid)
                row = {
                    "tid": tid,
                    "kind": kind,
                    "source_id": source_id,
                    "name": st.get("name") or "",
                    "status": "pending",
                    "total": int(st.get("total") or 0),
                    "done": 0,
                    "ac": int(st.get("ac") or 0),
                    "failed": int(st.get("failed") or 0),
                    "detail": "",
                    "failures": [],
                    "started_at": "",
                    "finished_at": st.get("time") or "",
                }
                if st.get("status") == "DONE" and row["total"]:
                    if self._contest_state_needs_recheck(tid):
                        row.update(status="pending", ac=0, failed=0,
                                   detail="检测到旧版本误把其他题单的 AC 当成比赛完成，正在重新核对本场比赛提交记录…")
                        log(f"[{tid}] 旧比赛完成记录需要重新核对，已排队重新运行")
                    else:
                        row.update(status="done", done=row["total"],
                                   ac=row["ac"] or row["total"],
                                   failed=row["failed"],
                                   detail=st.get("detail") or "")
                self.rows[tid] = row
            for tid in list(self.rows):
                if tid not in ids and tid != self.running:
                    self.rows.pop(tid, None)
                    if tid in self.state:
                        self.state.pop(tid, None)
                        self._save_state()
            self.order = [t for t in ids if t in self.rows]

    # ---------- queue / worker ----------
    def maybe_autostart(self):
        with self.lock:
            if self.auto and not self.auto_paused and not self.worker_alive:
                pending = [t for t in self.order
                           if self.rows.get(t, {}).get("status") == "pending"]
                if pending:
                    self._spawn(pending)

    def start(self):
        with self.lock:
            if self.worker_alive:
                return False
            self.auto_paused = False
            self.stop_requested = False
            pending = [t for t in self.order
                       if self.rows.get(t, {}).get("status") in ("pending", "failed", "stopped")]
            if not pending:
                return False
            self._spawn(pending)
            return True

    def stop(self):
        """Abort the current run and its child processes; keep the queue paused."""
        with self.lock:
            if not self.worker_alive:
                return False
            if self.stopping:
                return True
            self.stop_requested = True
            self.stopping = True
            self.auto_paused = True
            proc = self.current_proc
            if self.running and self.running in self.rows:
                self.rows[self.running]["detail"] = "正在停止…"
        log(f"stop requested (pid={getattr(proc, 'pid', None)})")
        if proc is not None:
            threading.Thread(target=kill_process_tree, args=(proc,), daemon=True).start()
        return True

    def _track_proc(self, proc):
        with self.lock:
            self.current_proc = proc
            stop = self.stop_requested
        if stop:
            kill_process_tree(proc)

    def _untrack_proc(self, proc):
        with self.lock:
            if self.current_proc is proc:
                self.current_proc = None

    def _interruptible_sleep(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.stop_requested:
                return True
            time.sleep(0.1)
        return self.stop_requested

    def _spawn(self, pending):
        self.worker_alive = True
        threading.Thread(target=self._work, args=(pending,), daemon=True).start()

    def _work(self, pending):
        try:
            for tid in pending:
                with self.lock:
                    if self.stop_requested:
                        break
                    if tid not in self.rows or tid not in self.parse_book():
                        continue
                    self.running = tid
                    self.rows[tid].update(status="expanding", detail="正在展开题单…",
                                          started_at=now_str())
                try:
                    stopped = self._run_single(tid)
                    if stopped:
                        with self.lock:
                            row = self.rows.get(tid)
                            if row:
                                row.update(status="stopped", detail="已手动停止，可点开始重新运行",
                                           finished_at=now_str())
                        break
                except Exception as exc:  # noqa: BLE001
                    with self.lock:
                        row = self.rows.get(tid)
                        if row and self.stop_requested:
                            row.update(status="stopped", detail="已手动停止，可点开始重新运行",
                                       finished_at=now_str())
                        elif row:
                            row.update(status="failed", detail=f"异常: {exc}"[:200],
                                       finished_at=now_str())
                    if self.stop_requested:
                        break
                finally:
                    with self.lock:
                        self.running = None
        finally:
            with self.lock:
                self.worker_alive = False
                self.running = None
                self.current_proc = None
                self.stop_requested = False
                self.stopping = False

    def _update(self, tid, **kwargs):
        with self.lock:
            row = self.rows.get(tid)
            if row is not None:
                row.update(kwargs)

    def _find_benchmark(self, tid, before_mtime):
        kind, source_id = split_tid(tid)
        prefix = f"{'contest' if kind == 'contest' else 'training'}_{source_id}_"
        best = None
        for path in BENCH_DIR.glob(f"{prefix}*.json"):
            try:
                mt = path.stat().st_mtime
            except OSError:
                continue
            if mt >= before_mtime - 1:
                if best is None or mt > best[0]:
                    best = (mt, path)
        if best:
            return best[1]
        # fallback: any existing benchmark with this source id
        cands = list(BENCH_DIR.glob(f"{prefix}*.json"))
        if cands:
            return max(cands, key=lambda p: p.stat().st_mtime)
        return None

    def _run_single(self, tid):
        """Run one training/contest; returns True when interrupted by the stop button."""
        kind, source_id = split_tid(tid)
        label = "比赛" if kind == "contest" else "题单"
        # 1) expand the training/contest list with the logged-in browser (retry on transient errors)
        begin = time.time() - 2
        bench = None
        last_err = "题目列表展开失败"
        luogu_accepted = set()
        luogu_accepted_found = False
        for attempt in range(1, 4):
            if self.stop_requested:
                return True
            if attempt > 1:
                self._update(tid, status="expanding",
                             detail=f"展开失败，正在重试（第 {attempt}/3 次）…")
                if self._interruptible_sleep(2.0 * attempt):
                    return True
            fetch_arg = f"contest:{source_id}" if kind == "contest" else source_id
            proc = subprocess.Popen(
                [PY, "-u", str(ROOT / "fetch_training.py"), fetch_arg, "--browser",
                 "--no-fetch-problems", "--emit-accepted"],
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", env=CHILD_ENV,
                creationflags=HIDDEN_CREATIONFLAGS,
                **session_kwargs(),
            )
            self._track_proc(proc)
            while proc.poll() is None:
                if self.stop_requested:
                    kill_process_tree(proc)
                    break
                time.sleep(0.15)
            if self.stop_requested:
                kill_process_tree(proc)
                self._untrack_proc(proc)
                return True
            out, err = proc.communicate()
            self._untrack_proc(proc)
            rc = proc.returncode
            bench = self._find_benchmark(tid, begin)
            log(f"expand {tid} attempt {attempt}: rc={rc} bench={bench} "
                f"stdout={out[:300]!r} stderr={err[:300]!r}")
            if rc == 0 and bench is not None and bench.is_file():
                luogu_accepted, luogu_accepted_found = parse_accepted_marker(out)
                break
            lines = (err or out or "").strip().splitlines()
            last_err = lines[-1] if lines else f"{label}展开失败"
            bench = None
        if bench is None or not bench.is_file():
            if self.stop_requested:
                return True
            if "登录" in last_err or "LOGIN" in last_err.upper():
                LOGIN.mark_logged_out("洛谷账号未登录或登录已失效：请点击「登录洛谷」重新登录后再开始运行")
                self._update(tid, status="failed",
                             detail="未登录洛谷或登录已失效：请点击「登录洛谷」后重新开始",
                             finished_at=now_str())
            else:
                self._update(tid, status="failed", detail=last_err[:200], finished_at=now_str())
            return False
        data = json.loads(bench.read_text(encoding="utf-8"))
        problem_list = data.get("problems") or []
        problem_ids = [str(x.get("id") or "").strip().upper() for x in problem_list]
        total = len(problem_list)
        name = data.get("name") or f"{'contest' if kind == 'contest' else 'training'}_{source_id}"
        prefix = f"{'contest' if kind == 'contest' else 'training'}_{source_id}_"
        if name.startswith(prefix):
            name = name[len(prefix):]
        # Determine which problems are already completed.
        # - Training lists: account-wide accepted status (manual solves included).
        # - Contests: only AC submissions made inside this contest count, otherwise a
        #   problem already AC'd in another training list would never get submitted here.
        accepted_in_bench = {pid for pid in problem_ids if pid in luogu_accepted}
        extra_label = "本场比赛" if kind == "contest" else "洛谷账号"
        newly_detected = set()
        if kind == "contest":
            with self.lock:
                bucket = self.progress.setdefault(tid, {})
                dirty = False
                if luogu_accepted_found:
                    stale = [pid for pid, info in list(bucket.items())
                             if isinstance(info, dict) and info.get("status") == "OJ_AC"
                             and pid not in accepted_in_bench and info.get("source") == "luogu"]
                    for pid in stale:
                        bucket.pop(pid, None)
                        dirty = True
                    for pid in sorted(accepted_in_bench):
                        entry = bucket.get(pid)
                        if not entry or entry.get("status") != "OJ_AC":
                            bucket[pid] = {"status": "OJ_AC", "time": now_str(),
                                           "record_id": "", "source": "contest"}
                            newly_detected.add(pid)
                            dirty = True
                        elif entry.get("source") == "luogu":
                            entry["source"] = "contest"
                            dirty = True
                if dirty:
                    self._save_progress()
                if luogu_accepted_found:
                    completed_in_bench = accepted_in_bench
                else:
                    completed_ids = {pid for pid, info in bucket.items()
                                     if isinstance(info, dict) and info.get("status") == "OJ_AC"
                                     and info.get("source") != "luogu"}
                    completed_in_bench = {pid for pid in problem_ids if pid in completed_ids}
            if accepted_in_bench:
                suffix = f"（新识别 {len(newly_detected)} 题）" if newly_detected else ""
                log(f"[{tid}] 本场比赛内已通过 {len(accepted_in_bench)} 题{suffix}: "
                    f"{', '.join(sorted(accepted_in_bench))}")
        else:
            if accepted_in_bench:
                for pid in sorted(accepted_in_bench):
                    if self._mark_problem_ac(tid, pid, source="luogu", save=False):
                        newly_detected.add(pid)
                if newly_detected:
                    self._save_progress()
                log(f"[{tid}] 洛谷账号已通过 {len(accepted_in_bench)} 题"
                    + (f"（新识别 {len(newly_detected)} 题）" if newly_detected else "")
                    + f": {', '.join(sorted(accepted_in_bench))}")
            completed_ids = self._completed_ids(tid)
            completed_in_bench = {pid for pid in problem_ids if pid in completed_ids}
        if total == 0:
            self._update(tid, name=name, total=0, status="failed",
                         detail=f"{label}里没有题目", finished_at=now_str())
            return False
        if problem_ids and len(completed_in_bench) >= len(problem_ids):
            extra = (f"，含{extra_label}已通过 {len(accepted_in_bench)} 题"
                     if accepted_in_bench else "")
            detail = f"全部 {total} 题已完成（AC{extra}），无需重复作答"
            ts = now_str()
            self._update(tid, name=name, total=total, done=total, ac=total, failed=0,
                         failures=[], status="done", detail=detail, finished_at=ts)
            with self.lock:
                if tid in self.rows:
                    self.state[tid] = {
                        "status": "DONE", "name": self.rows[tid]["name"],
                        "total": total, "ac": total, "failed": 0,
                        "time": ts, "detail": detail,
                    }
                    self._save_state()
            log(f"[{tid}] {detail}")
            return False
        if completed_in_bench:
            first_order, first_pid = next(
                (i, pid) for i, pid in enumerate(problem_ids, 1) if pid not in completed_in_bench)
            extra = (f"，含{extra_label}已通过 {len(accepted_in_bench)} 题"
                     if accepted_in_bench else "")
            initial_detail = (f"检测到 {len(completed_in_bench)}/{total} 题已完成（AC{extra}），"
                              f"从第 {first_order} 题 {first_pid} 开始继续…")
            log(f"[{tid}] {initial_detail}")
        else:
            initial_detail = "正在解题并提交…"
        self._update(tid, name=name, total=total, done=len(completed_in_bench),
                     ac=len(completed_in_bench), failed=0, failures=[],
                     status="running", detail=initial_detail)
        if self.stop_requested:
            return True

        skip_file = None
        if completed_in_bench:
            try:
                BATCH_RUNS.mkdir(parents=True, exist_ok=True)
                skip_file = BATCH_RUNS / f".skip_ac_{source_id}_{os.getpid()}_{int(time.time() * 1000)}.json"
                skip_file.write_text(json.dumps(sorted(completed_in_bench), ensure_ascii=False),
                                     encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                log(f"[{tid}] 写入已完成题目列表失败，本次从头运行: {exc}")
                skip_file = None

        # 2) run batch.py, parse its stdout for live progress
        before_dirs = set()
        if BATCH_RUNS.is_dir():
            before_dirs = {p.name for p in BATCH_RUNS.iterdir() if p.is_dir()}
        command = [PY, "-u", str(ROOT / "batch.py"), str(bench), "--real-oj"]
        if skip_file is not None:
            command += ["--skip-ac", str(skip_file)]
        proc = subprocess.Popen(
            command,
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=CHILD_ENV,
            creationflags=HIDDEN_CREATIONFLAGS,
            **session_kwargs(),
        )
        self._track_proc(proc)
        idx = 0
        done = 0
        ac_live = len(completed_in_bench)
        skipped_ac = 0
        login_lost = False
        local_reasons = {}
        failure_map = {}

        def fail_text(order_idx, pid_text, status, reason=None, local=None):
            cn = describe_failure(status, reason, local or local_reasons.get(order_idx))
            return f"第 {order_idx} 题 {pid_text}：{cn}" if cn else f"第 {order_idx} 题 AC"

        def refresh_failures():
            ordered = [failure_map[key] for key in sorted(failure_map)]
            self._update(tid, failures=ordered[-8:])

        try:
            for line in proc.stdout:
                if self.stop_requested:
                    break
                line = line.rstrip("\r\n")
                m = PROG_RE.search(line)
                if m:
                    idx = int(m.group(1))
                    total_cur = int(m.group(2))
                    pid = m.group(3)
                    if "already completed" in line:
                        done = max(done, idx)
                        skipped_ac += 1
                        self._update(tid, total=total_cur, done=min(done, total),
                                     ac=min(ac_live, total_cur),
                                     detail=f"已完成 {ac_live}/{total_cur} 题（AC），已跳过第 {idx} 题 {pid}，继续未完成题目…")
                    else:
                        done = max(done, idx - 1)
                        self._update(tid, total=total_cur, done=min(done, total),
                                     ac=min(ac_live, total_cur),
                                     detail=f"正在做第 {idx}/{total_cur} 题 {pid}")
                    continue
                captcha_wait = CAPTCHA_WAIT_RE.search(line)
                submit_rate_limit = SUBMIT_RATE_LIMIT_RE.search(line)
                if submit_rate_limit:
                    seconds = int(submit_rate_limit.group(1))
                    self._update(tid, detail=f"提交过于频繁，已自动点“确定”，等待 {seconds // 60:02d}:{seconds % 60:02d} 后自动重新提交…")
                    continue
                submit_rate_wait = SUBMIT_RATE_WAIT_RE.search(line)
                if submit_rate_wait:
                    seconds = int(submit_rate_wait.group(1))
                    self._update(tid, detail=f"提交过于频繁，等待中：剩余 {seconds // 60:02d}:{seconds % 60:02d} 后自动重新提交…")
                    continue
                if "SUBMIT_RATE_RETRY" in line:
                    self._update(tid, detail="提交冷却等待结束，正在重新提交…")
                    continue
                if "CAPTCHA_RETRY" in line:
                    raw = line.split("CAPTCHA_RETRY", 1)[1].lstrip(":").strip()
                    suffix = f"（第 {raw} 次）" if raw.isdigit() else ""
                    self._update(tid, detail=f"验证码校验未通过，正在重新提交{suffix}…")
                    continue
                if "CAPTCHA_AI_START" in line:
                    self._update(tid, detail="验证码：正在进行自动识别…")
                    continue
                if "CAPTCHA_AI_TRY" in line:
                    raw = line.split("CAPTCHA_AI_TRY", 1)[1].lstrip(":").strip()
                    parts = raw.split("/")
                    suffix = ""
                    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                        suffix = f"（第 {parts[0]}/{parts[1]} 次）"
                    elif raw.isdigit():
                        suffix = f"（第 {raw} 次）"
                    self._update(tid, detail=f"验证码：正在进行自动识别{suffix}…")
                    continue
                if "CAPTCHA_AI_SOLVED" in line:
                    self._update(tid, detail="验证码已自动通过，继续提交…")
                    continue
                if "CAPTCHA_AI_FAILED" in line:
                    self._update(tid, detail="自动识别未通过，需要手动输入验证码…")
                    continue
                if ("CAPTCHA_MANUAL_REQUIRED" in line
                        or "LUOGU CAPTCHA REQUIRED" in line):
                    self._update(tid, detail="需要手动输入验证码：请在浏览器窗口中完成验证…")
                    continue
                if captcha_wait:
                    value = captcha_wait.group(1)
                    if value == "INF":
                        text = "需要手动输入验证码：请在浏览器窗口中完成验证（一直等待直到输完）"
                    else:
                        text = f"需要手动输入验证码：请在浏览器窗口中完成验证，剩余 {value} 秒"
                    self._update(tid, detail=text)
                    continue
                if "CAPTCHA_SOLVED" in line or "验证码已完成" in line:
                    self._update(tid, detail="验证码已通过，继续提交…")
                    continue
                if "CAPTCHA_TIMEOUT" in line and not line.lstrip().startswith("[Result]"):
                    failure_map[idx] = fail_text(idx, "当前题", "CAPTCHA_TIMEOUT", "LUOGU_CAPTCHA_TIMEOUT")
                    refresh_failures()
                    self._update(tid, detail=failure_map[idx])
                    log(f"[{tid}] {failure_map[idx]}")
                    continue
                if "[OJ] CAPTCHA_SKIPPED" in line or "CAPTCHA_SKIPPED" in line and line.startswith("[OJ]"):
                    failure_map[idx] = fail_text(idx, "当前题", "CAPTCHA_SKIPPED", "LUOGU_CAPTCHA_REQUIRED")
                    refresh_failures()
                    self._update(tid, detail=failure_map[idx])
                    log(f"[{tid}] {failure_map[idx]}")
                    continue
                if line.startswith("[OJ] FAILED:"):
                    detail_text = line.split(":", 1)[1].strip() or "提交失败"
                    failure_map[idx] = f"第 {idx} 题 提交失败：{detail_text[:100]}"
                    refresh_failures()
                    self._update(tid, detail=failure_map[idx])
                    continue
                if ("BATCH_PAUSED_LOGIN_REQUIRED" in line
                        or "LUOGU_LOGIN_REQUIRED" in line):
                    login_lost = True
                    self._update(tid, detail="洛谷登录已失效，正在中止…")
                    continue
                m_result = RESULT_RE.match(line.strip())
                if m_result:
                    token = m_result.group(1).strip()
                    if token.startswith("SAMPLE AC") or token.startswith("SAMPLE_AC"):
                        continue
                    m_fail = FAIL_WITH_REASON_RE.match(token)
                    if m_fail:
                        # Agent-local failure line: [Result] FAIL (REASON)
                        local_reason = m_fail.group(1)
                        local_reasons[idx] = local_reason
                        failure_map[idx] = fail_text(idx, "当前题", "FAILED", local_reason, local_reason)
                        refresh_failures()
                        done = max(done, idx)
                        self._update(tid, done=min(done, total), detail=failure_map[idx])
                        log(f"[{tid}] {failure_map[idx]}")
                        continue
                    parsed = re.match(r"^([A-Za-z0-9_]+)(?:\s*\((.+)\))?$", token)
                    if not parsed:
                        continue
                    status_token = parsed.group(1)
                    reason_token = parsed.group(2)
                    if status_token == "FAILED" and reason_token is None:
                        reason_token = local_reasons.get(idx)
                    if status_token not in STATUS_CN and status_token != "OJ_AC":
                        continue
                    done = max(done, idx)
                    if status_token == "OJ_AC":
                        ac_live += 1
                        self._mark_problem_ac(tid, pid)
                        failure_map.pop(idx, None)
                        refresh_failures()
                        self._update(tid, done=min(done, total), ac=min(ac_live, total),
                                     detail=f"第 {idx} 题 AC")
                        log(f"[{tid}] 第 {idx} 题 AC")
                    else:
                        failure_map[idx] = fail_text(idx, "当前题", status_token, reason_token)
                        refresh_failures()
                        self._update(tid, done=min(done, total), detail=failure_map[idx])
                        log(f"[{tid}] {failure_map[idx]}")
        finally:
            if self.stop_requested:
                kill_process_tree(proc)
            else:
                proc.wait()
            self._untrack_proc(proc)
            if skip_file is not None:
                try:
                    skip_file.unlink()
                except Exception:
                    pass
        if self.stop_requested:
            return True
        if login_lost:
            LOGIN.mark_logged_out("洛谷登录已失效：请点击「登录洛谷」重新登录后再开始运行")
            self._update(tid, status="failed",
                         detail="洛谷登录已失效：请点击「登录洛谷」重新登录后点开始运行",
                         finished_at=now_str())
            return False

        # 3) read the real result from the newest batch_record.json
        new_dirs = []
        if BATCH_RUNS.is_dir():
            new_dirs = [p for p in BATCH_RUNS.iterdir()
                        if p.is_dir() and p.name not in before_dirs]
        ac = failed = 0
        finished_total = total
        failures = []
        if new_dirs:
            batch_dir = max(new_dirs, key=lambda p: p.stat().st_mtime)
            rec_path = batch_dir / "batch_record.json"
            if rec_path.is_file():
                try:
                    rec = json.loads(rec_path.read_text(encoding="utf-8"))
                    probs = rec.get("problems") or []
                    finished_total = len(probs) or total
                    progress_dirty = False
                    for order_idx, p in enumerate(probs, 1):
                        st = p.get("status") or p.get("final_status") or ""
                        pid = p.get("problem_id") or p.get("id") or ""
                        if st == "OJ_AC":
                            ac += 1
                            history = p.get("oj_history") or []
                            record_id = ""
                            if history and isinstance(history[-1], dict):
                                record_id = history[-1].get("record_id") or ""
                            if self._mark_problem_ac(tid, pid, record_id=record_id,
                                                     time_text=p.get("finished_at"),
                                                     save=False):
                                progress_dirty = True
                        elif p.get("skipped"):
                            ac += 1
                        else:
                            failed += 1
                            cn = describe_failure(st, p.get("failure_reason"),
                                                  p.get("last_local_failure"))
                            failures.append(f"第 {order_idx} 题 {pid}：{cn}")
                    if progress_dirty:
                        self._save_progress()
                except Exception:  # noqa: BLE001
                    pass
        if ac + failed == 0:
            # fall back to parsed stdout
            failures = [failure_map[key] for key in sorted(failure_map)]
            failed = max(len(failures), total - done)
            ac = max(0, total - failed)
            finished_total = total
        status = "done" if failed == 0 else "partial"
        if failures:
            detail = f"AC {ac}/{finished_total}，未通过 {failed}：" + "；".join(failures[:3])
            if len(failures) > 3:
                detail += f" 等 {len(failures)} 题"
            for item in failures:
                log(f"[{tid}] {item}")
        else:
            detail = f"AC {ac}/{finished_total}" + (f"，未通过 {failed}" if failed else "")
        ts = now_str()
        self._update(tid, done=finished_total, total=finished_total, ac=ac, failed=failed,
                     status=status, detail=detail[:400], failures=failures[-8:],
                     finished_at=ts)
        with self.lock:
            if tid in self.rows:  # only remember if the link is still in the taskbook
                self.state[tid] = {
                    "status": "DONE" if failed == 0 else "PARTIAL",
                    "name": self.rows[tid]["name"],
                    "total": finished_total, "ac": ac, "failed": failed,
                    "time": ts, "detail": detail[:400],
                }
                self._save_state()
        return False

    # ---------- snapshot for UI ----------
    def snapshot(self):
        with self.lock:
            rows = []
            for tid in self.order:
                row = self.rows.get(tid)
                if row:
                    rows.append(dict(row))
            return {
                "rows": rows,
                "running": self.running,
                "auto": self.auto,
                "busy": self.worker_alive,
                "stopping": self.stopping,
                "paused": self.auto_paused,
                "book": str(BOOK),
                "time": now_str(),
                "login": LOGIN.public(),
            }


BOARD = Board()

PAGE_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>洛谷团队作业 · 任务本进度面板</title>
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Microsoft YaHei", "Segoe UI", system-ui, sans-serif;
         background: #f2f5f9; color: #1f2937; }
  header { position: sticky; top: 0; z-index: 2; display: flex; align-items: center;
           justify-content: space-between; gap: 16px; flex-wrap: wrap;
           padding: 16px 24px; background: #ffffff; border-bottom: 1px solid #e5e7eb; }
  .title { font-size: 18px; font-weight: 700; letter-spacing: .5px; }
  .title small { font-weight: 400; color: #6b7280; font-size: 12px; margin-left: 8px; }
  .actions { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
  .actions label { font-size: 13px; color: #374151; user-select: none; cursor: pointer; }
  button.primary, button.danger { border: 0; border-radius: 8px; padding: 9px 18px; cursor: pointer;
                   font-size: 14px; font-weight: 600; color: #fff; }
  button.primary { background: #2563eb; box-shadow: 0 1px 2px rgba(37,99,235,.35); }
  button.primary:hover:not(:disabled) { background: #1d4ed8; }
  button.danger { background: #dc2626; box-shadow: 0 1px 2px rgba(220,38,38,.35); }
  button.danger:hover:not(:disabled) { background: #b91c1c; }
  button.primary:disabled, button.danger:disabled { background: #9ca3af; cursor: default;
                                                     box-shadow: none; }
  kbd { margin-left: 4px; padding: 1px 6px; border-radius: 4px; font-size: 11px;
        background: rgba(255,255,255,.22); border: 1px solid rgba(255,255,255,.45); }
  #hint { margin: 14px 24px 0; padding: 10px 14px; border-radius: 8px; font-size: 13px;
          color: #4b5563; background: #e8f0fe; border: 1px solid #c7d7fb; }
  #hint code { font-family: Consolas, monospace; background: rgba(37,99,235,.08);
               padding: 1px 5px; border-radius: 4px; color: #1e40af; }
  main { padding: 16px 24px 32px; display: flex; flex-direction: column; gap: 10px; }
  .empty { padding: 36px 16px; text-align: center; color: #6b7280; font-size: 14px;
           background: #fff; border: 1px dashed #cbd5e1; border-radius: 10px; }
  .row { display: grid; grid-template-columns: minmax(200px, 320px) 1fr 64px 84px;
         align-items: center; gap: 14px; padding: 12px 16px; background: #fff;
         border: 1px solid #e5e7eb; border-radius: 10px;
         box-shadow: 0 1px 2px rgba(15,23,42,.04); }
  .row.running { border-color: #93c5fd; }
  .row.done { border-color: #86efac; background: #f7fef9; }
  .row.partial { border-color: #fcd34d; }
  .row.failed { border-color: #fca5a5; background: #fff7f7; }
  .row.stopped { border-color: #cbd5e1; }
  .meta { min-width: 0; display: flex; align-items: center; gap: 8px; }
  .tid { flex: none; font-family: Consolas, monospace; font-size: 12px; font-weight: 700;
         color: #1e40af; background: #e8f0fe; border-radius: 5px; padding: 2px 7px; }
  .name { font-size: 14px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .barwrap { height: 14px; border-radius: 999px; background: #e5e7eb; overflow: hidden; }
  .bar { height: 100%; width: 0; border-radius: 999px; transition: width .45s ease;
         background: #94a3b8; }
  .bar.running { background: linear-gradient(90deg, #3b82f6, #60a5fa); }
  .bar.running.shimmer { background-image: linear-gradient(90deg, #3b82f6 0%, #93c5fd 40%, #3b82f6 80%);
         background-size: 200% 100%; animation: slide 1.2s linear infinite; }
  .bar.done { background: linear-gradient(90deg, #16a34a, #4ade80); }
  .bar.partial { background: linear-gradient(90deg, #d97706, #fbbf24); }
  .bar.failed { background: #ef4444; }
  .bar.stopped { background: #64748b; }
  @keyframes slide { from { background-position: 200% 0; } to { background-position: 0 0; } }
  .num { font-family: Consolas, monospace; font-size: 13px; color: #374151; text-align: right; }
  .badge { text-align: center; font-size: 12px; font-weight: 600; border-radius: 999px;
           padding: 4px 0; color: #475569; background: #e2e8f0; }
  .badge.running { color: #1d4ed8; background: #dbeafe; }
  .badge.done { color: #15803d; background: #dcfce7; }
  .badge.partial { color: #b45309; background: #fef3c7; }
  .badge.failed { color: #b91c1c; background: #fee2e2; }
  .badge.stopped { color: #475569; background: #e2e8f0; }
  .detail { grid-column: 1 / -1; margin-top: -2px; font-size: 12px; color: #6b7280;
            white-space: normal; line-height: 1.55; }
</style>
</head>
<body>
<header>
  <div class="title">洛谷团队作业 · 任务本进度面板 <small id="clock"></small></div>
  <div class="actions">
    <label><input type="checkbox" id="auto" checked> 粘贴后自动开始</label>
    <button class="primary" id="start" onclick="startNow()">▶ 开始运行 <kbd>F8</kbd></button>
    <button class="danger" id="stop" onclick="stopNow()">⏹ 停止 <kbd>F9</kbd></button>
  </div>
</header>
<div id="hint">把题单链接或比赛链接粘贴到 <code>LocalJudgeAgent\\taskbook.txt</code> 并保存，进度条会自动出现在下方。
删掉记事本里的链接，对应的进度条也会消失。运行中点 <b>停止</b> 或按 <b>F9</b> 会立即中止当前题目并暂停队列，再点开始可重新运行。</div>
<main id="rows"></main>
<script>
const rowsEl = document.getElementById('rows');
const autoEl = document.getElementById('auto');
const startBtn = document.getElementById('start');
const stopBtn = document.getElementById('stop');
const clockEl = document.getElementById('clock');
let board = { rows: [], running: null, auto: true, busy: false, stopping: false };

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

const STATUS_TEXT = {
  pending: '待运行', expanding: '展开题单', running: '运行中',
  done: '完成', partial: '部分完成', failed: '失败', stopped: '已停止'
};
const STATUS_CSS = {
  pending: 'pending', expanding: 'running', running: 'running',
  done: 'done', partial: 'partial', failed: 'failed', stopped: 'stopped'
};

function render() {
  clockEl.textContent = board.time || '';
  if (!document.activeElement || document.activeElement !== autoEl) {
    autoEl.checked = !!board.auto;
  }
  startBtn.disabled = !!board.busy;
  startBtn.textContent = board.busy ? '运行中…' : '▶ 开始运行';
  if (!board.busy) {
    const k = document.createElement('kbd'); k.textContent = 'F8'; startBtn.appendChild(k);
  }
  stopBtn.disabled = !board.busy || !!board.stopping;
  stopBtn.textContent = board.stopping ? '停止中…' : '⏹ 停止';
  if (board.busy && !board.stopping) {
    const k = document.createElement('kbd'); k.textContent = 'F9'; stopBtn.appendChild(k);
  }
  const rows = board.rows || [];
  if (!rows.length) {
    rowsEl.innerHTML = '<div class="empty">任务本里还没有题单/比赛链接。把链接贴进 taskbook.txt 并保存，这里就会出现进度条。</div>';
    return;
  }
  rowsEl.innerHTML = rows.map(r => {
    const total = r.total || 0;
    const done = Math.min(r.done || 0, total || 1e9);
    let pct = total ? Math.round(done / total * 100) : (r.status === 'expanding' ? 10 : 0);
    if (r.status === 'running' || r.status === 'expanding') {
      pct = Math.max(pct, 4);
    }
    if (r.status === 'done') pct = 100;
    const css = STATUS_CSS[r.status] || 'pending';
    const label = STATUS_TEXT[r.status] || '待运行';
    const cnt = total ? done + '/' + total : (r.status === 'expanding' ? '…' : '0');
    const name = r.name || ((r.kind === 'contest' ? '比赛 ' : '题单编号 ') + (r.source_id || r.tid));
    const detail = r.detail ? '<div class="detail">' + esc(r.detail) + '</div>' : '';
    const shimmer = (r.status === 'running' || r.status === 'expanding') ? ' shimmer' : '';
    return '<div class="row ' + css + '">' +
      '<div class="meta"><span class="tid">' + esc(r.source_id || r.tid) + '</span>' +
      '<span class="name" title="' + esc(name) + '">' + esc(name) + '</span></div>' +
      '<div class="barwrap"><div class="bar ' + css + shimmer + '" style="width:' + pct + '%"></div></div>' +
      '<div class="num">' + cnt + '</div>' +
      '<div class="badge ' + css + '">' + label + '</div>' + detail + '</div>';
  }).join('');
}

async function refresh() {
  try {
    const res = await fetch('/api/board', { cache: 'no-store' });
    board = await res.json();
    render();
  } catch (e) { /* server down; keep last view */ }
}

async function startNow() {
  try {
    await fetch('/api/start', { method: 'POST' });
    refresh();
  } catch (e) {}
}

async function stopNow() {
  try {
    await fetch('/api/stop', { method: 'POST' });
    refresh();
  } catch (e) {}
}

autoEl.addEventListener('change', async () => {
  try {
    await fetch('/api/auto', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ on: autoEl.checked })
    });
    refresh();
  } catch (e) {}
});

window.addEventListener('keydown', e => {
  if (e.key === 'F8') { e.preventDefault(); startNow(); }
  if (e.key === 'F9') { e.preventDefault(); stopNow(); }
  if (e.key === 'Enter' && e.ctrlKey) { e.preventDefault(); startNow(); }
});

refresh();
setInterval(refresh, 700);
</script>
</body>
</html>
"""


def _book_for(module):
    """Return the taskbook file for a module (luogu default, chiguan separate)."""
    return CHIGUAN_BOOK if str(module or "").strip().lower() == "chiguan" else BOOK


def _read_config():
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_config(data):
    tmp = CONFIG_FILE.with_name(".config.json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, CONFIG_FILE)


def _mask_key(key):
    key = str(key or "").strip()
    if not key:
        return ""
    if len(key) <= 12:
        return "•" * len(key)
    return key[:6] + "…" + key[-4:]


def _public_config():
    cfg = creds_mod.normalize_config(_read_config())
    out = creds_mod.public_config(cfg)
    out["captcha_wait"] = normalize_captcha_wait(cfg.get("captcha_wait", DEFAULT_CAPTCHA_WAIT))
    out["captcha_auto"] = bool(cfg.get("captcha_auto"))
    out["chiguan_pace"] = str(cfg.get("chiguan_pace") or "standard")
    out["chiguan_fill_only"] = bool(cfg.get("chiguan_fill_only"))
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # silence default access logs
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in ("/", "/index.html"):
            self._send(200, PAGE_TEMPLATE, "text/html; charset=utf-8")
        elif path == "/api/board":
            BOARD.scan()
            if LOGIN.logged_in is None:
                LOGIN.check_async()
            self._send(200, json.dumps(BOARD.snapshot(), ensure_ascii=False))
        elif path == "/api/luogu":
            info = LOGIN.public()
            if "refresh=1" in query or LOGIN.logged_in is None:
                info = LOGIN.check(refresh=("refresh=1" in query))
            self._send(200, json.dumps({"ok": True, **info}, ensure_ascii=False))
        elif path == "/api/config":
            self._send(200, json.dumps(_public_config(), ensure_ascii=False))
        elif path == "/api/chiguan/board":
            self._send(200, json.dumps(CHIGUAN.snapshot(), ensure_ascii=False))
        elif path == "/api/chiguan/preview":
            qs = urllib.parse.parse_qs(query or "")
            raw = (qs.get("url") or [""])[0]
            try:
                link = chiguan_mod.parse_link(raw)
                resolved = chiguan_mod.resolve_link(link)
                if link["kind"] == "book":
                    entries = resolved["entries"]
                    body = {
                        "ok": True, "kind": "book", "title": resolved["title"],
                        "entries": len(entries),
                        "tasks": sum(len(e["tasks"]) for e in entries),
                        "unit": "section",
                    }
                else:
                    entry = resolved["entry"]
                    body = {
                        "ok": True, "kind": "section", "title": entry["section"],
                        "unit": entry["unit"], "part": entry["part"],
                        "entries": 1, "tasks": len(entry["tasks"]),
                        "task_names": [t["name"] for t in entry["tasks"]],
                        "unit": "question",
                    }
            except Exception as exc:  # noqa: BLE001
                body = {"ok": False, "error": str(exc)}
            self._send(200, json.dumps(body, ensure_ascii=False))
        elif path == "/api/links":
            module = "chiguan" if "module=chiguan" in query else "luogu"
            book = _book_for(module)
            try:
                text = book.read_text(encoding="utf-8", errors="replace")
            except Exception:
                text = ""
            self._send(200, json.dumps({"ok": True, "module": module, "text": text},
                                       ensure_ascii=False))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            payload = {}
        if path == "/api/start":
            BOARD.scan()
            info = LOGIN.public()
            if info["login_running"]:
                self._send(200, json.dumps({
                    "ok": False, "started": False,
                    "error": "正在登录洛谷，请先在弹出的浏览器窗口中完成登录",
                    "state": BOARD.snapshot()}, ensure_ascii=False))
                return
            if info["logged_in"] is False:
                self._send(200, json.dumps({
                    "ok": False, "started": False,
                    "error": "洛谷账号未登录或登录已失效，请先点击「登录洛谷」完成登录",
                    "state": BOARD.snapshot()}, ensure_ascii=False))
                return
            started = BOARD.start()
            self._send(200, json.dumps({"ok": True, "started": bool(started),
                                        "state": BOARD.snapshot()}, ensure_ascii=False))
        elif path == "/api/luogu/login":
            result = LOGIN.start_login()
            result["state"] = BOARD.snapshot()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/stop":
            stopped = BOARD.stop()
            self._send(200, json.dumps({"ok": True, "stopping": bool(stopped),
                                        "state": BOARD.snapshot()}, ensure_ascii=False))
        elif path == "/api/auto":
            with BOARD.lock:
                BOARD.auto = bool(payload.get("on", True))
            self._send(200, json.dumps({"ok": True, "auto": BOARD.auto}))
        elif path == "/api/links":
            text = payload.get("text")
            if text is None:
                self._send(400, json.dumps({"ok": False, "error": "缺少 text"}, ensure_ascii=False))
                return
            module = str(payload.get("module") or "luogu").strip().lower()
            book = _book_for(module)
            try:
                tmp = book.with_name("." + book.name + ".tmp")
                tmp.write_text(str(text), encoding="utf-8")
                os.replace(tmp, book)
                if module != "chiguan":
                    BOARD.scan()
            except Exception as exc:  # noqa: BLE001
                self._send(500, json.dumps({"ok": False, "error": f"保存链接失败: {exc}"},
                                           ensure_ascii=False))
                return
            body = {"ok": True, "module": module}
            if module != "chiguan":
                body["state"] = BOARD.snapshot()
            self._send(200, json.dumps(body, ensure_ascii=False))
        elif path == "/api/chiguan/start":
            cfg = _read_config()
            links_text = payload.get("text")
            if links_text is None:
                links_text = CHIGUAN_BOOK.read_text(encoding="utf-8", errors="replace") if CHIGUAN_BOOK.exists() else ""
            else:
                try:
                    tmp = CHIGUAN_BOOK.with_name("." + CHIGUAN_BOOK.name + ".tmp")
                    tmp.write_text(str(links_text), encoding="utf-8")
                    os.replace(tmp, CHIGUAN_BOOK)
                except Exception as exc:  # noqa: BLE001
                    self._send(500, json.dumps({"ok": False, "error": f"保存链接失败: {exc}"}, ensure_ascii=False))
                    return
            result = CHIGUAN.start(links_text, cfg)
            result["state"] = CHIGUAN.snapshot()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/chiguan/stop":
            result = CHIGUAN.stop()
            result["state"] = CHIGUAN.snapshot()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/chiguan/login":
            result = CHIGUAN.start_login()
            result["state"] = CHIGUAN.snapshot()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/chiguan/check_login":
            result = CHIGUAN.check_login()
            result["state"] = CHIGUAN.snapshot()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/config":
            cfg = creds_mod.normalize_config(_read_config())
            if isinstance(payload.get("credentials"), list):
                cfg = creds_mod.apply_credentials(cfg, payload.get("credentials"))
            valid_ids = {c["id"] for c in cfg.get("credentials", [])}
            for slot in creds_mod.SLOTS:
                field = creds_mod.SLOT_CRED_FIELD[slot]
                if field in payload:
                    cid = str(payload.get(field) or "").strip()
                    cfg[field] = cid if cid in valid_ids else ""
            for slot in creds_mod.SLOTS:
                field = creds_mod.SLOT_MODEL_FIELD[slot]
                if field in payload:
                    val = str(payload.get(field) or "").strip()
                    if val:
                        cfg[field] = val
                        creds_mod.record_model_history(cfg, slot, val)
            if "captcha_wait" in payload:
                cfg["captcha_wait"] = normalize_captcha_wait(payload.get("captcha_wait"))
            if "chiguan_pace" in payload:
                pace = str(payload.get("chiguan_pace") or "standard").strip().lower()
                cfg["chiguan_pace"] = pace if pace in {"slow", "standard", "fast", "instant"} else "standard"
            if "chiguan_fill_only" in payload:
                raw_fo = payload.get("chiguan_fill_only")
                if isinstance(raw_fo, str):
                    cfg["chiguan_fill_only"] = raw_fo.strip().lower() in {"1", "true", "yes", "on"}
                else:
                    cfg["chiguan_fill_only"] = bool(raw_fo)
            if "captcha_auto" in payload:
                raw_auto = payload.get("captcha_auto")
                if isinstance(raw_auto, str):
                    enabled = raw_auto.strip().lower() in {"1", "true", "yes", "on"}
                else:
                    enabled = bool(raw_auto)
                if enabled:
                    if not creds_mod.slot_ready(cfg, "luogu_vision"):
                        self._send(400, json.dumps({
                            "ok": False,
                            "error": "自动验证码需要视觉 API：请先在全局设置添加接口，并为洛谷视觉模型绑定可用的接口与模型"
                        }, ensure_ascii=False))
                        return
                cfg["captcha_auto"] = enabled
            creds_mod.sync_legacy_fields(cfg)
            try:
                _write_config(cfg)
            except Exception as exc:  # noqa: BLE001
                self._send(500, json.dumps({"ok": False, "error": f"保存失败: {exc}"},
                                           ensure_ascii=False))
                return
            self._send(200, json.dumps(_public_config(), ensure_ascii=False))
        else:
            self._send(404, json.dumps({"error": "not found"}))


def find_free_port(preferred=8765, tries=30):
    for port in range(preferred, preferred + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def watcher_loop(stop_event, interval=0.6):
    while not stop_event.is_set():
        try:
            BOARD.scan()
            BOARD.maybe_autostart()
        except Exception as exc:  # noqa: BLE001
            print("[watch] 扫描异常:", exc, flush=True)
        stop_event.wait(interval)


def existing_panel():
    """Return the port of an already-running task panel, if any."""
    for port in range(8765, 8795):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/board", timeout=0.4) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if isinstance(data, dict) and "rows" in data and "book" in data:
                return port
        except Exception:
            continue
    return None


def main():
    old = existing_panel()
    if old:
        url = f"http://127.0.0.1:{old}/"
        print(f"任务本面板已经在运行：{url}（不会重复启动）", flush=True)
        try:
            webbrowser.open(url)
        except Exception:
            pass
        return
    port = find_free_port()
    url = f"http://127.0.0.1:{port}/"
    stop_event = threading.Event()
    threading.Thread(target=watcher_loop, args=(stop_event,), daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("=" * 64)
    print("洛谷团队作业 · 任务本进度面板 已启动")
    print(f"面板地址: {url}")
    print(f"任务本:   {BOOK}")
    print("使用: 把题单链接粘贴到 taskbook.txt 保存；面板里按 F8 或点“开始运行”。")
    print("关闭本窗口或按 Ctrl+C 停止。")
    print("=" * 64, flush=True)
    threading.Thread(target=lambda: (time.sleep(0.8), webbrowser.open(url)),
                     daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()
        print("\n已停止任务本面板。")


if __name__ == "__main__":
    main()
