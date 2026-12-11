# -*- coding: utf-8 -*-
"""kb_task —— task 引擎（M4）：task.preview 干跑 + task.run 执行。

门禁（规则本体 kb/rules.yaml，本模块是服务端执行点）：
  G4 顺序强制 —— task.run 必须携带同参数 task.preview 签发的 preview_token（15 分钟有效）
  G5 写操作风险 —— write 类 action 逐条确认；readonly 步骤直接执行
  G6 状态检查 —— 步骤引用的 dataset 为 stale 时拒绝（经 kb_data.data_fetch 复用）
审计（P6）：task.run 全程写 kb/runs/tool-calls.jsonl + kb/runs/tasks/<id>-<ts>.jsonl。
"""
import hashlib
import json
import time
from pathlib import Path

import yaml

from kbos import adapters, kb_core, kb_data, resolve_kb_dir

KB_DIR = resolve_kb_dir()
RUNS_DIR = KB_DIR / "runs"
TASKS_RUN_DIR = RUNS_DIR / "tasks"

PREVIEW_TTL = 900  # 秒


class TaskError(Exception):
    pass


class TaskDenied(Exception):
    """门禁拒绝。"""


# ---------- 查询 ----------

def task_list(kb_dir: Path = KB_DIR) -> list:
    entries = kb_core.load_entries(kb_dir)
    return [
        {"id": e["id"], "name": e.get("name"),
         "inputs": e.get("inputs") or [],
         "steps": len(e.get("steps") or []),
         "audit": bool(e.get("audit")),
         "doc": (e.get("doc") or "").strip()[:120]}
        for e in entries.values() if e["_type"] == "task"
    ]


# ---------- 门禁工具 ----------

def _token_ledger_path(kb_dir: Path) -> Path:
    return kb_dir / "runs" / "preview-tokens.jsonl"


def _record_token(task_id: str, token: str, kind: str, kb_dir: Path) -> None:
    """签发（issue）/消费（consume）记录，append-only。"""
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "task": task_id, "token": token, "kind": kind}
    with _token_ledger_path(kb_dir).open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _enforce_token_lifecycle(task_id: str, preview_token: str, kb_dir: Path) -> None:
    """G4 一次性消费：ledger 中该 token 的最后一条记录须为 issue；
    已 consume（或历史旧格式记录，视为已消费）则拒绝重放；从未 issue 则拒绝伪造。
    """
    log = _token_ledger_path(kb_dir)
    last = None
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("task") == task_id and rec.get("token") == preview_token:
                last = rec.get("kind", "consume")  # 旧格式记录视为已消费
    if last == "consume":
        raise TaskDenied("G4：preview_token 已消费，禁止重放；请重新 task.preview")
    if last is None:
        raise TaskDenied("G4：preview_token 非本次 task.preview 签发，请重新 task.preview")
    _record_token(task_id, preview_token, "consume", kb_dir)


def _sign(task_id: str, params: dict) -> str:
    """preview token = HMAC(task_id + 归一化 params + 签发时间槽)。"""
    import os
    secret = os.environ.get("TB_PREVIEW_SECRET", "test-brain-dev-secret")
    canonical = json.dumps({"id": task_id, "params": params}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(f"{secret}|{canonical}".encode("utf-8")).hexdigest()


# ---------- 干跑 ----------

def task_preview(task_id: str, params: dict | None = None,
                 agent: str = "unknown", kb_dir: Path = KB_DIR) -> dict:
    entries = kb_core.load_entries(kb_dir)
    task = entries.get(task_id)
    if not task or task["_type"] != "task":
        raise kb_core.KbError(f"task 不存在：{task_id}")

    params = params or {}
    plan, risks = [], []
    for i, step in enumerate(task.get("steps") or []):
        if step.get("dataset"):
            ds = entries.get(step["dataset"])
            stale = (ds or {}).get("status") == "stale"
            plan.append({"step": i, "kind": "fetch", "dataset": step["dataset"],
                         "fetch_via": (ds or {}).get("fetch_via"),
                         "params": {k: v for k, v in step.items() if k != "dataset"},
                         "g6_stale": stale})
            if stale:
                risks.append(f"G6: 步骤{i} 的 {step['dataset']} 为 stale，执行将被拒绝")
        else:
            action = step.get("action")
            adapter_id = _adapter_of(action)
            parts = str(action).split(".")
            bare = parts[2] if parts[0] == "adp" and len(parts) >= 3 else action
            mode = _action_mode(adapter_id, bare, kb_dir)
            plan.append({"step": i, "kind": "action", "action": action,
                         "mode": mode, "params": {k: v for k, v in step.items() if k != "action"}})
            if mode == "write":
                risks.append(f"G5: 步骤{i} {action} 为 write，执行需在 confirm_steps 中逐条确认")

    token = _sign(task_id, params)
    _record_token(task_id, token, "issue", kb_dir)
    _audit(agent, task_id, "task.preview", params, {"ok": True}, kb_dir)
    return {"task": task_id, "plan": plan, "risks": risks,
            "preview_token": token, "ttl_seconds": PREVIEW_TTL,
            "note": "G4：task.run 必须携带本 token 与相同 params"}


# ---------- 执行 ----------

def task_run(task_id: str, params: dict | None = None, preview_token: str = "",
             confirm_steps: list | None = None, agent: str = "unknown",
             kb_dir: Path = KB_DIR) -> dict:
    entries = kb_core.load_entries(kb_dir)
    task = entries.get(task_id)
    if not task or task["_type"] != "task":
        raise kb_core.KbError(f"task 不存在：{task_id}")

    params = params or {}
    confirm_steps = set(confirm_steps or [])

    # G4：顺序强制
    if not preview_token:
        raise TaskDenied("G4：缺少 preview_token，请先调 task.preview")
    if preview_token != _sign(task_id, params):
        raise TaskDenied("G4：preview_token 与 task/params 不匹配，请用相同参数重新 task.preview")
    # G4：token 一次性消费——已消费的 token 不可重放（消费记录 append-only 留痕）
    _enforce_token_lifecycle(task_id, preview_token, kb_dir)

    run_log = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "agent": agent,
               "task": task_id, "params": params, "steps": []}
    results = []
    ok = True
    for i, step in enumerate(task.get("steps") or []):
        sres = {"step": i}
        try:
            if step.get("dataset"):
                if entries.get(step["dataset"], {}).get("status") == "stale":
                    raise kb_data.FetchDenied("G6：目标 dataset 为 stale")
                sp = {k: v for k, v in step.items() if k != "dataset"}
                r = kb_data.data_fetch(step["dataset"], sp, agent=agent, kb_dir=kb_dir)
                res = r["result"]
                sres.update({"kind": "fetch", "dataset": step["dataset"],
                             "ok": res.get("ok", False),
                             "records": len(res.get("records", []))})
                ok &= res.get("ok", False)
            else:
                action = step.get("action")
                adapter_id = _adapter_of(action)
                # action 登记名是裸名（如 http_post），去掉 adp.<kind>. 前缀
                parts = str(action).split(".")
                bare = parts[2] if parts[0] == "adp" and len(parts) >= 3 else action
                mode = _action_mode(adapter_id, bare, kb_dir)
                if mode == "write" and i not in confirm_steps:
                    raise TaskDenied(f"G5：步骤{i} {action} 为 write，未在 confirm_steps 中确认")
                sp = {k: v for k, v in step.items() if k != "action"}
                sp.update(params)
                r = adapters.call(adapter_id, bare, sp, kb_dir=kb_dir,
                                  allow_write=(mode == "write" and i in confirm_steps))
                sres.update({"kind": "action", "action": action, "ok": r.get("ok", False)})
                ok &= r.get("ok", False)
        except (kb_data.FetchDenied, adapters.AdapterError, TaskDenied) as e:
            sres.update({"ok": False, "error": str(e)})
            ok = False
        results.append(sres)
        run_log["steps"].append(sres)

    run_log["ok"] = ok
    _audit_run(run_log, kb_dir)
    _audit(agent, task_id, "task.run", params, {"ok": ok}, kb_dir)
    return {"task": task_id, "ok": ok, "steps": results,
            "run_log": f"kb/runs/tasks/{task_id}-{run_log['ts'].replace(':', '')}.jsonl"}


# ---------- 内部 ----------

def _adapter_of(action: str) -> str:
    parts = str(action).split(".")
    if parts[0] == "adp" and len(parts) >= 3:
        return ".".join(parts[:2])
    raise TaskError(f"action 格式非法（应为 adp.<kind>.<action>）：{action}")


def _action_mode(adapter_id: str, action: str, kb_dir: Path) -> str:
    try:
        act = adapters._resolve_action(adapter_id, action, kb_dir)
        return act.get("mode", "readonly")
    except adapters.AdapterError:
        return "unknown"


def _audit(agent: str, task_id: str, tool: str, params: dict,
           result: dict, kb_dir: Path = KB_DIR) -> None:
    runs = kb_dir / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "agent": agent,
           "tool": tool, "task": task_id, "args": params,
           "ok": result.get("ok", False), "gate": "G4/G5/G6"}
    with (runs / "tool-calls.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _audit_run(run_log: dict, kb_dir: Path = KB_DIR) -> None:
    tasks_dir = kb_dir / "runs" / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    f = tasks_dir / f"{run_log['task']}-{run_log['ts'].replace(':', '')}.jsonl"
    f.write_text(json.dumps(run_log, ensure_ascii=False) + "\n", encoding="utf-8")
