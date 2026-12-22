# -*- coding: utf-8 -*-
"""kb_core 核心功能单测（与 KB 内容无关，全部在临时 KB 上验证）。

覆盖：summary/search/get/trace/howto 基础行为、propose 校验（G2/G3）、
ingest/commit/apply_propose 录入链路、gaps。
运行：python -m unittest kbos.tests.test_kb_core -v
"""
import json
import tempfile
import unittest
from pathlib import Path

import yaml

from kbos import kb_core
from kbos import resolve_kb_dir

TEMPLATE = Path(kb_core.__file__).resolve().parent / "kb_template"


def _mk_kb(tmp: Path) -> Path:
    """从 kb_template 复制一份最小 KB，并登记一个 source + 一个 dataset。"""
    import shutil
    shutil.copytree(TEMPLATE, tmp, dirs_exist_ok=True)
    (tmp / "sources" / "s.yaml").write_text(yaml.safe_dump({
        "id": "src.test", "type": "source", "name": "测试源", "aliases": [],
        "kind": "api", "adapter": "adp.http", "auth_ref": "env://NO_SUCH_VAR",
        "source_quote": "单测构造的源。", "ingested_at": "2026-12-11",
        "schema_version": 1,
    }, allow_unicode=True), encoding="utf-8")
    (tmp / "datasets" / "d.yaml").write_text(yaml.safe_dump({
        "id": "ds.test.items", "type": "dataset", "name": "测试集", "aliases": [],
        "located_in": "src.test", "locator": {"kind": "api", "url": "http://127.0.0.1:1/x"},
        "schema_summary": [], "freshness": "static", "captured_at": "2026-12-11T00:00:00",
        "status": "active", "fetch_via": "adp.http.http_get",
        "source_quote": "单测构造的数据集。", "ingested_at": "2026-12-11",
        "schema_version": 1,
    }, allow_unicode=True), encoding="utf-8")
    return tmp


class TestQuery(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.kb = _mk_kb(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    def test_summary_counts(self):
        s = kb_core.kb_summary(self.kb)
        self.assertEqual(s["total_entries"], 5)  # source + dataset + 3 builtin adapter 声明
        self.assertEqual(s["total_edges"], 0)

    def test_search_by_name_and_alias(self):
        hits = kb_core.kb_search("测试源", kb_dir=self.kb)
        self.assertTrue(any(h["id"] == "src.test" for h in hits))
        hits = kb_core.kb_search("test.items", kb_dir=self.kb)
        self.assertTrue(any(h["id"] == "ds.test.items" for h in hits))

    def test_search_alias_substring_match(self):
        """0.1.4：别名子串匹配——alias 'sys.phsmc 设计细节' 应被 'phsmc' 命中。"""
        (self.kb / "artifacts").mkdir(exist_ok=True)
        (self.kb / "artifacts" / "a.yaml").write_text(yaml.safe_dump({
            "id": "art.demo", "type": "artifact", "name": "演示文档", "aliases": [],
            "source_quote": "单测构造。", "ingested_at": "2026-12-21", "schema_version": 1,
        }, allow_unicode=True), encoding="utf-8")
        (self.kb / "artifacts" / "b.yaml").write_text(yaml.safe_dump({
            "id": "art.phsmc", "type": "artifact", "name": "某服务设计文档",
            "aliases": ["sys.phsmc 设计细节"],
            "source_quote": "单测构造。", "ingested_at": "2026-12-21", "schema_version": 1,
            "doc": "设计细节文档。",
        }, allow_unicode=True), encoding="utf-8")
        hits = kb_core.kb_search("phsmc", kb_dir=self.kb)
        self.assertTrue(any(h["id"] == "art.phsmc" for h in hits),
                        "别名子串未命中：phsmc 应命中 alias 'sys.phsmc 设计细节'")
        hit = next(h for h in hits if h["id"] == "art.phsmc")
        self.assertGreaterEqual(hit["score"], 16)  # 别名子串至少 16 分
        # 对照：无相关别名的条目不命中
        self.assertFalse(any(h["id"] == "art.demo" for h in hits))

    def test_get_and_missing(self):
        e = kb_core.kb_get("ds.test.items", self.kb)
        self.assertEqual(e["locator"]["url"], "http://127.0.0.1:1/x")
        with self.assertRaises(kb_core.KbError):
            kb_core.kb_get("ds.ghost", self.kb)

    def test_howto_requires_flow(self):
        with self.assertRaises(kb_core.KbError):
            kb_core.kb_howto("不存在话题", self.kb)


class TestProposeGates(unittest.TestCase):
    """G2/G3 门禁：引用可解析、不可变字段保护。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.kb = _mk_kb(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    def test_valid_propose(self):
        diff = {"add": [{"id": "art.weekly", "type": "artifact", "name": "周报",
                         "aliases": [], "source_quote": "每周出一份周报",
                         "ingested_at": "2026-12-11", "schema_version": 1}],
                "edges": [{"from": "art.weekly", "rel": "derived_from",
                           "to": "ds.test.items", "origin": "stated"}]}
        p = kb_core.kb_propose(diff, self.kb)
        self.assertTrue(p["valid"], str(p["errors"]))

    def test_unresolvable_ref_rejected(self):
        diff = {"add": [{"id": "art.bad", "type": "artifact", "name": "x", "aliases": [],
                         "source_quote": "y", "ingested_at": "2026-12-11", "schema_version": 1}],
                "edges": [{"from": "art.bad", "rel": "derived_from", "to": "ds.ghost",
                           "origin": "stated"}]}
        p = kb_core.kb_propose(diff, self.kb)
        self.assertFalse(p["valid"])
        self.assertTrue(any("不可解析" in e for e in p["errors"]))

    def test_immutable_source_quote_rejected(self):
        diff = {"update": [{"id": "ds.test.items", "source_quote": "篡改原文"}]}
        p = kb_core.kb_propose(diff, self.kb)
        self.assertFalse(p["valid"])

    def test_propose_not_applied(self):
        diff = {"add": [{"id": "art.weekly", "type": "artifact", "name": "周报",
                         "aliases": [], "source_quote": "每周出一份周报",
                         "ingested_at": "2026-12-11", "schema_version": 1}]}
        kb_core.kb_propose(diff, self.kb)
        s = kb_core.kb_summary(self.kb)
        self.assertEqual(s["total_entries"], 5)  # 提案不落盘


class TestIngestCommit(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.kb = _mk_kb(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    def test_ingest_writes_intake(self):
        ing = kb_core.kb_ingest("我们每周五做 P0 回归。", agent="test", kb_dir=self.kb)
        self.assertTrue(Path(ing["intake_path"]).exists())
        self.assertEqual(set(ing["rules"]), {"I1", "I2", "I3", "I4", "I5"})

    def test_commit_and_pending_edges(self):
        cand = {
            "add": [{"id": "flow.regression", "type": "flow", "name": "P0 回归",
                     "aliases": ["回归"], "cadence": "每周五",
                     "source_quote": "我们每周五做 P0 回归", "ingested_at": "2026-12-11",
                     "schema_version": 1, "stages": []}],
            "edges": [
                {"from": "flow.regression", "rel": "consumes", "to": "ds.test.items",
                 "origin": "stated"},
                {"from": "flow.regression", "rel": "feeds", "to": "ds.test.items",
                 "origin": "inferred", "reason": "回归结果可能汇入", "needs_confirm": True},
            ],
        }
        c = kb_core.kb_commit(cand, ["flow.regression"], "test", self.kb)
        self.assertTrue(c.get("committed"), str(c))
        self.assertEqual(c.get("pending_edges"), ["flow.regression→ds.test.items"])

    def test_gaps_lists_unknown_and_pending(self):
        g = kb_core.kb_gaps(self.kb)
        self.assertIn("pending_inferred_edges", g)
        self.assertIn("unknown_fields", g)


class TestApplyPropose(unittest.TestCase):
    """update 契约回归：fields 子字典逐字段合并到顶层。"""

    def test_update_merges_top_level(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "sources").mkdir()
            (tmp / "sources" / "s.yaml").write_text(
                "id: src.reg.target\ntype: source\nname: 回归目标源\nkind: api\n", encoding="utf-8")
            w = kb_core.apply_propose(
                {"update": [{"id": "src.reg.target", "fields": {"kind": "web", "env": "外网"}}]},
                "regression-test", tmp)
            self.assertEqual(len(w["files"]), 1, str(w))
            e2 = kb_core.load_entries(tmp)["src.reg.target"]
            self.assertEqual(e2.get("kind"), "web")
            self.assertEqual(e2.get("env"), "外网")
            self.assertNotIn("fields", e2)
            self.assertEqual(e2.get("name"), "回归目标源")


if __name__ == "__main__":
    unittest.main(verbosity=2)
