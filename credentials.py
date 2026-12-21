#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多接口（多 API Key）配置管理。

v2 起，软件不再只保存一个全局 API Key，而是维护一个“接口”列表：
每条接口 = 名称 + 服务商 + 接口地址 + API Key。各模块的模型槽位
（洛谷文本 / 洛谷视觉 / 池馆文本 / 池馆音频）各自绑定一条接口。

为了不破坏 v1 的洛谷逻辑（luogu_main.py 仍直接读 config.json 里的
api_key / api_base / vision_api_key / vision_api_base），每次写入配置后
都会调用 sync_legacy_fields() 把这些旧字段镜像为当前绑定的接口。
"""

import re
import secrets
from urllib.parse import urlparse

DEFAULT_API_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_VISION_API_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_VISION_MODEL = "qwen3.8-omni-flash"

PROVIDERS = {
    "dashscope": {
        "name": "阿里云百炼（DashScope）",
        "base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    },
    "deepseek": {
        "name": "DeepSeek 官方",
        "base": "https://api.deepseek.com/v1",
    },
    "siliconflow": {
        "name": "硅基流动 SiliconFlow",
        "base": "https://api.siliconflow.cn/v1",
    },
    "custom": {"name": "自定义接口", "base": ""},
}

SLOTS = (
    "luogu_text",
    "luogu_vision",
    "chiguan_text",
    "chiguan_audio",
)
SLOT_CRED_FIELD = {slot: f"{slot}_credential" for slot in SLOTS}
SLOT_MODEL_FIELD = {
    "luogu_text": "model",
    "luogu_vision": "vision_model",
    "chiguan_text": "chiguan_text_model",
    "chiguan_audio": "chiguan_audio_model",
}
SLOT_DEFAULT_MODEL = {
    "luogu_text": DEFAULT_MODEL,
    "luogu_vision": DEFAULT_VISION_MODEL,
    "chiguan_text": DEFAULT_MODEL,
    "chiguan_audio": "",
}


MODEL_HISTORY_LIMIT = 12


def _clean_history(raw):
    """把 model_history 统一成 {slot: [模型名, ...]}（去重、去掉空值、限长）。"""
    hist = {}
    src = raw if isinstance(raw, dict) else {}
    for slot in SLOTS:
        items = []
        lst = src.get(slot)
        if isinstance(lst, list):
            for m in lst:
                m = str(m or "").strip()
                if m and m not in items:
                    items.append(m)
        hist[slot] = items[:MODEL_HISTORY_LIMIT]
    return hist


def record_model_history(cfg, slot, model):
    """保存模型时记住它：最近保存的排最前，重复的只保留一条。"""
    if slot not in SLOTS:
        return
    model = str(model or "").strip()
    hist = _clean_history(cfg.get("model_history"))
    if model:
        hist[slot] = ([model] + [m for m in hist[slot] if m != model])[:MODEL_HISTORY_LIMIT]
    cfg["model_history"] = hist


def infer_provider(base):
    normalized = str(base or "").strip().rstrip("/")
    for pid, info in PROVIDERS.items():
        if pid != "custom" and info["base"] == normalized:
            return pid
    return "custom"


def normalize_base(base, provider=""):
    base = str(base or "").strip().rstrip("/")
    if not base and provider in PROVIDERS:
        base = PROVIDERS[provider]["base"]
    return base


def _new_id(used):
    while True:
        cid = "cred-" + secrets.token_hex(4)
        if cid not in used:
            return cid


def _clean_credential(item, used_ids, index):
    if not isinstance(item, dict):
        return None
    cid = str(item.get("id") or "").strip()
    if not cid or cid in used_ids:
        cid = _new_id(used_ids)
    base_url = str(item.get("base_url") or item.get("api_base") or "").strip().rstrip("/")
    provider = str(item.get("provider") or "").strip() or infer_provider(base_url)
    if provider not in PROVIDERS:
        provider = "custom"
    if not base_url:
        base_url = PROVIDERS.get(provider, {}).get("base", "")
    name = str(item.get("name") or "").strip() or f"接口 {index + 1}"
    api_key = str(item.get("api_key") or "").strip()
    used_ids.add(cid)
    return {
        "id": cid,
        "name": name,
        "provider": provider,
        "base_url": base_url,
        "api_key": api_key,
    }


def next_credential_name(cfg):
    """给新增接口起一个不重复的默认名字。"""
    existing = {c.get("name") for c in _credentials_raw(cfg)}
    provider = "dashscope"
    base_name = PROVIDERS[provider]["name"].split("（")[0]
    if base_name not in existing:
        return base_name
    i = 2
    while f"{base_name} {i}" in existing:
        i += 1
    return f"{base_name} {i}"


def _credentials_raw(cfg):
    return cfg.get("credentials") if isinstance(cfg.get("credentials"), list) else []


def normalize_config(cfg):
    """确保 cfg 具备新版 credentials 结构；旧配置自动迁移（原地修改并返回）。"""
    if not isinstance(cfg, dict):
        cfg = {}
    raw = _credentials_raw(cfg)
    used = set()
    creds = []
    for idx, item in enumerate(raw):
        cleaned = _clean_credential(item, used, idx)
        if cleaned:
            creds.append(cleaned)

    legacy_key = str(cfg.get("api_key") or "").strip()
    legacy_base = str(cfg.get("api_base") or "").strip()
    legacy_provider = str(cfg.get("provider") or "").strip()

    if not creds and legacy_key:
        cred = _clean_credential({
            "id": "default",
            "name": "默认接口",
            "provider": legacy_provider or infer_provider(legacy_base),
            "base_url": legacy_base or DEFAULT_API_BASE,
            "api_key": legacy_key,
        }, used, 0)
        creds.append(cred)

    # 旧版独立视觉 Key：迁移为一条独立接口
    legacy_vision_key = str(cfg.get("vision_api_key") or "").strip()
    legacy_vision_base = str(cfg.get("vision_api_base") or "").strip()
    vision_legacy_id = ""
    if legacy_vision_key:
        existing = next((c for c in creds if c["api_key"] == legacy_vision_key
                         and c["base_url"] == (legacy_vision_base or DEFAULT_VISION_API_BASE)), None)
        if existing:
            vision_legacy_id = existing["id"]
        else:
            cred = _clean_credential({
                "id": "vision-legacy",
                "name": "视觉接口",
                "provider": infer_provider(legacy_vision_base or DEFAULT_VISION_API_BASE),
                "base_url": legacy_vision_base or DEFAULT_VISION_API_BASE,
                "api_key": legacy_vision_key,
            }, used, len(creds))
            creds.append(cred)
            vision_legacy_id = cred["id"]

    # 首次迁移时给各槽位补默认绑定
    default_id = creds[0]["id"] if creds else ""
    if "credentials" not in cfg and creds:
        cfg["luogu_text_credential"] = default_id
        cfg["luogu_vision_credential"] = vision_legacy_id or default_id
        cfg["chiguan_text_credential"] = default_id
        cfg["chiguan_audio_credential"] = default_id
    elif creds:
        # 已迁移配置：补缺失/失效的绑定
        cfg.setdefault("luogu_text_credential", default_id)
        cfg.setdefault("luogu_vision_credential", cfg.get("luogu_text_credential") or default_id)
        cfg.setdefault("chiguan_text_credential", cfg.get("luogu_text_credential") or default_id)
        cfg.setdefault("chiguan_audio_credential", cfg.get("luogu_text_credential") or default_id)

    valid_ids = {c["id"] for c in creds}
    for slot in SLOTS:
        field = SLOT_CRED_FIELD[slot]
        cid = str(cfg.get(field) or "").strip()
        if cid not in valid_ids:
            cid = default_id if slot != "luogu_vision" else (cfg.get("luogu_text_credential") or default_id)
        if cid not in valid_ids:
            cid = ""
        cfg[field] = cid

    cfg["credentials"] = creds
    for slot in SLOTS:
        mfield = SLOT_MODEL_FIELD[slot]
        if not str(cfg.get(mfield) or "").strip():
            cfg[mfield] = SLOT_DEFAULT_MODEL[slot]
    if not str(cfg.get("api_base") or "").strip():
        cfg["api_base"] = DEFAULT_API_BASE
    cfg["model_history"] = _clean_history(cfg.get("model_history"))
    return cfg


def get_credential(cfg, credential_id):
    creds = _credentials_raw(cfg)
    for c in creds:
        if str(c.get("id")) == str(credential_id):
            return c
    return creds[0] if creds else None


def credential_for_slot(cfg, slot):
    """返回某个模型槽位最终生效的接口（含 api_key/base_url）。"""
    cfg = normalize_config(cfg)
    cid = cfg.get(SLOT_CRED_FIELD[slot]) or ""
    cred = get_credential(cfg, cid)
    if cred:
        return cred
    # 槽位没绑定：回退到第一条有 Key 的接口
    for c in _credentials_raw(cfg):
        if c.get("api_key"):
            return c
    return None


def slot_ready(cfg, slot):
    cred = credential_for_slot(cfg, slot)
    model = str(cfg.get(SLOT_MODEL_FIELD[slot]) or "").strip()
    return bool(cred and cred.get("api_key") and cred.get("base_url") and model)


def resolve_slot(cfg, slot):
    """返回 (credential, model)；无可用接口时 credential 为 None。"""
    cfg = normalize_config(cfg)
    cred = credential_for_slot(cfg, slot)
    model = str(cfg.get(SLOT_MODEL_FIELD[slot]) or "").strip()
    return cred, model


def apply_credentials(cfg, incoming):
    """按 UI 提交的列表更新 credentials。

    incoming 中已存在的 id：更新名称/服务商/地址；api_key 留空表示保持原 Key。
    新条目：必须有 api_key。列表里缺失的旧条目视为删除。
    """
    cfg = normalize_config(cfg)
    old_by_id = {c["id"]: c for c in _credentials_raw(cfg)}
    used = set()
    result = []
    for idx, item in enumerate(incoming or []):
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        old = old_by_id.get(cid)
        api_key = str(item.get("api_key") or "").strip()
        if not api_key and old:
            api_key = old.get("api_key") or ""
        if not api_key:
            continue  # 新接口没填 Key，忽略；旧接口 Key 被清空也不会丢
        provider = str(item.get("provider") or "").strip()
        if provider not in PROVIDERS:
            provider = infer_provider(item.get("base_url"))
        base_url = normalize_base(item.get("base_url"), provider)
        if not base_url:
            continue
        if not cid or cid in used:
            cid = _new_id(used)
        used.add(cid)
        name = str(item.get("name") or "").strip() or (old or {}).get("name") or f"接口 {idx + 1}"
        result.append({
            "id": cid,
            "name": name,
            "provider": provider,
            "base_url": base_url,
            "api_key": api_key,
        })
    cfg["credentials"] = result
    valid = {c["id"] for c in result}
    default_id = result[0]["id"] if result else ""
    for slot in SLOTS:
        field = SLOT_CRED_FIELD[slot]
        if str(cfg.get(field) or "") not in valid:
            cfg[field] = default_id
    return cfg


def sync_legacy_fields(cfg):
    """把旧字段镜像成当前槽位绑定的接口，供 v1 洛谷代码继续使用。"""
    cfg = normalize_config(cfg)
    text_cred = credential_for_slot(cfg, "luogu_text")
    if text_cred:
        cfg["api_key"] = text_cred.get("api_key", "")
        cfg["api_base"] = text_cred.get("base_url") or DEFAULT_API_BASE
        cfg["provider"] = text_cred.get("provider") or infer_provider(cfg["api_base"])
    vision_cred = credential_for_slot(cfg, "luogu_vision")
    if vision_cred:
        if text_cred and vision_cred.get("id") == text_cred.get("id"):
            # 共用同一接口：清掉旧版独立视觉覆盖，luogu_main 会自动复用主 Key
            cfg["vision_api_key"] = ""
            cfg["vision_api_base"] = ""
        else:
            cfg["vision_api_key"] = vision_cred.get("api_key", "")
            cfg["vision_api_base"] = vision_cred.get("base_url") or DEFAULT_VISION_API_BASE
        if not str(cfg.get("vision_model") or "").strip():
            cfg["vision_model"] = DEFAULT_VISION_MODEL
    return cfg


def public_config(cfg):
    """面向前端的安全视图：不返回任何完整 Key。"""
    cfg = normalize_config(cfg)

    def mask(key):
        key = str(key or "")
        if not key:
            return ""
        if len(key) <= 12:
            return "•" * len(key)
        return key[:4] + "…" + key[-4:]

    creds = []
    for c in _credentials_raw(cfg):
        creds.append({
            "id": c["id"],
            "name": c["name"],
            "provider": c["provider"],
            "base_url": c["base_url"],
            "has_key": bool(c.get("api_key")),
            "api_key_masked": mask(c.get("api_key")),
        })

    text_cred = credential_for_slot(cfg, "luogu_text") or {}
    vision_cred = credential_for_slot(cfg, "luogu_vision") or {}
    out = {
        "ok": True,
        "credentials": creds,
        "providers": {k: v["name"] for k, v in PROVIDERS.items()},
        "luogu_text_credential": cfg.get("luogu_text_credential") or "",
        "luogu_vision_credential": cfg.get("luogu_vision_credential") or "",
        "chiguan_text_credential": cfg.get("chiguan_text_credential") or "",
        "chiguan_audio_credential": cfg.get("chiguan_audio_credential") or "",
        "model": cfg.get("model") or DEFAULT_MODEL,
        "vision_model": cfg.get("vision_model") or DEFAULT_VISION_MODEL,
        "chiguan_text_model": cfg.get("chiguan_text_model") or DEFAULT_MODEL,
        "chiguan_audio_model": cfg.get("chiguan_audio_model") or "",
        # 兼容旧字段
        "has_key": bool(text_cred.get("api_key")),
        "api_key_masked": mask(text_cred.get("api_key")),
        "provider": cfg.get("provider") or infer_provider(cfg.get("api_base")),
        "api_base": cfg.get("api_base") or DEFAULT_API_BASE,
        "vision_has_key": bool(vision_cred.get("api_key")),
        "vision_api_key_masked": mask(vision_cred.get("api_key")),
        "vision_api_base": vision_cred.get("base_url") or "",
        "vision_ready": slot_ready(cfg, "luogu_vision"),
        "vision_using_main_key": bool(
            vision_cred.get("id") and vision_cred.get("id") == text_cred.get("id")
        ),
        "chiguan_text_ready": slot_ready(cfg, "chiguan_text"),
        "chiguan_audio_ready": slot_ready(cfg, "chiguan_audio"),
    }
    # 每个模型槽位记住的模型名（当前生效的排最前），供前端下拉快速切换
    history = {slot: list(items) for slot, items in cfg.get("model_history", {}).items()}
    for slot in SLOTS:
        cur = str(cfg.get(SLOT_MODEL_FIELD[slot]) or "").strip()
        lst = history.setdefault(slot, [])
        if cur and cur not in lst:
            lst.insert(0, cur)
            del lst[MODEL_HISTORY_LIMIT:]
    out["model_history"] = history
    return out
