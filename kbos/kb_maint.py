# -*- coding: utf-8 -*-
"""kb_maint —— 知识条目维护通道（M2.6）：使能/停用（kb.set_status）与删除（kb.remove）。

背景（2026-12-21）：此前 KB 无正式的下线/删除通道——status 枚举只有 active/stale，
update 无法删条目，Agent 只能做文件层手术。本模块补齐两条维护通道：

  kb_set_status(id, status, reason)   使能/停用：active ↔ stale / retired
      · 任意实体类型均可携带 status（schema 已扩容）
      · stale/retired 必须附 reason（缺 reason 拒绝）
      · dataset=retired 时 data_fetch 拒绝（G6，见 kb_data.py）
  kb_remove(id, reason, confirm)      删除：删条目 YAML + 自动清理关系边与列表型引用
      · confirm=false 直接拒绝（删除不可逆）
      · 存在单引用字段 blocker（如 dataset.fetch_via → 待删 adapter）时拒绝并列出清单，
        需调用方先处理引用方（本工具不做级联删除，避免把引用方配置抹成 unknown）
      · 不可删除 intake/ 与 runs/（rules.yaml never_delete）
      · schema-snapshots 快照保留（runs/ 只增不改），lint 会提示孤儿快照，属预期

审计（P6）：每次调用追加 kb/runs/tool-calls.jsonl（append-only）。
"""
import json
import time
from pathlib import Path

import yaml

from kbos import kb_core

STATUS_ALLOWED = ("active", "stale", "retired")

# 单引用字段（值为一个条目 id）；列表引用字段（值为 id 列表，可自动摘除成员）
REF_SINGLE_FIELDS = ("located_in", "adapter", "fetch_via", "sop_ref", "related_flow")
REF_LIST_FIELDS = ("datasets", "consumes", "produces", "inputs", "outputs", "stages")


class MaintDenied(Exception):
    """维护通道门禁拒绝（缺确认 / 缺 reason / 存在 blocker）。"""


def _audit(agent: str, tool: str, target: str, args: dict,
           result: dict, kb_dir: Path = None) -> None:
    """P6 审计：append-only，只记参数与结果摘要。"""
    runs = kb_dir / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "agent": agent,
        "tool": tool,
        "target": target,
        "args": {k: v for k, v in (args or {}).items()},
        "ok": result.get("ok", False),
        "result_summary": str(result.get("summary") or result.get("error") or "")[:200],
        "gate": "维护通道",
    }
    with (runs / "tool-calls.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def kb_set_status(entry_id: str, status: str, reason: str = "",
                  agent: str = "unknown", kb_dir: Path = None) -> dict:
    """使能/停用通道：status ∈ {active, stale, retired}。

    · active：使能（重新上线）。可附 reason 说明恢复原因。
    · stale：数据过期待更新（dataset 惯例，健康检查读 stale_reason）。
    · retired：下线/废弃（本体已由其他条目承接等）。必须附 reason。
    """
    kb_dir = kb_dir or Path.cwd() / "kb"
    args = {"id": entry_id, "status": status, "reason": reason}
    if status not in STATUS_ALLOWED:
        result = {"ok": False, "error": f"status 非法：{status!r}，允许值 {list(STATUS_ALLOWED)}"}
        _audit(agent, "kb.set_status", entry_id, args, result, kb_dir)
        raise MaintDenied(result["error"])
    if status in ("stale", "retired") and not (reason or "").strip():
        result = {"ok": False, "error": f"status={status} 必须附 reason（下线/过期原因）"}
        _audit(agent, "kb.set_status", entry_id, args, result, kb_dir)
        raise MaintDenied(result["error"])

    entries = kb_core.load_entries(kb_dir)
    e = entries.get(entry_id)
    if not e:
        result = {"ok": False, "error": f"条目不存在：{entry_id}"}
        _audit(agent, "kb.set_status", entry_id, args, result, kb_dir)
        raise kb_core.KbError(result["error"])

    f = Path(e["_path"])
    clean = {k: v for k, v in e.items() if not k.startswith("_")}
    import datetime
    now = datetime.datetime.now().isoformat(timespec="seconds")
    clean["status"] = status
    if (reason or "").strip():
        clean["status_reason"] = reason.strip()
        if e["_type"] == "dataset" and status == "stale":
            clean["stale_reason"] = reason.strip()  # 健康检查沿用 stale_reason 字段
    else:
        clean.pop("status_reason", None)
        clean.pop("stale_reason", None)
    clean["status_changed_at"] = now
    clean["status_changed_by"] = agent
    f.write_text(yaml.safe_dump(clean, allow_unicode=True, sort_keys=False), encoding="utf-8")

    result = {"ok": True, "id": entry_id, "type": e["_type"], "status": status,
              "summary": f"{entry_id} status → {status}（{f.name}）"}
    _audit(agent, "kb.set_status", entry_id, args, result, kb_dir)
    return result


def kb_remove(entry_id: str, reason: str = "", confirm: bool = False,
              agent: str = "unknown", approved_by: str = "", kb_dir: Path = None) -> dict:
    """删除通道：删条目 YAML + 摘除涉及该 id 的全部关系边 + 清理其他条目列表型引用成员。

    · confirm=false 直接拒绝（删除不可逆，G 式确认）。
    · 单引用字段 blocker（REF_SINGLE_FIELDS 指向待删 id）→ 拒绝并列出清单，
      需先处理引用方（不级联删除、不抹成 unknown）。
    · schema-snapshots 快照保留（runs/ 属 never_delete），孤儿快照由 lint 提示。
    """
    kb_dir = kb_dir or Path.cwd() / "kb"
    args = {"id": entry_id, "reason": reason, "confirm": confirm,
            "approved_by": approved_by}
    if not confirm:
        result = {"ok": False, "denied": True,
                  "error": "confirm=false：删除不可逆，必须显式 confirm=true 并附 reason"}
        _audit(agent, "kb.remove", entry_id, args, result, kb_dir)
        raise MaintDenied(result["error"])
    if not (reason or "").strip():
        result = {"ok": False, "denied": True, "error": "必须附 reason（删除原因，审计要求）"}
        _audit(agent, "kb.remove", entry_id, args, result, kb_dir)
        raise MaintDenied(result["error"])

    entries = kb_core.load_entries(kb_dir)
    e = entries.get(entry_id)
    if not e:
        result = {"ok": False, "error": f"条目不存在：{entry_id}"}
        _audit(agent, "kb.remove", entry_id, args, result, kb_dir)
        raise kb_core.KbError(result["error"])
    f = Path(e["_path"])

    # 引用扫描：其他条目的单引用字段指向待删 id → blocker
    blockers = []
    for oid, o in entries.items():
        if oid == entry_id:
            continue
        for fld in REF_SINGLE_FIELDS:
            v = o.get(fld)
            if v == entry_id:
                blockers.append(f"{oid}.{fld} = {entry_id}")
            # fetch_via 是 adapter_action 引用（形如 adp.<kind>.<action>），
            # 删除 adapter 时其 action 引用会悬空，一并拦截
            elif fld == "fetch_via" and isinstance(v, str) and v.startswith(entry_id + "."):
                blockers.append(f"{oid}.fetch_via = {v}（action 指向待删 adapter {entry_id}）")

    if blockers:
        result = {"ok": False, "denied": True, "blocked_by": blockers,
                  "error": (f"{len(blockers)} 处单引用字段指向 {entry_id}（{'; '.join(blockers)}），"
                            "请先处理引用方（改指向或删除引用方）后再删除；本工具不做级联删除")}
        _audit(agent, "kb.remove", entry_id, args, result, kb_dir)
        raise MaintDenied(result["error"])

    # 摘边
    rel_file = kb_dir / "relations.graph.jsonl"
    removed_edges = 0
    if rel_file.exists():
        lines = rel_file.read_text(encoding="utf-8").splitlines()
        keep = []
        for l in lines:
            if not l.strip():
                continue
            try:
                obj = json.loads(l)
            except json.JSONDecodeError:
                keep.append(l)  # 坏行原样保留，交由 lint 报告
                continue
            if obj.get("from") == entry_id or obj.get("to") == entry_id:
                removed_edges += 1
                continue
            keep.append(l)
        rel_file.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")

    # 清理其他条目列表型引用成员
    cleaned_refs = []
    for oid, o in entries.items():
        if oid == entry_id:
            continue
        touched = False
        clean = {k: v for k, v in o.items() if not k.startswith("_")}
        for fld in REF_LIST_FIELDS:
            lst = clean.get(fld)
            if isinstance(lst, list) and entry_id in lst:
                clean[fld] = [x for x in lst if x != entry_id]
                touched = True
        if touched:
            Path(o["_path"]).write_text(
                yaml.safe_dump(clean, allow_unicode=True, sort_keys=False), encoding="utf-8")
            cleaned_refs.append(oid)

    # 删条目本体
    f.unlink()
    result = {"ok": True, "id": entry_id, "type": e["_type"], "file": str(f),
              "removed_edges": removed_edges, "cleaned_refs": cleaned_refs,
              "note": "schema-snapshots 快照保留（runs/ 只增不改），孤儿快照由 lint 提示",
              "approved_by": approved_by,
              "summary": f"{entry_id} 已删除（edges -{removed_edges}，refs cleaned: "
                         f"{','.join(cleaned_refs) or '无'}）"}
    _audit(agent, "kb.remove", entry_id, args, result, kb_dir)
    return result
