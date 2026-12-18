# -*- coding: utf-8 -*-
"""kbos.adapters —— adapter 基础设施：注册表 + 统一调用入口（M3）。

声明在 <kb>/adapters/*.yaml，实现代码在 kbos 包内置 adapters（adp_http / adp_browser /
adp_feishu_base / adp_local_file）或应用仓自有模块（经 register() 注册）。每个 Adapter 实现统一接口：

    describe() -> actions 清单
    call(action, params, ctx) -> dict（含 ok / data / meta）
    healthcheck(ctx) -> {status: ok|degraded|broken, detail}

凭据约束：凭据本体不进 KB，Adapter 从 ctx["env"]（进程环境变量）按
auth_ref（形如 env://VAR_NAME）注入。
"""
import importlib
import os
from pathlib import Path

import yaml

from kbos import resolve_kb_dir

KB_DIR = resolve_kb_dir()

# 内置 adapter：id → 完整模块路径（随 kbos 包分发）
BUILTIN_ACTION_MAP = {
    "adp.http": "kbos.adapters.adp_http",
    "adp.browser": "kbos.adapters.adp_browser",
    "adp.feishu-base": "kbos.adapters.adp_feishu_base",
    "adp.local-file": "kbos.adapters.adp_local_file",
}

# 应用自有 adapter 注册表：id → 完整模块路径（应用入口调用 register() 注入）
_EXTRA_ACTION_MAP: dict = {}


def register(action_map: dict) -> None:
    """注册应用自有 adapter 实现，如 register({"adp.custom": "adapters.adp_custom"})。
    须在 mcp_server.main() 之前调用。"""
    _EXTRA_ACTION_MAP.update(action_map)


class AdapterError(Exception):
    pass


def load_adapters(kb_dir: Path = KB_DIR) -> dict:
    """加载 kb/adapters/*.yaml 声明，返回 {id: entry}。"""
    out = {}
    d = kb_dir / "adapters"
    if not d.exists():
        return out
    for f in sorted(d.glob("*.yaml")):
        data = yaml.safe_load(f.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("id"):
            out[data["id"]] = data
    return out


def adapter_list(kb_dir: Path = KB_DIR) -> list:
    return [
        {"id": a["id"], "name": a.get("name"), "implements": a.get("implements"),
         "actions": [{"name": x.get("name"), "mode": x.get("mode"),
                      "risk": x.get("risk", "low")} for x in (a.get("actions") or [])]}
        for a in load_adapters(kb_dir).values()
    ]


def _resolve_action(adapter_id: str, action: str, kb_dir: Path) -> dict:
    """在声明中解析 action 定义，校验存在性与只读性。"""
    a = load_adapters(kb_dir).get(adapter_id)
    if not a:
        raise AdapterError(f"adapter 未登记：{adapter_id}")
    for act in (a.get("actions") or []):
        if act.get("name") == action:
            return act
    raise AdapterError(f"{adapter_id} 未声明 action：{action}（能力以外动作拒绝调用）")


def _module_of(adapter_id: str) -> str:
    mod = BUILTIN_ACTION_MAP.get(adapter_id) or _EXTRA_ACTION_MAP.get(adapter_id)
    if not mod:
        raise AdapterError(
            f"adapter 无实现映射：{adapter_id}"
            f"（内置：{sorted(BUILTIN_ACTION_MAP)}；自有实现须经 kbos.adapters.register() 注册）")
    return mod


def call(adapter_id: str, action: str, params: dict,
         ctx: dict | None = None, kb_dir: Path = KB_DIR,
         allow_write: bool = False) -> dict:
    """统一调用入口。仅 readonly 动作可经此调用（write 须 allow_write=True，
    仅限 task.run 内 G5 逐条确认后的步骤）。"""
    act = _resolve_action(adapter_id, action, kb_dir)
    if act.get("mode") != "readonly" and not allow_write:
        raise AdapterError(f"action {adapter_id}.{action} 为 {act.get('mode')}，"
                           f"不允许直接调用，须走 task.run（G5：写操作逐条确认）")
    mod = importlib.import_module(_module_of(adapter_id))
    fn = getattr(mod, action.replace("-", "_").replace(".", "_"), None)
    if fn is None:
        raise AdapterError(f"实现缺失：{adapter_id}.{action}")
    ctx = ctx or {}
    ctx.setdefault("env", os.environ)
    return fn(params, ctx)


def healthcheck(adapter_id: str, ctx: dict | None = None,
                kb_dir: Path = KB_DIR) -> dict:
    mod = importlib.import_module(_module_of(adapter_id))
    if not hasattr(mod, "healthcheck"):
        return {"adapter": adapter_id, "status": "degraded",
                "detail": "实现未提供 healthcheck"}
    ctx = ctx or {}
    ctx.setdefault("env", os.environ)
    return mod.healthcheck(ctx)
