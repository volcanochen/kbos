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


def live_fields(base_token, table_id, as_user=True):
    """经 lark-cli 现取字段列表，返回 {field_id: {...}}；异常抛出。"""
    cmd = ["lark-cli", "base", "+field-list", "--base-token", base_token,
           "--table-id", table_id, "--as", "user" if as_user else "bot"]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=120)
    data = json.loads(out.stdout)
    if not data.get("ok"):
        raise RuntimeError(f"lark-cli 返回失败: {data.get('error') or out.stdout[:200]}")
    return {f["id"]: f for f in data["data"]["fields"]}


def classify(old, new, rules):
    """比对新旧字段集，返回 (auto_ok_diffs, needs_human_diffs)。"""
    auto, human = [], []
    auto_keys, human_keys = set(rules["auto_ok"]), set(rules["needs_human"])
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
        # link/lookup 指向变化
        for k in ("link_table", "bidirectional_link_field_id", "from", "select", "where"):
            if of.get(k) != nf.get(k):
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
        auto_diffs, human_diffs = classify(old, fields, rules)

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
