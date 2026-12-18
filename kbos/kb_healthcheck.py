# -*- coding: utf-8 -*-
"""kb.healthcheck —— dataset 字段结构漂移检测（M3 healthcheck 的最小可用版）。

对每个带 locator.table_id/base_token 的 dataset：
  1. 经 lark-cli 现取字段 schema（本体实时读取，KB 不存数据）
  2. 与 kb/runs/schema-snapshots/<id>.json 基线快照比对
  3. 按 kb/rules.yaml:schema_drift 分类：auto_ok / needs_human / 无变化
  4. auto_ok 且差异仅在"未登记字段"范围 → 更新快照与 captured_at，写审计日志
     needs_human → dataset 标 status: stale + stale_reason，写审计日志，退出码非 0
  5. 首次运行（无基线）仅建立快照，不做变更判定

用法：python -m kbos.kb_healthcheck [--kb kb] [--as bot]
退出码：0 = 无漂移或全部 auto_ok；1 = 存在 needs_human 漂移；2 = 取数失败。
"""
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import yaml

from kbos import resolve_kb_dir

KB = resolve_kb_dir()
SNAP_DIR = KB / "runs" / "schema-snapshots"
TZ = timezone(timedelta(hours=8))


def now_iso():
    return datetime.now(TZ).isoformat(timespec="seconds")


def load_rules(kb_dir: Path):
    return yaml.safe_load((kb_dir / "rules.yaml").read_text(encoding="utf-8"))["schema_drift"]


def _lark_cli():
    """解析 lark-cli 可执行文件绝对路径。

    Windows 上 npm 全局装的是 lark-cli.cmd（无 .exe），CreateProcess 按裸名
    "lark-cli" 找不到 → WinError 2（2026-12-18 修复）。shutil.which 按 PATHEXT
    解析出 .cmd/.exe 实际路径；找不到时抛错并给出提示。"""
    p = shutil.which("lark-cli")
    if not p:
        raise RuntimeError("找不到 lark-cli：请确认 npm 全局 bin（或 WorkBuddy binaries）目录在 PATH 中")
    return p


def live_fields(base_token, table_id, as_user=True):
    """经 lark-cli 现取字段列表，返回 {field_id: {...}}；异常抛出。"""
    cmd = [_lark_cli(), "base", "+field-list", "--base-token", base_token,
           "--table-id", table_id, "--as", "user" if as_user else "bot"]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=120)
    data = json.loads(out.stdout)
    if not data.get("ok"):
        raise RuntimeError(f"lark-cli 返回失败: {data.get('error') or out.stdout[:200]}")
    return {f["id"]: f for f in data["data"]["fields"]}


def _make_link_resolver(base_token, as_user):
    """构造 link/lookup 属性的名称↔ID 归一化比较器。

    背景：飞书 base v3 在 2026-12-10~11 间把 lookup/link 元数据从名称引用
    （from:"任务表"）切到 ID 引用（from:"tblRGxsznqwQE2mb"），字段本体未变，
    严格逐键比对导致 7 张表全量误报 stale。此解析器把两侧的名称引用统一
    解析为 ID 后比对；解析失败保持原值（保守，仍会报 diff）。"""
    out = subprocess.run([_lark_cli(), "base", "+table-list", "--base-token", base_token,
                          "--as", "user" if as_user else "bot"],
                         capture_output=True, text=True, encoding="utf-8", timeout=120)
    data = json.loads(out.stdout)
    tables = ({t["name"]: t["id"] for t in (data.get("data") or {}).get("tables") or []}
              if data.get("ok") else {})
    field_cache = {}  # table_id -> {field_name: field_id}

    def table_fields(tid):
        if tid not in field_cache:
            try:
                field_cache[tid] = {f.get("name"): fid
                                    for fid, f in live_fields(base_token, tid, as_user).items()}
            except Exception:
                field_cache[tid] = {}
        return field_cache[tid]

    def canon(v, src_fields, cur_fields, depth=0, prefer_cur=False):
        if depth > 6 or v is None:
            return v
        if isinstance(v, str):
            # field_ref 里的名称是当前表/源表的字段名（可能与表名撞名，如 link
            # 字段就叫"任务表"），优先按字段解析；顶层属性（from/link_table）
            # 是表引用，先查表名映射
            for m in ((cur_fields, src_fields, tables) if prefer_cur
                      else (tables, src_fields, cur_fields)):
                if v in m:
                    return m[v]
            return v
        if isinstance(v, list):
            return [canon(x, src_fields, cur_fields, depth + 1, prefer_cur) for x in v]
        if isinstance(v, dict):
            pc = prefer_cur or v.get("type") == "field_ref"
            return {k2: canon(v2, src_fields, cur_fields, depth + 1, pc) for k2, v2 in v.items()}
        return v

    def resolve(key, val, of, nf, cur_fields):
        # select/where 的字段名归属于 from/link_table 指向的源表
        src_ref = (of or {}).get("from") or (of or {}).get("link_table")
        src_tid = tables.get(src_ref, src_ref)
        src_fields = table_fields(src_tid) if src_tid and str(src_tid).startswith("tbl") else {}
        return canon(val, src_fields, cur_fields or {})

    return resolve


def classify(old, new, rules, resolver=None):
    """比对新旧字段集，返回 (auto_ok_diffs, needs_human_diffs)。

    resolver 可选：对 link/lookup 属性（from/select/where/link_table）做名称↔ID
    归一化后再比对——飞书 base v3 曾把这类属性从名称序列化切到 ID 序列化
    （2026-12-11），字段本体未变却全量误报 link_target_changed。"""
    auto, human = [], []
    auto_keys, human_keys = set(rules["auto_ok"]), set(rules["needs_human"])
    cur_fields = None
    if resolver:
        cur_fields = {f.get("name"): fid for fid, f in new.items()}
    for fid, nf in new.items():
        of = old.get(fid)
        if of is None:
            auto.append({"kind": "field_added", "field_id": fid, "field": nf.get("name")})
            continue
        if of.get("type") != nf.get("type"):
            human.append({"kind": "type_changed", "field_id": fid,
                          "field": nf.get("name"), "from": of.get("type"), "to": nf.get("type")})
        if of.get("name") != nf.get("name"):
            human.append({"kind": "field_renamed", "field_id": fid,
                          "from": of.get("name"), "to": nf.get("name")})
        old_opts = {o["name"] for o in (of.get("options") or [])}
        new_opts = {o["name"] for o in (nf.get("options") or [])}
        if new_opts - old_opts:
            auto.append({"kind": "option_added", "field_id": fid,
                         "field": nf.get("name"), "added": sorted(new_opts - old_opts)})
        if old_opts - new_opts:
            human.append({"kind": "option_removed", "field_id": fid,
                          "field": nf.get("name"), "removed": sorted(old_opts - new_opts)})
        if of.get("description") != nf.get("description"):
            auto.append({"kind": "desc_changed", "field_id": fid, "field": nf.get("name")})
        # link/lookup 指向变化（先归一化名称↔ID 表示，再比对）
        for k in ("link_table", "bidirectional_link_field_id", "from", "select", "where"):
            ov, nv = of.get(k), nf.get(k)
            if ov != nv and not (resolver and resolver(k, ov, of, nf, cur_fields) ==
                                 resolver(k, nv, of, nf, cur_fields)):
                human.append({"kind": "link_target_changed", "field_id": fid,
                              "field": nf.get("name"), "attr": k})
    for fid, of in old.items():
        if fid not in new:
            human.append({"kind": "field_deleted", "field_id": fid, "field": of.get("name")})
    # 过滤：auto 类差异中混入 human 键的不允许 auto
    auto = [d for d in auto if d["kind"] in auto_keys]
    human = [d for d in human if d["kind"] in human_keys]
    return auto, human


def mark_stale(ds_path, ds, reason):
    ds["status"] = "stale"
    ds["stale_reason"] = reason
    ds_path.write_text(yaml.safe_dump(ds, allow_unicode=True, sort_keys=False), encoding="utf-8")


def main():
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--kb", default=str(KB))
    ap.add_argument("--as-bot", action="store_true")
    args = ap.parse_args()

    kb_dir = Path(args.kb)
    snap_dir = kb_dir / "runs" / "schema-snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    rules = load_rules(kb_dir)
    log_date = datetime.now(TZ).strftime("%Y-%m-%d")
    log_path = kb_dir / "runs" / f"healthcheck-{log_date}.jsonl"
    exit_code = 0

    for ds_file in sorted((kb_dir / "datasets").glob("*.yaml")):
        ds = yaml.safe_load(ds_file.read_text(encoding="utf-8")) or {}
        loc = ds.get("locator") or {}
        ds_id = ds.get("id")
        if not (loc.get("base_token") and loc.get("table_id")):
            continue  # 无定位符，跳过
        if ds.get("status") == "stale":
            print(f"[SKIP] {ds_id}: 已标 stale（{str(ds.get('stale_reason', ''))[:60]}），待人工处理")
            continue
        snap_file = snap_dir / f"{ds_id}.json"
        try:
            fields = live_fields(loc["base_token"], loc["table_id"], not args.as_bot)
        except Exception as e:
            print(f"[ERROR] {ds_id}: 取 schema 失败：{e}")
            exit_code = 2
            continue

        if not snap_file.exists():
            snap_file.write_text(json.dumps(
                {"captured_at": now_iso(), "fields": fields}, ensure_ascii=False), encoding="utf-8")
            print(f"[BASELINE] {ds_id}: 建立基线快照，{len(fields)} 个字段")
            continue

        old = json.loads(snap_file.read_text(encoding="utf-8"))["fields"]
        resolver = _make_link_resolver(loc["base_token"], not args.as_bot)
        auto_diffs, human_diffs = classify(old, fields, rules, resolver)

        log_entry = {"ts": now_iso(), "dataset": ds_id,
                     "auto_ok": auto_diffs, "needs_human": human_diffs}
        if human_diffs:
            reason = "schema drifted: " + "; ".join(
                f"{d['kind']}:{d.get('field', d['field_id'])}" for d in human_diffs)
            mark_stale(ds_file, ds, reason)
            log_entry["result"] = "stale_marked"
            print(f"[STALE] {ds_id}: {reason}")
            exit_code = 1
        elif auto_diffs:
            snap_file.write_text(json.dumps(
                {"captured_at": now_iso(), "fields": fields}, ensure_ascii=False), encoding="utf-8")
            ds["captured_at"] = now_iso()
            ds_file.write_text(yaml.safe_dump(ds, allow_unicode=True, sort_keys=False), encoding="utf-8")
            log_entry["result"] = "auto_accepted"
            print(f"[AUTO] {ds_id}: {len(auto_diffs)} 处自动接受（详见日志）")
        else:
            snap_file.write_text(json.dumps(
                {"captured_at": now_iso(), "fields": fields}, ensure_ascii=False), encoding="utf-8")
            ds["captured_at"] = now_iso()
            ds_file.write_text(yaml.safe_dump(ds, allow_unicode=True, sort_keys=False), encoding="utf-8")
            log_entry["result"] = "no_change"
            print(f"[OK] {ds_id}: 无漂移")

        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")

    print(f"\nhealthcheck: {'FAIL' if exit_code else 'PASS'}")
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
