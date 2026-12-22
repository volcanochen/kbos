# -*- coding: utf-8 -*-
"""kb_data —— data.fetch 服务（M3）：经 adapter 现取真实数据，不落盘本体。

门禁（规则本体在 kb/rules.yaml，本模块是服务端执行点）：
  G5 写操作风险 —— 仅 readonly action 可经 data.fetch 调用
  G6 状态检查  —— dataset status==stale 拒绝；captured_at 超 freshness 阈值要求确认
审计（P6）：每次调用追加 kb/runs/tool-calls.jsonl（append-only，只记参数与结果摘要）。
"""
import json
import time
from pathlib import Path

import yaml

from kbos import kb_core, resolve_kb_dir, adapters

KB_DIR = resolve_kb_dir()
RUNS_DIR = KB_DIR / "runs"

# freshness → 允许的最大 captured_at 年龄（小时）；None=不限
FRESHNESS_MAX_HOURS = {"realtime": 24, "daily": 48, "weekly": 24 * 8, "static": None}

# 自动分页上限：最多追加的翻页次数（防止 adapter 异常导致无限循环）
MAX_PAGES = 20


class FetchDenied(Exception):
    """G5/G6 门禁拒绝。"""


def data_fetch(dataset_id: str, params: dict | None = None,
               agent: str = "unknown", kb_dir: Path = KB_DIR) -> dict:
    entries = kb_core.load_entries(kb_dir)
    ds = entries.get(dataset_id)
    if not ds or ds["_type"] != "dataset":
        raise kb_core.KbError(f"dataset 不存在：{dataset_id}")

    # G6：stale / retired 拒绝（retired=已下线，见 kb_maint.kb_set_status）
    if ds.get("status") in ("stale", "retired"):
        reason = ds.get("stale_reason") or ds.get("status_reason") or "reason unknown"
        if ds.get("status") == "stale":
            raise FetchDenied(f"G6：{dataset_id} 已标记 stale（{reason}），需人工更新 locator")
        raise FetchDenied(f"G6：{dataset_id} 已 retired（{reason}），已下线；"
                          "如需恢复请用 kb.set_status 置回 active")

    fetch_via = ds.get("fetch_via")
    if not fetch_via or fetch_via == "unknown":
        raise FetchDenied(f"{dataset_id} 未登记 fetch_via（取数方式），"
                          f"请先补登记 adapter action；不给 Agent 猜测取数路径的机会")

    # fetch_via 形如 adp.feishu-base.feishu_base_list_records（adapter id 自身含 '.'）
    parts = str(fetch_via).split(".")
    if parts[0] == "adp":
        adapter_id = ".".join(parts[:2]) if len(parts) >= 3 else parts[0]
        action = ".".join(parts[2:])
    else:
        adapter_id, action = parts[0], ".".join(parts[1:])

    # G6：captured_at 过期需重新确认（宽限阈值按 freshness）
    stale_warning = _check_freshness(ds)
    if stale_warning and not (params or {}).get("confirm_stale"):
        raise FetchDenied(f"G6：{dataset_id} captured_at 超过 freshness 阈值（{stale_warning}）；"
                          f"数据可能漂移，如确认可接受请带 confirm_stale=true 重调")

    # 解析 locator → adapter params
    params = params or {}
    # 允许在 dataset 登记的 adapter 内改用其他 readonly action（如条件查询），
    # 换 adapter 不允许（跨源取数必须先登记）。
    override = params.pop("fetch_action", None)
    if override and override != action:
        try:
            _resolve_action_readonly(adapter_id, override, kb_dir)  # 未声明/非只读会抛错
        except adapters.AdapterError as e:
            raise FetchDenied(f"G5：fetch_action 非法：{e}")
        action = override
    locator = ds.get("locator") or {}
    call_params = dict(locator)
    call_params.update(params or {})
    src = entries.get(ds.get("located_in"))
    call_params.setdefault("auth_ref", (src or {}).get("auth_ref"))
    # 源条目未登记凭据时，回退到 adapter 声明的 auth_ref
    if not call_params.get("auth_ref") or call_params["auth_ref"] == "unknown":
        adp = entries.get(adapter_id)
        call_params["auth_ref"] = (adp or {}).get("auth_ref")

    started = time.time()
    try:
        result = adapters.call(adapter_id, action, call_params, kb_dir=kb_dir)
    except adapters.AdapterError as e:
        _audit(agent, dataset_id, fetch_via, call_params, {"ok": False, "detail": str(e)}, started, kb_dir)
        raise FetchDenied(f"adapter 拒绝：{e}")

    # 自动分页聚合：结果带 has_more/page_token 且调用方未显式传 page_token 时，
    # 自动翻页合并 records（上限 MAX_PAGES，防止失控）；显式传 page_token 视为手动翻页，不聚合。
    auto_paged = False
    if (result.get("ok") and result.get("has_more")
            and result.get("page_token") and not call_params.get("page_token")):
        all_records = list(result.get("records") or [])
        for _ in range(MAX_PAGES):
            page_params = dict(call_params)
            page_params["page_token"] = result["page_token"]
            # 飞书限流时续页可能静默空返回（0 条 + has_more=True），逐页重试兜底——
            # 否则表尾记录无声丢失（2026-12-14 周报 PH_TA_000812/000815 误报事故）
            for attempt in range(4):
                result = adapters.call(adapter_id, action, page_params, kb_dir=kb_dir)
                if result.get("records") or not result.get("has_more"):
                    break
                time.sleep(2 * (attempt + 1))
            if not result.get("ok"):
                break
            all_records.extend(result.get("records") or [])
            auto_paged = True
            if not result.get("has_more") or not result.get("page_token"):
                break
        else:
            result["truncated"] = True
            result["warning"] = (
                f"pagination cap reached: 翻页护栏 {MAX_PAGES} 次已用尽，"
                f"仅返回前 {len(all_records)} 条记录，表尾数据被截断；"
                f"如确需全量请检查数据集规模或提高 page_size")
        result["records"] = all_records
        result["has_more"] = False
        result["page_token"] = None
        result["total_records"] = len(all_records)
        result["auto_paginated"] = auto_paged

    _audit(agent, dataset_id, fetch_via, call_params, result, started, kb_dir)
    return {"dataset": dataset_id, "fetch_via": fetch_via, "ok": result.get("ok", False),
            "result": result, "stale_warning": stale_warning,
            "pagination_warning": result.get("warning")}


def _check_freshness(ds: dict) -> str | None:
    cap = ds.get("captured_at")
    if not cap or cap == "unknown":
        return "captured_at 未登记"
    max_h = FRESHNESS_MAX_HOURS.get(ds.get("freshness"))
    if max_h is None:
        return None
    try:
        import datetime
        ts = datetime.datetime.fromisoformat(str(cap))
        age = datetime.datetime.now(ts.tzinfo or None) - ts.replace(tzinfo=ts.tzinfo)
        age_h = age.total_seconds() / 3600
    except ValueError:
        return f"captured_at 格式不可解析：{cap}"
    if age_h > max_h:
        return f"{age_h:.0f}h > {max_h}h（freshness={ds.get('freshness')}）"
    return None


def _resolve_action_readonly(adapter_id: str, action: str, kb_dir: Path) -> None:
    from kbos.adapters import AdapterError, _resolve_action
    act = _resolve_action(adapter_id, action, kb_dir)
    if act.get("mode") != "readonly":
        raise FetchDenied(f"G5：{adapter_id}.{action} 非 readonly，不允许经 data.fetch 调用")
    if act is None:
        raise AdapterError(f"action 未声明：{adapter_id}.{action}")


def _audit(agent: str, dataset_id: str, fetch_via: str, params: dict,
           result: dict, started: float, kb_dir: Path = KB_DIR) -> None:
    """P6 审计：append-only，只记参数与结果摘要，不落数据本体。"""
    runs = kb_dir / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "agent": agent,
        "tool": "data.fetch",
        "dataset": dataset_id,
        "fetch_via": fetch_via,
        "args": {k: v for k, v in params.items() if k != "auth_ref"},
        "ok": result.get("ok", False),
        "duration_ms": int((time.time() - started) * 1000),
        "result_summary": str(result.get("detail") or
                              f"records={len(result.get('records', []))}" or "")[:200],
        "gate": "G5/G6",
    }
    with (runs / "tool-calls.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
