# -*- coding: utf-8 -*-
"""kb.lint —— 知识库自检（A1）。
检查项：id 唯一、schema 字段合规、引用可解析、孤儿条目、关系环、
下线/过期覆盖（status=stale/retired 必须有 reason）、缺 source_quote、
快照一致性（schema-snapshots 基线与 dataset id 一一对应，改名需同步迁移快照）。
Agent 每次改完 KB 必须本工具通过才算完成；kb.propose 落盘前也调用本模块。

用法：python -m kbos.kb_lint [--kb <kb 目录>] [--quiet]
退出码：0 = 通过；1 = 存在 ERROR。
"""
import json
import sys
from pathlib import Path

import yaml

from kbos import resolve_kb_dir

DEFAULT_KB = resolve_kb_dir()
MAX_FIELD_CHARS = 2000  # 与 kb/rules.yaml G1、kb/schema.yaml 保持一致


class Lint:
    def __init__(self):
        self.errors = []
        self.warnings = []

    def error(self, msg):
        self.errors.append(msg)

    def warn(self, msg):
        self.warnings.append(msg)


def load_schema(kb_dir: Path):
    return yaml.safe_load((kb_dir / "schema.yaml").read_text(encoding="utf-8"))


def iter_entries(kb_dir: Path, types_cfg: dict):
    """遍历 7 类实体目录，返回 [(path, dict)]；YAML 解析失败记为 error。"""
    for t, cfg in types_cfg.items():
        d = kb_dir / cfg["file_dir"].split("/", 1)[1]
        if not d.exists():
            continue
        for f in sorted(d.glob("*.yaml")):
            try:
                data = yaml.safe_load(f.read_text(encoding="utf-8"))
            except yaml.YAMLError as e:
                yield f, {"__parse_error__": str(e)}
                continue
            if isinstance(data, list):
                for i, item in enumerate(data):
                    yield f, item if isinstance(item, dict) else {"__parse_error__": f"列表第 {i} 项非对象"}
            elif isinstance(data, dict):
                yield f, data
            else:
                yield f, {"__parse_error__": "内容不是对象或列表"}


def check_field_depth(value, path, lint: Lint, where):
    """G1 边界：单字段长度上限；粗查是否有数据行倾向（同键多行记录）。"""
    if isinstance(value, str) and len(value) > MAX_FIELD_CHARS:
        lint.error(f"{where}: 字段 {path} 长度 {len(value)} 超过 {MAX_FIELD_CHARS}（G1/P1：疑似把本体写进 KB）")
    elif isinstance(value, dict):
        for k, v in value.items():
            check_field_depth(v, f"{path}.{k}", lint, where)
    elif isinstance(value, list):
        # schema_summary 是字段说明清单（P1 允许），不按数据行启发式告警
        if value and path.split(".")[0] != "schema_summary" and all(isinstance(v, dict) for v in value) and len(value) >= 5:
            lint.warn(f"{where}: 字段 {path} 含 {len(value)} 条同构记录，请确认不是数据本体（P1）")
        for i, v in enumerate(value):
            check_field_depth(v, f"{path}[{i}]", lint, where)


def lint_kb(kb_dir: Path, quiet: bool = False) -> tuple[int, str]:
    """执行全量自检，返回 (exit_code, 报告文本)。供 CLI 与 MCP kb_lint 工具共用。"""
    lint = Lint()

    schema = load_schema(kb_dir)
    types_cfg = schema["types"]
    common_required = schema["common_required_fields"]

    id_prefix = {t: cfg["id_prefix"] for t, cfg in types_cfg.items()}
    entries = {}  # id -> (type, path)
    ref_types = {}  # id -> type，用于引用校验

    # 1) 逐条目校验
    for path, data in iter_entries(kb_dir, types_cfg):
        where = str(path.relative_to(kb_dir.parent))
        if "__parse_error__" in data:
            lint.error(f"{where}: YAML 解析失败：{data['__parse_error__']}")
            continue
        etype = data.get("type")
        eid = data.get("id")
        if not etype or etype not in types_cfg:
            lint.error(f"{where}: type 缺失或非法：{etype!r}")
            continue
        if not eid:
            lint.error(f"{where}: 缺少 id")
            continue

        # id 前缀与目录一致性
        if not eid.startswith(id_prefix[etype] + "."):
            lint.error(f"{where}: id {eid} 前缀不符合 {id_prefix[etype]}.* 规范")
        expected_dir = kb_dir / types_cfg[etype]["file_dir"].split("/", 1)[1]
        if path.parent != expected_dir:
            lint.error(f"{where}: 条目 {eid} (type={etype}) 放错了目录，应在 {types_cfg[etype]['file_dir']}/")

        # id 唯一
        if eid in entries:
            lint.error(f"{where}: id 重复：{eid}（已在 {entries[eid][1]} 登记）")
        else:
            entries[eid] = (etype, where)

        # 必备公共字段（source_quote 不可变留档）
        for fld in common_required:
            v = data.get(fld)
            if v is None or (isinstance(v, str) and not v.strip()):
                lint.error(f"{where}: 条目 {eid} 缺少必备字段 {fld}")
        if data.get("aliases") is None:
            lint.error(f"{where}: 条目 {eid} 缺少 aliases 字段（A6 别名机制，可为空列表）")
        if not (data.get("source_quote") or "").strip():
            lint.error(f"{where}: 条目 {eid} 缺少 source_quote（I1 原文留档）")

        # 类型专属字段
        for fld, cfg in types_cfg[etype]["fields"].items():
            base = fld.split(".")[0]
            v = data.get(base)
            if cfg.get("required") and (v is None or (isinstance(v, str) and not v.strip())):
                lint.error(f"{where}: 条目 {eid} 缺少必备字段 {fld}")
            if "enum" in cfg and v is not None and fld == base and v not in cfg["enum"]:
                lint.error(f"{where}: 条目 {eid} 字段 {fld} 取值 {v!r} 不在 {cfg['enum']}")

        # G1 字段边界
        for k, v in data.items():
            check_field_depth(v, k, lint, f"{where}:{eid}")

    # 2) 关系边校验
    rel_file = kb_dir / "relations.graph.jsonl"
    edges = []
    if rel_file.exists():
        for i, line in enumerate(rel_file.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError as ex:
                lint.error(f"relations.graph.jsonl:{i}: JSON 解析失败：{ex}")
                continue
            for fld in schema["relations"]["edge_required_fields"]:
                if fld not in e:
                    lint.error(f"relations.graph.jsonl:{i}: 边缺少字段 {fld}")
            if e.get("rel") not in schema["relations"]["allowed_rel"]:
                lint.error(f"relations.graph.jsonl:{i}: 未知边类型 {e.get('rel')!r}")
            if e.get("origin") not in schema["relations"]["allowed_origin"]:
                lint.error(f"relations.graph.jsonl:{i}: origin 必须是 stated/inferred")
            if e.get("origin") == "inferred":
                for fld in schema["relations"]["inferred_must_have"]:
                    if not e.get(fld):
                        lint.error(f"relations.graph.jsonl:{i}: inferred 边必须带 {fld}（I3）")
            edges.append((i, e))
    else:
        lint.warn("kb/relations.graph.jsonl 尚不存在（尚无关系边）")

    # 3) 引用可解析（条目字段引用 + 边端点）
    def resolve(ref, rel_type=None, where=""):
        if ref in ("unknown", None):
            return  # I2：缺失字段允许 unknown
        # adapter_action 形如 adp.<kind>.<action>：adapter id 含 '.'，需特殊拆分
        if rel_type == "adapter_action":
            parts = str(ref).split(".")
            aid = ".".join(parts[:2]) if len(parts) >= 3 and parts[0] == "adp" else parts[0]
            action = ".".join(parts[2:]) if len(parts) >= 3 else ""
            if aid not in entries:
                lint.error(f"{where}: 引用不可解析：{aid}（adapter 未登记）")
                return
            if entries[aid][0] != "adapter":
                lint.error(f"{where}: 引用 {aid} 类型为 {entries[aid][0]}，期望 adapter")
                return
            declared = [a.get("name") for a in (data_cache.get(aid) or {}).get("actions") or []]
            if action and action not in declared:
                lint.error(f"{where}: action 未在 {aid} 声明：{action}")
            return
        if ref not in entries:
            lint.error(f"{where}: 引用不可解析：{ref}")
        elif rel_type and entries[ref][0] not in (rel_type if isinstance(rel_type, list) else [rel_type]):
            lint.error(f"{where}: 引用 {ref} 类型为 {entries[ref][0]}，期望 {rel_type}")

    # 条目全文缓存（供 adapter_action 校验 actions 声明）
    data_cache = {}
    for path, data in iter_entries(kb_dir, types_cfg):
        if not data.get("__parse_error__") and data.get("id"):
            data_cache[data["id"]] = data

    for path, data in iter_entries(kb_dir, types_cfg):
        if "__parse_error__" in data or not data.get("id"):
            continue
        where = f"{path.name}:{data['id']}"
        for fld, cfg in types_cfg[data["type"]]["fields"].items():
            v = data.get(fld.split(".")[0])
            if cfg.get("ref_type") and v:
                resolve(v, cfg["ref_type"], where)
            if cfg.get("list_of_ref") and isinstance(v, list):
                for item in v:
                    resolve(item, cfg["list_of_ref"], where)

    for i, e in edges:
        resolve(e.get("from"), where=f"relations.graph.jsonl:{i}")
        resolve(e.get("to"), where=f"relations.graph.jsonl:{i}")

    # 4) 孤儿条目（没有任何边指向/引出）
    linked = set()
    for _, e in edges:
        linked.add(e.get("from"))
        linked.add(e.get("to"))
    for eid, (etype, where) in entries.items():
        if etype in ("source", "dataset", "flow", "activity", "artifact") and eid not in linked:
            lint.warn(f"{where}: 条目 {eid} 是孤儿（无任何关系边），确认是否漏画关系")

    # 5) 关系环（directed cycle，仅限 derived_from/feeds 等血缘类边）
    import collections
    lineage_rels = {"derived_from", "feeds", "supersedes"}
    graph = collections.defaultdict(set)
    for _, e in edges:
        if e.get("rel") in lineage_rels:
            graph[e["from"]].add(e["to"])
    state = {}  # 0= visiting, 1= done

    def dfs(node, stack):
        if state.get(node) == 0:
            lint.error(f"关系环：{' -> '.join(stack[stack.index(node):] + [node])}")
            return
        if state.get(node) == 1:
            return
        state[node] = 0
        stack.append(node)
        for nxt in graph.get(node, ()):
            dfs(nxt, stack)
        stack.pop()
        state[node] = 1

    for node in list(graph):
        if state.get(node) is None:
            dfs(node, [])

    # 6) 下线/过期覆盖：status=stale/retired 的条目必须有 reason（stale_reason 或 status_reason）
    for path, data in iter_entries(kb_dir, types_cfg):
        if data.get("status") in ("stale", "retired"):
            if not (data.get("stale_reason") or data.get("status_reason")):
                lint.error(f"{path.name}:{data.get('id')}: status={data['status']} 但缺 "
                           f"stale_reason/status_reason（kb.set_status 会自动写入）")

    # 7) 快照一致性：schema-snapshots 基线按 dataset id 命名，改名（id 变更）必须同步迁移，
    #    否则每日健康检查对新 id 找不到基线，会误走“首次建基线”分支，captured_at 不再回写
    #    且不写比对日志（2026-12-10 TMS→DMS 改名事故）。
    snap_dir = kb_dir / "runs" / "schema-snapshots"
    if snap_dir.exists():
        ds_ids = {eid for eid, (etype, _) in entries.items() if etype == "dataset"}
        snap_ids = {p.stem for p in snap_dir.glob("*.json")}
        for sid in sorted(snap_ids - ds_ids):
            lint.warn(f"schema-snapshots/{sid}.json 没有对应的 dataset 条目"
                      f"（疑似改名后未迁移快照，确认新 id 基线就绪后可删除此孤儿快照）")
        for did in sorted(ds_ids):
            loc = (data_cache.get(did) or {}).get("locator") or {}
            if loc.get("base_token") and loc.get("table_id") and did not in snap_ids:
                lint.warn(f"dataset {did}: 有定位符但缺 schema 基线快照"
                          f"（下次健康检查将按首次建基线处理，该轮不回写 captured_at）")

    # 输出
    lines = []
    if not quiet:
        lines += [f"[WARN] {w}" for w in lint.warnings]
        lines += [f"[ERROR] {e}" for e in lint.errors]
        lines.append(f"\n条目 {len(entries)} 个；关系边 {len(edges)} 条")
        lines.append(f"lint: {'PASS' if not lint.errors else 'FAIL'} "
                     f"({len(lint.errors)} errors, {len(lint.warnings)} warnings)")
    code = 0 if not lint.errors else 1
    return code, "\n".join(lines)


def main():
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--kb", default=str(DEFAULT_KB))
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    code, report = lint_kb(Path(args.kb), quiet=args.quiet)
    if report:
        print(report)
    sys.exit(code)


if __name__ == "__main__":
    main()
