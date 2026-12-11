# -*- coding: utf-8 -*-
"""M4 单测：task.preview / task.run 门禁（G4/G5）与审计。

运行：python -m unittest kbos.tests.test_kb_task -v
"""
import json
import tempfile
import unittest
from pathlib import Path

from kbos import kb_core, kb_task


def _mk_kb(tmp: Path) -> Path:
    (tmp / "datasets").mkdir()
    (tmp / "sources").mkdir()
    (tmp / "tasks").mkdir()
    (tmp / "runs").mkdir()
    (tmp / "adapters").mkdir()
    (tmp / "adapters" / "a.yaml").write_text(
        "id: adp.http\ntype: adapter\nname: http\nactions:\n"
        "- {name: http_get, mode: readonly, risk: low}\n"
        "- {name: http_post, mode: write, risk: high}\n", encoding="utf-8")
    (tmp / "sources" / "s.yaml").write_text(
        "id: src.test\ntype: source\nname: t\nkind: api\n", encoding="utf-8")
    (tmp / "datasets" / "d.yaml").write_text(json.dumps({
        "id": "ds.ok", "type": "dataset", "name": "d", "status": "active",
        "freshness": "daily", "located_in": "src.test",
        "captured_at": "2026-12-08T00:00:00+08:00",
        "fetch_via": "adp.http.http_get", "locator": {"url": "http://127.0.0.1:1/x"}
    }, ensure_ascii=False), encoding="utf-8")
    (tmp / "tasks" / "t.yaml").write_text(json.dumps({
        "id": "task.demo", "type": "task", "name": "demo",
        "inputs": ["ds.ok"],
        "steps": [
            {"dataset": "ds.ok"},
            {"action": "adp.http.http_post", "url": "http://127.0.0.1:1/x"},
        ],
        "audit": True
    }, ensure_ascii=False), encoding="utf-8")
    return tmp


class TestTask(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.kb = _mk_kb(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    def test_task_list(self):
        lst = kb_task.task_list(kb_dir=self.kb)
        self.assertEqual([t["id"] for t in lst], ["task.demo"])

    def test_preview_returns_token_and_flags_write(self):
        p = kb_task.task_preview("task.demo", kb_dir=self.kb)
        self.assertEqual(len(p["preview_token"]), 64)
        self.assertIn("G4", p["note"])
        kinds = {s["step"]: s for s in p["plan"]}
        self.assertEqual(kinds[1]["mode"], "write")
        self.assertTrue(any("G5" in r for r in p["risks"]))

    def test_preview_missing_task(self):
        with self.assertRaises(kb_core.KbError):
            kb_task.task_preview("task.none", kb_dir=self.kb)

    def test_run_denied_without_token(self):
        with self.assertRaises(kb_task.TaskDenied) as cm:
            kb_task.task_run("task.demo", kb_dir=self.kb)
        self.assertIn("G4", str(cm.exception))

    def test_run_denied_bad_token(self):
        with self.assertRaises(kb_task.TaskDenied) as cm:
            kb_task.task_run("task.demo", preview_token="bogus", kb_dir=self.kb)
        self.assertIn("G4", str(cm.exception))

    def test_run_denied_write_unconfirmed(self):
        p = kb_task.task_preview("task.demo", kb_dir=self.kb)
        r = kb_task.task_run("task.demo", preview_token=p["preview_token"],
                             kb_dir=self.kb)
        # 步骤0 fetch 成功尝试、步骤1 write 未确认 → 整体 ok=False（含 G5 error）
        self.assertFalse(r["ok"])
        self.assertIn("G5", r["steps"][1].get("error", ""))

    def test_run_audit_written(self):
        p = kb_task.task_preview("task.demo", kb_dir=self.kb)
        kb_task.task_run("task.demo", preview_token=p["preview_token"],
                         confirm_steps=[1], kb_dir=self.kb)
        log = (self.kb / "runs" / "tool-calls.jsonl").read_text(encoding="utf-8")
        recs = [json.loads(l) for l in log.strip().splitlines()]
        self.assertTrue(any(x["tool"] == "task.run" for x in recs))
        task_logs = list((self.kb / "runs" / "tasks").glob("task.demo-*.jsonl"))
        self.assertEqual(len(task_logs), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
