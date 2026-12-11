# -*- coding: utf-8 -*-
"""M3 单测：adapter 注册表 + data.fetch 门禁（G5/G6）+ 审计留痕。

运行：python -m unittest kbos.tests.test_kb_data -v
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from kbos import kb_core, kb_data
from kbos import adapters
from kbos import resolve_kb_dir

TEMPLATE = Path(adapters.__file__).resolve().parent.parent / "kb_template"


def _mk_kb(tmp: Path) -> Path:
    """临时 KB：一个 dataset（active，fetch_via 已登记）+ 一个 stale + 一个 unknown。"""
    (tmp / "datasets").mkdir()
    (tmp / "sources").mkdir()
    (tmp / "runs").mkdir()
    (tmp / "adapters").mkdir()
    (tmp / "adapters" / "a.yaml").write_text(
        "id: adp.http\ntype: adapter\nname: http\nactions:\n"
        "- {name: http_get, mode: readonly, risk: low}\n", encoding="utf-8")
    (tmp / "sources" / "s.yaml").write_text(
        "id: src.test\ntype: source\nname: t\nlocated_in: src.test\nkind: api\n"
        "auth_ref: env://NO_SUCH_VAR\n", encoding="utf-8")
    cases = {
        "ds.ok": {"status": "active", "freshness": "daily",
                  "captured_at": "now", "fetch_via": "adp.http.http_get",
                  "locator": {"kind": "api", "url": "http://127.0.0.1:1/nope"}},
        "ds.stale": {"status": "stale", "fetch_via": "adp.http.http_get",
                     "stale_reason": "locator 失效", "locator": {}},
        "ds.nofetch": {"status": "active", "fetch_via": "unknown", "locator": {}},
    }
    for i, (did, extra) in enumerate(cases.items()):
        body = {**extra, "id": did, "type": "dataset", "name": did}
        # captured_at 动态生成
        if extra.get("captured_at") == "now":
            import datetime
            body["captured_at"] = datetime.datetime.now().isoformat()
        (tmp / "datasets" / f"d{i}.yaml").write_text(
            json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return tmp


class TestAdapters(unittest.TestCase):
    def test_template_adapter_declarations_load(self):
        # kb_template 内置三个 builtin adapter 声明
        with tempfile.TemporaryDirectory() as td:
            kb = Path(td) / "kb"
            shutil.copytree(TEMPLATE, kb, dirs_exist_ok=True)
            lst = {a["id"] for a in adapters.adapter_list(kb_dir=kb)}
        self.assertIn("adp.feishu-base", lst)
        self.assertIn("adp.http", lst)
        self.assertIn("adp.browser", lst)

    def test_write_action_refused(self):
        # G5：kb 里没有 write action，直接构造一个假声明验证拒绝路径
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "adapters").mkdir()
            (tmp / "adapters" / "a.yaml").write_text(
                "id: adp.x\ntype: adapter\nname: x\nactions:\n"
                "- {name: do_write, mode: write, risk: high}\n", encoding="utf-8")
            with self.assertRaises(adapters.AdapterError):
                adapters.call("adp.x", "do_write", {}, kb_dir=tmp)

    def test_undeclared_action_refused(self):
        with self.assertRaises(adapters.AdapterError):
            adapters.call("adp.http", "no_such_action", {})

    def test_unmapped_adapter_refused(self):
        # 未注册实现映射的 adapter id 明确报错（提示 register()）
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "adapters").mkdir()
            (tmp / "adapters" / "a.yaml").write_text(
                "id: adp.custom\ntype: adapter\nname: x\nactions:\n"
                "- {name: act, mode: readonly, risk: low}\n", encoding="utf-8")
            with self.assertRaises(adapters.AdapterError):
                adapters.call("adp.custom", "act", {}, kb_dir=tmp)


class TestDataFetch(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.kb = _mk_kb(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    def test_g6_stale_denied(self):
        with self.assertRaises(kb_data.FetchDenied) as cm:
            kb_data.data_fetch("ds.stale", kb_dir=self.kb)
        self.assertIn("G6", str(cm.exception))

    def test_fetch_via_unknown_denied(self):
        with self.assertRaises(kb_data.FetchDenied) as cm:
            kb_data.data_fetch("ds.nofetch", kb_dir=self.kb)
        self.assertIn("fetch_via", str(cm.exception))

    def test_g6_fresh_expired_requires_confirm(self):
        import datetime
        old = datetime.datetime.now() - datetime.timedelta(hours=72)
        entries = {"ds.ok": {
            "id": "ds.ok", "_type": "dataset", "status": "active",
            "freshness": "daily", "captured_at": old.isoformat(),
            "fetch_via": "adp.http.http_get", "located_in": "src.test",
            "locator": {"url": "http://127.0.0.1:1/nope"}}}
        # 直接用 patch 注入条目
        orig = kb_core.load_entries
        kb_core.load_entries = lambda kb_dir=None: entries
        try:
            with self.assertRaises(kb_data.FetchDenied) as cm:
                kb_data.data_fetch("ds.ok", kb_dir=self.kb)
            self.assertIn("captured_at", str(cm.exception))
        finally:
            kb_core.load_entries = orig

    def test_fetch_attempts_adapter_and_audits(self):
        # 目标 URL 不可达 → adapter 返回 ok=False，但审计必须留痕（P6）
        r = kb_data.data_fetch("ds.ok", kb_dir=self.kb)
        self.assertFalse(r["ok"])
        log = (self.kb / "runs" / "tool-calls.jsonl").read_text(encoding="utf-8")
        recs = [json.loads(l) for l in log.strip().splitlines()]
        self.assertTrue(any(x["tool"] == "data.fetch" and x["dataset"] == "ds.ok"
                            and x["ok"] is False for x in recs))

    def test_dataset_missing(self):
        with self.assertRaises(kb_core.KbError):
            kb_data.data_fetch("ds.none", kb_dir=self.kb)


if __name__ == "__main__":
    unittest.main(verbosity=2)
