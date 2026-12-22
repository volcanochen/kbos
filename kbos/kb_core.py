# -*- coding: utf-8 -*-
"""kb_core —— Test Brain 服务层核心库（M2）。

单一事实源：kb/ 下的 YAML/JSONL 文件即事实源，本模块无状态（每次读取现取）。

能力：
  load_entries()           加载 7 类实体
  load_edges()             加载关系边（inferred 未确认边单独标注）
  kb_search(query, ...)    全文+结构化检索（id/name/aliases/doc 权重匹配）
  kb_get(id)               取单条完整记录
  kb_trace(id, direction)  沿关系图做血缘/影响面追踪（BFS，可含 inferred 提示）
  kb_summary()             知识库全貌与分布
  kb_howto(topic)          flow/activity → SOP 引用链
  kb_propose(diff)         提案校验：引用可解析 + lint 通过才返回可落盘内容（不直接写盘）

供 kb_mcp.py（MCP Server）调用；也可独立使用。
"""
import json
import re
from pathlib import Path
from typing import Optional

import yaml

from kbos import resolve_kb_dir

KB_DIR = resolve_kb_dir()

ENTITY_DIRS = {
    "source": "sources",
    "dataset": "datasets",
    "flow": "flows",
    "activity": "activities",
    "artifact": "artifacts",
    "adapter": "adapters",
    "task": "tasks",
}
LINEAGE_RELS = {"derived_from", "feeds", "supersedes"}


class KbError(Exception):
    pass


# ---------- 加载 ----------

def load_entries(kb_dir: Path = KB_DIR) -> dict:
    """返回 {id: entry_dict}，附加 _type 与 _path。"""
    entries = {}
    for etype, sub in ENTITY_DIRS.items():
        d = kb_dir / sub
        if not d.exists():
            continue
        for f in sorted(d.glob("*.yaml")):
            data = yaml.safe_load(f.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("id"):
                data["_type"] = etype
                data["_path"] = str(f)
                entries[data["id"]] = data
    return entries


def load_edges(kb_dir: Path = KB_DIR) -> list:
    """返回 [{from, rel, to, origin, ...}]，解析失败的行跳过并带 _error。"""
    f = kb_dir / "relations.graph.jsonl"
    edges = []
    if not f.exists():
        return edges
    for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            edges.append({"_error": f"line {i}: invalid json"})
            continue
        e["_line"] = i
        edges.append(e)
    return edges


def _adjacency(edges: list, confirmed_only: bool):
    """返回 forward/reverse 邻接表；confirmed_only 时排除未确认 inferred 边。"""
    fwd, rev = {}, {}
    for e in edges:
        if "_error" in e or e.get("from") is None:
            continue
        if confirmed_only and e.get("origin") == "inferred" and e.get("needs_confirm"):
            continue
        fwd.setdefault(e["from"], []).append(e)
        rev.setdefault(e["to"], []).append(e)
    return fwd, rev


# ---------- 查询 ----------

def kb_search(query: str, etype: Optional[str] = None, kb_dir: Path = KB_DIR, limit: int = 10) -> list:
    """全文+结构化检索（0.1.4 起别名支持子串匹配；只索引条目元数据，不索引 locator 指向的本体正文）。
    命中权重：id/aliases 精确 > id/name/aliases 包含 > doc 包含。"""
    entries = load_entries(kb_dir)
    q = query.strip().lower()
    scored = []
    terms = [t for t in re.split(r"[\s,，]+", q) if t]
    for eid, e in entries.items():
        if etype and e.get("_type") != etype:
            continue
        aliases = [str(a).lower() for a in (e.get("aliases") or [])]
        doc = str(e.get("doc") or "").lower()
        name = str(e.get("name") or "").lower()
        score = 0
        if q == eid.lower():
            score += 100
        if q in aliases:
            score += 80
        for t in terms:
            if t == eid.lower():
                score += 40
            elif t in eid.lower():
                score += 20
            # 别名子串匹配（0.1.4）：别名是检索词的预埋集合，整串相等过严——
            # 如 alias "sys.phsmc 设计细节" 应被 "phsmc" 命中
            if any(t in a for a in aliases):
                score += 16
            if t in name:
                score += 12
            if t in doc:
                score += 4
        if score > 0:
            scored.append((score, e))
    scored.sort(key=lambda x: -x[0])
    return [
        {"id": e["id"], "type": e["_type"], "name": e.get("name"),
         "score": s, "doc": (e.get("doc") or "").strip()[:120]}
        for s, e in scored[:limit]
    ]


def kb_get(entry_id: str, kb_dir: Path = KB_DIR) -> dict:
    entries = load_entries(kb_dir)
    if entry_id not in entries:
        raise KbError(f"id 不存在：{entry_id}。可用 kb_search 换关键词检索。")
    return {k: v for k, v in entries[entry_id].items() if not k.startswith("_")}


def kb_trace(entry_id: str, direction: str = "both", depth: int = 5,
             include_pending: bool = False, kb_dir: Path = KB_DIR) -> dict:
    """沿关系图追踪。direction: upstream/downstream/both；depth 限层。
    include_pending=False 时未确认 inferred 边不进正式结果，只作 pending 提示返回。"""
    edges = load_edges(kb_dir)
    entries = load_entries(kb_dir)
    if entry_id not in entries:
        raise KbError(f"id 不存在：{entry_id}")

    fwd_all, rev_all = _adjacency(edges, confirmed_only=False)
    fwd, rev = _adjacency(edges, confirmed_only=True)

    def _add_bidirectional(fwd_map, rev_map):
        """bidirectional: true 的边允许反向行走：在正向邻接补反向入口、
        反向邻接补正向入口。原边记录不变，仅行走层扩展。"""
        for e in edges:
            if "_error" in e or not e.get("bidirectional"):
                continue
            fwd_map.setdefault(e["to"], []).append(e)
            rev_map.setdefault(e["from"], []).append(e)

    _add_bidirectional(fwd, rev)
    _add_bidirectional(fwd_all, rev_all)

    def walk(adj, start, max_depth, forward):
        seen, out = {(start, 0)}, []
        frontier = [(start, 0)]
        while frontier:
            node, d = frontier.pop(0)
            if d >= max_depth:
                continue
            for e in adj.get(node, ()):
                nxt = e["to"] if forward else e["from"]
                key = (nxt, d + 1)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"step": d + 1, "from": e["from"], "rel": e["rel"],
                            "to": e["to"], "origin": e.get("origin")})
                frontier.append((nxt, d + 1))
        return out

    result = {"root": entry_id, "direction": direction, "depth": depth, "paths": []}
    use_fwd = fwd_all if include_pending else fwd
    use_rev = rev_all if include_pending else rev
    if direction in ("upstream", "both"):
        result["paths"] += walk(use_rev, entry_id, depth, forward=False)
    if direction in ("downstream", "both"):
        result["paths"] += walk(use_fwd, entry_id, depth, forward=True)

    # 双向边会被正/反两个方向的行走各命中一次，按 (from,rel,to) 去重
    dedup, seen_edge = [], set()
    for p in result["paths"]:
        key = (p["from"], p["rel"], p["to"])
        if key not in seen_edge:
            seen_edge.add(key)
            dedup.append(p)
    result["paths"] = dedup

    if not include_pending:
        confirmed_nodes = ({p["from"] for p in result["paths"]}
                           | {p["to"] for p in result["paths"]} | {entry_id})
        pending = []
        for e in edges:
            if "_error" in e:
                continue
            if e.get("origin") == "inferred" and e.get("needs_confirm"):
                if e["from"] == entry_id or e["to"] == entry_id:
                    pending.append(e)
        result["pending_edges"] = [
            {"from": e["from"], "rel": e["rel"], "to": e["to"],
             "reason": e.get("reason"), "needs_confirm": True} for e in pending]
        result["pending_note"] = ("以下 inferred 边未人工确认，未纳入正式血缘："
                                  if pending else "")
        result["pending_note"] += "; ".join(f"{e['from']}→{e['to']}" for e in pending) if pending else ""
        result["confirmed_scope_note"] = f"正式结果覆盖 {len(confirmed_nodes)} 个节点"
    return result


def kb_summary(kb_dir: Path = KB_DIR) -> dict:
    entries = load_entries(kb_dir)
    edges = load_edges(kb_dir)
    valid_edges = [e for e in edges if "_error" not in e]
    by_type = {}
    for e in entries.values():
        by_type[e["_type"]] = by_type.get(e["_type"], 0) + 1
    by_rel = {}
    for e in valid_edges:
        by_rel[e["rel"]] = by_rel.get(e["rel"], 0) + 1
    pending = [e for e in valid_edges
               if e.get("origin") == "inferred" and e.get("needs_confirm")]
    stale = [eid for eid, e in entries.items()
             if e["_type"] == "dataset" and e.get("status") == "stale"]
    return {
        "total_entries": len(entries),
        "by_type": by_type,
        "total_edges": len(valid_edges),
        "by_rel": by_rel,
        "pending_inferred_edges": len(pending),
        "stale_datasets": stale,
        "entries": [{"id": eid, "type": e["_type"], "name": e.get("name")}
                    for eid, e in sorted(entries.items())],
    }


def kb_howto(topic: str, kb_dir: Path = KB_DIR) -> dict:
    """按 topic 检索 flow/activity，返回 SOP 引用链：flow → stages(activities) → sop_ref/inputs/outputs。"""
    entries = load_entries(kb_dir)
    hits = kb_search(topic, kb_dir=kb_dir, limit=5)
    chain = []
    for h in hits:
        e = entries.get(h["id"])
        if not e:
            continue
        if e["_type"] == "flow":
            stages = []
            for act_id in (e.get("stages") or []):
                act = entries.get(act_id)
                if not act:
                    stages.append({"id": act_id, "error": "引用不可解析"})
                    continue
                sop = act.get("sop_ref")
                sop_e = entries.get(sop) if sop else None
                stages.append({
                    "activity": act_id, "name": act.get("name"),
                    "role": act.get("role"),
                    "consumes": act.get("consumes") or [],
                    "produces": act.get("produces") or [],
                    "criteria": act.get("criteria"),
                    "sop": ({"id": sop, "name": sop_e.get("name"),
                             "body_url": sop_e.get("body_url")} if sop_e else sop),
                })
            chain.append({"flow": e["id"], "name": e.get("name"),
                          "cadence": e.get("cadence"), "stages": stages,
                          "documented_by": e.get("documented_by")})
        elif e["_type"] == "activity":
            chain.append({"activity": e["id"], "name": e.get("name"),
                          "role": e.get("role"), "consumes": e.get("consumes") or [],
                          "produces": e.get("produces") or [],
                          "criteria": e.get("criteria"), "sop_ref": e.get("sop_ref")})
    if not chain:
        raise KbError(f"未找到与「{topic}」相关的 flow/activity 条目")
    return {"topic": topic, "chain": chain}


# ---------- 提案（A2：Agent 写 KB 的唯一入口，先校验不落盘） ----------

def kb_propose(diff: dict, kb_dir: Path = KB_DIR) -> dict:
    """diff: {add: [entry...], update: [{id, fields...}], edges: [{from,rel,to,origin,...}]}
    校验：schema 必备字段、引用可解析（含新增条目）、不可变字段未被改、边类型合法。
    返回 {valid, errors, warnings, preview}；调用方（或人工）批准后才真正写盘。"""
    from kbos.kb_lint import Lint  # 复用校验器
    errors, warnings = [], []
    adds = {a["id"]: a for a in (diff.get("add") or [])}
    updates = diff.get("update") or []
    new_edges = diff.get("edges") or []

    entries = load_entries(kb_dir)
    common_required = ["id", "type", "name", "aliases", "source_quote",
                       "ingested_at", "schema_version"]
    immutable = set(yaml.safe_load((kb_dir / "rules.yaml").read_text(encoding="utf-8"))
                    ["permission_matrix"]["immutable_fields"])

    for eid, e in adds.items():
        for fld in common_required:
            if not (e.get(fld) or "").__str__().strip() if isinstance(e.get(fld), str) else e.get(fld) is None:
                errors.append(f"新增 {eid}: 缺少必备字段 {fld}")
        if e.get("type") not in ENTITY_DIRS:
            errors.append(f"新增 {eid}: type 非法 {e.get('type')!r}")
    for u in updates:
        eid = u.get("id")
        if eid not in entries:
            errors.append(f"更新 {eid}: 条目不存在")
            continue
        touched_immutable = [f for f in (u.keys() & immutable) if f != "id"]
        if touched_immutable:
            errors.append(f"更新 {eid}: 触碰不可变字段 {touched_immutable if False else touched_immutable}")

    # 引用可解析：在 原有条目+新增 的并集内
    def _resolve_ref(ref: str) -> str:
        """条目 id 或 adapter_action（adp.<kind>.<action> → 校验前两段）。"""
        parts = str(ref).split(".")
        if parts[0] == "adp" and len(parts) >= 3:
            return ".".join(parts[:2])
        return ref

    # 校验 universe：磁盘现状 + 本 diff 的 update 合并。
    # 若只看磁盘现状，存量脏引用将永远无法经 update 修正（校验先于落盘，update 不参与则恒失败）。
    universe_entries = dict(entries)
    for u in updates:
        uid = u.get("id")
        if uid in universe_entries:
            merged = dict(universe_entries[uid])
            patch = u.get("fields") if isinstance(u.get("fields"), dict) else {
                k: v for k, v in u.items() if k != "id"}
            merged.update(patch)
            universe_entries[uid] = merged
    universe = set(universe_entries) | set(adds)
    for eid, e in {**universe_entries, **adds}.items():
        for fld in ("located_in", "adapter", "fetch_via", "sop_ref", "related_flow"):
            ref = e.get(fld)
            if ref and ref != "unknown" and _resolve_ref(ref) not in universe:
                errors.append(f"{eid}: 引用不可解析 {fld}={ref}")
        for fld in ("datasets", "consumes", "produces", "inputs", "outputs", "stages"):
            for ref in (e.get(fld) or []):
                if ref != "unknown" and _resolve_ref(ref) not in universe:
                    errors.append(f"{eid}: 引用不可解析 {fld}={ref}")

    schema = yaml.safe_load((kb_dir / "schema.yaml").read_text(encoding="utf-8"))
    allowed_rel = set(schema["relations"]["allowed_rel"])
    for e in new_edges:
        for fld in ("from", "rel", "to", "origin"):
            if fld not in e:
                errors.append(f"边缺字段 {fld}: {e}")
        if e.get("rel") not in allowed_rel:
            errors.append(f"边类型非法 {e.get('rel')!r}")
        if e.get("from") not in universe or e.get("to") not in universe:
            errors.append(f"边端点不可解析: {e.get('from')} → {e.get('to')}")
        if e.get("origin") == "inferred" and ("reason" not in e or "needs_confirm" not in e):
            errors.append(f"inferred 边必须带 reason 与 needs_confirm: {e.get('from')}→{e.get('to')}")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "preview": {"add": sorted(adds), "update": [u.get("id") for u in updates],
                    "edges": [{"from": e.get("from"), "rel": e.get("rel"), "to": e.get("to"),
                               "origin": e.get("origin")} for e in new_edges]},
        "note": "提案校验通过≠已落盘。落盘需人工批准（或由 gate 在确认 token 下执行 apply_propose）。",
    }


# ---------- 录入通道（M2.5：I1–I5 的服务端执行点） ----------

def kb_ingest(text: str, agent: str = "unknown", kb_dir: Path = KB_DIR) -> dict:
    """原文逐字留档 intake/（只增不改），返回留档路径 + 抽取指南。
    抽取本身由调用方 Agent 完成：候选必须带 source_quote（原文逐字切片），
    原话未提及的字段填 unknown，推断关系标 inferred+needs_confirm+reason。
    本工具不落盘 kb/ 实体，不产生任何候选内容。"""
    import datetime
    dt = datetime.datetime.now()
    date = dt.strftime("%Y-%m-%d")
    hhmmss = dt.strftime("%H%M%S")
    intake_dir = kb_dir / "intake"
    intake_dir.mkdir(parents=True, exist_ok=True)
    f = intake_dir / f"{date}-{hhmmss}-ingest.md"
    n = 2  # 同秒多次调用时追加序号，保证 append-only（只增不改、不覆盖）
    while f.exists():
        f = intake_dir / f"{date}-{hhmmss}-{n}-ingest.md"
        n += 1
    f.write_text(
        f"# 录入原文留档 {date} {hhmmss}\n\nagent: {agent}\nchannel: MCP kb.ingest\nsource_quote: 以下为原文逐字\n\n---\n\n{text}\n",
        encoding="utf-8")
    manifest = yaml.safe_load((kb_dir / "manifest.yaml").read_text(encoding="utf-8"))
    return {
        "intake_path": str(f),
        "ingested_at": date,
        "rules": {
            "I1": "每个候选条目带 source_quote（本原文的逐字切片）与 ingested_at；禁止改写、禁止编造",
            "I2": "原话未提及的字段一律填 unknown，并列入待补清单；禁止用常识补全",
            "I3": "关系边区分 origin: stated（原话明说）/ inferred（推断，附 reason，needs_confirm: true）",
            "I4": "先出候选不落盘：把候选作为 kb.commit(candidates) 提交，经校验与确认后写入",
            "I5": "同一事实按 id/name 匹配合并到已有条目，revisions 追加演进记录",
        },
        "entity_types": list(manifest["entity_types"].keys()),
        "id_naming": manifest["id_naming"],
        "commit_contract": "kb.commit(candidates={add:[...], update:[...], edges:[...]}, confirm_ids=[选中的候选 id])",
    }


def kb_commit(candidates: dict, confirm_ids: list, approved_by: str = "agent+user-confirm",
              kb_dir: Path = KB_DIR) -> dict:
    """候选 → gate 校验（kb_propose）→ 落盘。confirm_ids 为候选里被确认的条目 id；
    只落盘被确认的 add/update；edges 中 inferred 且未出现在 confirm_ids 的保持 needs_confirm 不转正式。"""
    edges = candidates.get("edges") or []
    confirmed = set(confirm_ids or [])
    confirmed_edges = {(e.get("from"), e.get("to"))
                       for e in (candidates.get("confirmed_edges") or [])}
    applied = dict(candidates)
    applied["add"] = [e for e in (candidates.get("add") or []) if e.get("id") in confirmed]
    applied["update"] = [u for u in (candidates.get("update") or []) if u.get("id") in confirmed]
    applied["edges"] = [
        {**e, "needs_confirm": (e.get("from"), e.get("to")) not in confirmed_edges}
        if e.get("origin") == "inferred" else e
        for e in edges
    ]
    check = kb_propose(applied, kb_dir)
    if not check["valid"]:
        return {"committed": False, "errors": check["errors"],
                "note": "gate 校验未通过，未落盘"}
    result = apply_propose(applied, approved_by, kb_dir)
    result["committed"] = True
    result["pending_edges"] = [
        f"{e['from']}→{e['to']}" for e in applied["edges"]
        if e.get("origin") == "inferred" and e.get("needs_confirm")]
    return result


def kb_gaps(kb_dir: Path = KB_DIR) -> dict:
    """列出所有待补字段（unknown）与待确认 inferred 边，驱动下一轮追问。"""
    entries = load_entries(kb_dir)
    edges = load_edges(kb_dir)
    missing, unknown_fields = [], []
    for eid, e in entries.items():
        for k, v in e.items():
            if k.startswith("_"):
                continue
            if v == "unknown":
                unknown_fields.append({"id": eid, "field": k})
            elif isinstance(v, dict):
                for k2, v2 in v.items():
                    if v2 == "unknown":
                        unknown_fields.append({"id": eid, "field": f"{k}.{k2}"})
    pending = [
        {"from": e["from"], "rel": e["rel"], "to": e["to"],
         "reason": e.get("reason"), "_line": e.get("_line")}
        for e in edges if e.get("origin") == "inferred" and e.get("needs_confirm")]
    return {"unknown_fields": unknown_fields,
            "pending_inferred_edges": pending,
            "next_action": "逐项追问需求方补齐 unknown；inferred 边经人工确认后重提 kb.commit 转正式"}

def apply_propose(diff: dict, approved_by: str, kb_dir: Path = KB_DIR) -> dict:
    """人工批准后落盘：add/update 写 YAML，edges 追加 JSONL。返回写入摘要。"""
    import datetime
    written = {"files": [], "edges": 0}
    adds = diff.get("add") or []
    for e in adds:
        sub = ENTITY_DIRS.get(e.get("type"))
        if not sub:
            raise KbError(f"apply: type 非法 {e.get('type')!r}")
        d = kb_dir / sub
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{e['id'].replace('.', '_')}.yaml"
        clean = {k: v for k, v in e.items() if not k.startswith("_")}
        f.write_text(yaml.safe_dump(clean, allow_unicode=True, sort_keys=False), encoding="utf-8")
        written["files"].append(str(f))
    for u in (diff.get("update") or []):
        entries = load_entries(kb_dir)
        e = entries.get(u["id"])
        if not e:
            raise KbError(f"apply: 条目不存在 {u['id']}")
        f = Path(e["_path"])
        clean = {k: v for k, v in e.items() if not k.startswith("_")}
        # 契约：update = {id, fields: {...}}；fields 子字典逐字段合并到顶层
        patch = u.get("fields") if isinstance(u.get("fields"), dict) else {}
        if not patch:
            patch = {k: v for k, v in u.items() if k != "id"}
        for k, v in patch.items():
            clean[k] = v
        f.write_text(yaml.safe_dump(clean, allow_unicode=True, sort_keys=False), encoding="utf-8")
        written["files"].append(str(f))
    with (kb_dir / "relations.graph.jsonl").open("a", encoding="utf-8") as fh:
        for e in (diff.get("edges") or []):
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
            written["edges"] += 1
    written["approved_by"] = approved_by
    written["approved_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    return written
