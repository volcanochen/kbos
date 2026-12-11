# -*- coding: utf-8 -*-
"""kb.schema_sync —— 从 schema 快照为 dataset 生成 schema_summary。

只处理 schema_summary 为 unknown/缺失 的 dataset；已有登记的表不覆盖（人工登记优先）。
生成的条目带 field_id（稳定标识，字段改名后仍可对账）、name、type、desc、enum/link 指向。

用法：python -m kbos.kb_schema_sync [--kb kb]
"""
import json
import sys
from pathlib import Path

import yaml

from kbos import resolve_kb_dir

KB = resolve_kb_dir()


def field_summary(f):
    item = {"field": f.get("name"), "field_id": f.get("id"), "type": f.get("type")}
    desc = (f.get("description") or "").strip()
    if desc:
        item["desc"] = desc
    opts = f.get("options")
    if isinstance(opts, list) and opts:
        names = [o.get("name") for o in opts if isinstance(o, dict) and o.get("name")]
        if names:
            item["enum"] = names
    if f.get("link_table"):
        item["link_table"] = f["link_table"]
    if f.get("multiple"):
        item["multiple"] = True
    return item


def main():
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--kb", default=str(KB))
    args = ap.parse_args()
    kb_dir = Path(args.kb)
    snap_dir = kb_dir / "runs" / "schema-snapshots"
    done = []
    for ds_file in sorted((kb_dir / "datasets").glob("*.yaml")):
        ds = yaml.safe_load(ds_file.read_text(encoding="utf-8")) or {}
        ds_id = ds.get("id")
        cur = ds.get("schema_summary")
        if cur and cur != "unknown":
            continue  # 已有人工登记，跳过
        snap = snap_dir / f"{ds_id}.json"
        if not snap.exists():
            print(f"[SKIP] {ds_id}: 无基线快照（先跑 kb_healthcheck）")
            continue
        fields = json.loads(snap.read_text(encoding="utf-8"))["fields"]
        ds["schema_summary"] = [field_summary(f) for f in fields.values()]
        ds_file.write_text(yaml.safe_dump(ds, allow_unicode=True, sort_keys=False), encoding="utf-8")
        done.append(f"{ds_id} ({len(fields)} 字段)")
    print("\n".join(f"[SYNC] {d}" for d in done) if done else "无可同步条目")


if __name__ == "__main__":
    main()
