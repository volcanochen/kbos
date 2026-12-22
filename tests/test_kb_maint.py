# -*- coding: utf-8 -*-
"""kb_maint 维护通道单测（M2.6，与 KB 内容无关，全部在临时 KB 上验证）。

覆盖：kb_set_status 各分支（非法 status / 缺 reason / 成功写入生命周期字段）、
kb_remove 各分支（无 confirm / 缺 reason / 单引用 blocker / 成功删除+摘边+清理引用）、
G6 联动（retired dataset data_fetch 拒绝）、lint 规则 6（stale/retired 缺 reason）、
审计落盘（runs/tool-calls.jsonl）。
运行：python -m unittest kbos.tests.test_kb_maint -v
"""
import json
import tempfile
import unittest
from pathlib import Path

import yaml

from kbos import kb_core, kb_data, kb_lint as kb_lint_mod, kb_maint

# 兼容两种运行方式：python -m unittest kbos.tests.test_kb_maint / python tests/test_kb_maint.py
try:
    from kbos.tests.test_kb_core import _mk_kb
except ImportError:
    from test_kb_core import _mk_kb


class TestSetStatus(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.kb = _mk_kb(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    def test_invalid_status_rejected(self):
        with self.assertRaises(kb_maint.MaintDenied) as cm:
            kb_maint.kb_set_status("ds.test.items", "gone", reason="x", kb_dir=self.kb)
        self.assertIn("status 非法", str(cm.exception))

    def test_retired_without_reason_rejected(self):
        with self.assertRaises(kb_maint.MaintDenied) as cm:
            kb_maint.kb_set_status("ds.test.items", "retired", reason="", kb_dir=self.kb)
        self.assertIn("必须附 reason", str(cm.exception))

    def test_stale_without_reason_rejected(self):
        with self.assertRaises(kb_maint.MaintDenied):
            kb_maint.kb_set_status("ds.test.items", "stale", kb_dir=self.kb)

    def test_missing_entry(self):
        with self.assertRaises(kb_core.KbError):
            kb_maint.kb_set_status("ds.ghost", "retired", reason="x", kb_dir=self.kb)

    def test_retired_writes_lifecycle_fields(self):
        r = kb_maint.kb_set_status("ds.test.items", "retired", reason="被 ds.v2 承接",
                                   agent="tester", kb_dir=self.kb)
        self.assertTrue(r["ok"])
        e = kb_core.load_entries(self.kb)["ds.test.items"]
        self.assertEqual(e["status"], "retired")
        self.assertEqual(e["status_reason"], "被 ds.v2 承接")
        self.assertEqual(e["status_changed_by"], "tester")
        self.assertTrue(e["status_changed_at"])
        # lint 通过（规则 6：retired 有 status_reason）
        code, report = kb_lint_mod.lint_kb(self.kb)
        self.assertEqual(code, 0, report)

    def test_dataset_stale_mirrors_stale_reason(self):
        kb_maint.kb_set_status("ds.test.items", "stale", reason="源表已迁移", kb_dir=self.kb)
        e = kb_core.load_entries(self.kb)["ds.test.items"]
        self.assertEqual(e["stale_reason"], "源表已迁移")

    def test_reactivate_clears_reason(self):
        kb_maint.kb_set_status("ds.test.items", "retired", reason="临时下线", kb_dir=self.kb)
        kb_maint.kb_set_status("ds.test.items", "active", kb_dir=self.kb)
        e = kb_core.load_entries(self.kb)["ds.test.items"]
        self.assertEqual(e["status"], "active")
        self.assertNotIn("status_reason", e)
        self.assertNotIn("stale_reason", e)


class TestG6Retired(unittest.TestCase):
    """联动：retired/stale dataset 的 data_fetch 拒绝。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.kb = _mk_kb(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    def test_fetch_denied_for_retired(self):
        kb_maint.kb_set_status("ds.test.items", "retired", reason="已下线", kb_dir=self.kb)
        with self.assertRaises(kb_data.FetchDenied) as cm:
            kb_data.data_fetch("ds.test.items", agent="tester", kb_dir=self.kb)
        self.assertIn("retired", str(cm.exception))
        self.assertIn("kb.set_status", str(cm.exception))

    def test_fetch_denied_for_stale(self):
        kb_maint.kb_set_status("ds.test.items", "stale", reason="源表已迁移", kb_dir=self.kb)
        with self.assertRaises(kb_data.FetchDenied) as cm:
            kb_data.data_fetch("ds.test.items", agent="tester", kb_dir=self.kb)
        self.assertIn("stale", str(cm.exception))


class TestRemove(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.kb = _mk_kb(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    def _add_art_with_edge(self):
        (self.kb / "artifacts" / "a.yaml").write_text(yaml.safe_dump({
            "id": "art.temp", "type": "artifact", "name": "临时产物", "aliases": [],
            "source_quote": "单测构造。", "ingested_at": "2026-12-21", "schema_version": 1,
        }, allow_unicode=True), encoding="utf-8")
        rel = self.kb / "relations.graph.jsonl"
        rel.write_text(json.dumps({"from": "art.temp", "rel": "references",
                                   "to": "ds.test.items", "origin": "stated"},
                                  ensure_ascii=False) + "\n", encoding="utf-8")

    def test_no_confirm_rejected(self):
        self._add_art_with_edge()
        with self.assertRaises(kb_maint.MaintDenied) as cm:
            kb_maint.kb_remove("art.temp", reason="x", confirm=False, kb_dir=self.kb)
        self.assertIn("confirm=false", str(cm.exception))

    def test_no_reason_rejected(self):
        self._add_art_with_edge()
        with self.assertRaises(kb_maint.MaintDenied) as cm:
            kb_maint.kb_remove("art.temp", reason="", confirm=True, kb_dir=self.kb)
        self.assertIn("必须附 reason", str(cm.exception))

    def test_single_ref_blocker(self):
        # src.test.adapter 与 ds.test.items.fetch_via（action 引用）都指向 adp.http
        # → 删除 adapter 必须被 blocker 拦下，且列出两处
        with self.assertRaises(kb_maint.MaintDenied) as cm:
            kb_maint.kb_remove("adp.http", reason="废弃", confirm=True, kb_dir=self.kb)
        msg = str(cm.exception)
        self.assertIn("src.test.adapter", msg)
        self.assertIn("adp.http.http_get", msg)
        # 条目未被删除
        self.assertIn("adp.http", kb_core.load_entries(self.kb))

    def test_remove_success_with_edge_and_list_refs(self):
        self._add_art_with_edge()
        # 另一个 source 的 datasets 列表引用 ds.test.items
        (self.kb / "sources" / "s2.yaml").write_text(yaml.safe_dump({
            "id": "src.other", "type": "source", "name": "另一源", "aliases": [],
            "kind": "api", "datasets": ["ds.test.items"],
            "source_quote": "单测构造。", "ingested_at": "2026-12-21", "schema_version": 1,
        }, allow_unicode=True), encoding="utf-8")
        r = kb_maint.kb_remove("ds.test.items", reason="条目冗余", confirm=True,
                               agent="tester", kb_dir=self.kb)
        self.assertTrue(r["ok"])
        self.assertEqual(r["removed_edges"], 1)
        self.assertIn("src.other", r["cleaned_refs"])
        # 本体已删
        self.assertNotIn("ds.test.items", kb_core.load_entries(self.kb))
        # 列表引用已摘除
        src = yaml.safe_load((self.kb / "sources" / "s2.yaml").read_text(encoding="utf-8"))
        self.assertEqual(src["datasets"], [])
        # 摘边后关系文件不再包含该 id
        rel_text = (self.kb / "relations.graph.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("ds.test.items", rel_text)
        # 删除后 lint PASS
        code, report = kb_lint_mod.lint_kb(self.kb)
        self.assertEqual(code, 0, report)

    def test_audit_written(self):
        self._add_art_with_edge()
        # 失败调用（无 confirm）也必须留痕
        with self.assertRaises(kb_maint.MaintDenied):
            kb_maint.kb_remove("art.temp", reason="x", confirm=False, kb_dir=self.kb)
        kb_maint.kb_remove("art.temp", reason="清理", confirm=True, kb_dir=self.kb)
        audit = (self.kb / "runs" / "tool-calls.jsonl").read_text(encoding="utf-8")
        recs = [json.loads(l) for l in audit.splitlines() if l.strip()]
        removes = [r for r in recs if r["tool"] == "kb.remove"]
        self.assertEqual(len(removes), 2)
        self.assertFalse(removes[0]["ok"])
        self.assertTrue(removes[1]["ok"])
        statuses = [r for r in recs if r["tool"] == "kb.set_status"]
        # set_status 的审计由 TestSetStatus 之外的调用产生（本类未调用，应为 0）
        self.assertEqual(len(statuses), 0)


class TestLintRule6(unittest.TestCase):
    """lint 规则 6：status=stale/retired 缺 reason 必须报 error（文件层直改也逃不掉）。"""

    def test_retired_without_reason_lint_error(self):
        with tempfile.TemporaryDirectory() as td:
            kb = _mk_kb(Path(td))
            p = kb / "artifacts" / "a.yaml"
            p.write_text(yaml.safe_dump({
                "id": "art.gone", "type": "artifact", "name": "x", "aliases": [],
                "source_quote": "y", "ingested_at": "2026-12-21", "schema_version": 1,
                "status": "retired",
            }, allow_unicode=True), encoding="utf-8")
            code, report = kb_lint_mod.lint_kb(kb)
            self.assertEqual(code, 1)
            self.assertIn("stale_reason/status_reason", report)

    def test_retired_with_reason_lint_pass(self):
        with tempfile.TemporaryDirectory() as td:
            kb = _mk_kb(Path(td))
            (kb / "artifacts" / "a.yaml").write_text(yaml.safe_dump({
                "id": "art.gone", "type": "artifact", "name": "x", "aliases": [],
                "source_quote": "y", "ingested_at": "2026-12-21", "schema_version": 1,
                "status": "retired", "status_reason": "被新文档承接",
            }, allow_unicode=True), encoding="utf-8")
            code, report = kb_lint_mod.lint_kb(kb)
            self.assertEqual(code, 0, report)


if __name__ == "__main__":
    unittest.main(verbosity=2)
