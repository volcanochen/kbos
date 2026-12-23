# -*- coding: utf-8 -*-
"""kbos.mcp_server —— MCP Server（供任意 MCP 客户端/Agent 接入）。

用法：
  python -m kbos.mcp_server [--kb <kb 目录>] [--mode stdio|server]
  kbos-mcp [--kb <kb 目录>]
  或应用入口：设置 KBOS_KB_DIR 后调用 kbos.mcp_server.main()

运行模式（--mode，或环境变量 KBOS_MCP_MODE）：
  stdio  （默认）标准输入输出，单客户端进程内接入（如 IDE/Agent 启动子进程）。
  server （别名 http / streamable-http / sse）网络服务模式：
         以 streamable-http（或 sse）监听 host:port，多个客户端经网络接入同一 KB 实例。
         host/port 由 --host/--port 或环境变量 KBOS_MCP_HOST / KBOS_MCP_PORT 控制，
         默认 127.0.0.1:8931；端点路径 streamable-http 为 /mcp，sse 为 /sse。

暴露工具：
  kb_version / kb_search / kb_get / kb_trace / kb_summary / kb_howto / kb_lint
  kb_propose / kb_ingest / kb_commit / kb_gaps / adapter_list
  data_fetch / kb_set_status / kb_remove
  task_list / task_get / task_preview / task_run
"""
import argparse
import json
import os
import sys
from pathlib import Path

import yaml
from mcp.server.fastmcp import FastMCP

from kbos import kb_core, kb_data, kb_task, resolve_kb_dir
from kbos import kb_maint  # M2.6 维护通道：使能/停用与删除
from kbos import __version__  # 版本号随包走：0.1.4 起 kb_search 别名子串匹配（2026-12-21）
import kbos.kb_lint as kb_lint_mod  # 模块导入（from-import 会拿到 kb_core.kb_lint 函数，导致 kb_lint 工具报 'function' object has no attribute 'lint_kb'）
from kbos import adapters

KB_DIR = resolve_kb_dir()

# 服务名带版本号：Agent 在客户端服务列表即可分辨加载的是哪个版本（可管理性）
mcp = FastMCP(f"kbos@v{__version__}")


@mcp.tool()
def kb_version() -> str:
    """返回本 MCP Server 加载的 kbos 版本与构建自检信息（版本号迭代即代表行为有变）。
    Agent 排障/复现问题时应先调用本工具确认运行版本，避免把旧版行为当现行契约。"""
    from kbos.adapters import adp_feishu_base as _fb  # 自检：适配器实现加载路径
    return json.dumps({
        "kbos_version": __version__,
        "kb_dir": str(KB_DIR),
        "kbos_pkg": str(Path(kb_core.__file__).parent),
        "adp_feishu_base": _fb.__file__,
        "python": sys.version.split()[0],
    }, ensure_ascii=False)


@mcp.tool()
def kb_search(query: str, type: str = "", limit: int = 10) -> str:
    """检索知识条目（全文+结构化，0.1.4 起别名支持子串匹配）。type 可选：source/dataset/flow/activity/artifact/adapter/task。
    注意：只索引条目元数据（id/name/aliases/doc），不索引 locator 指向的本体正文；
    需要本体内容时先 kb_search 定位条目，再按条目类型取原文（dataset→data_fetch，artifact→locator 文件）。"""
    result = kb_core.kb_search(query, etype=type or None, kb_dir=KB_DIR, limit=limit)
    return json.dumps({"query": query, "hits": result}, ensure_ascii=False)


@mcp.tool()
def kb_get(id: str) -> str:
    """取单条知识条目的完整记录。"""
    try:
        return json.dumps(kb_core.kb_get(id, kb_dir=KB_DIR), ensure_ascii=False, default=str)
    except kb_core.KbError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


@mcp.tool()
def kb_trace(id: str, direction: str = "both", depth: int = 5, include_pending: bool = False) -> str:
    """沿关系图做血缘/影响面追踪。direction: upstream/downstream/both。
    默认只走人工确认过的边；include_pending=true 时附带未确认 inferred 边提示。"""
    try:
        return json.dumps(kb_core.kb_trace(id, direction, depth, include_pending, kb_dir=KB_DIR),
                          ensure_ascii=False)
    except kb_core.KbError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


@mcp.tool()
def kb_summary() -> str:
    """知识库全貌与分布（先看目录再看细节，控制上下文预算）。"""
    return json.dumps(kb_core.kb_summary(kb_dir=KB_DIR), ensure_ascii=False)


@mcp.tool()
def kb_howto(topic: str) -> str:
    """按流程/活动返回 SOP 引用链（输入→动作→输出→判据）。"""
    try:
        return json.dumps(kb_core.kb_howto(topic, kb_dir=KB_DIR), ensure_ascii=False)
    except kb_core.KbError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


@mcp.tool()
def kb_lint() -> str:
    """知识库自检：id 唯一、引用可解析、孤儿、关系环、stale/retired 缺 status_reason（规则 6，任意实体）、缺 source_quote。"""
    code, report = kb_lint_mod.lint_kb(KB_DIR)
    return json.dumps({"exit_code": code, "report": report.strip()}, ensure_ascii=False)


@mcp.tool()
def kb_propose(diff: dict) -> str:
    """提交 KB 变更提案（不直接落盘）：{add:[条目], update:[{id,...}], edges:[边]}。
    校验 schema 必备字段、引用可解析、不可变字段；返回 valid/errors/preview。"""
    try:
        return json.dumps(kb_core.kb_propose(diff, kb_dir=KB_DIR), ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"提案校验失败：{e}"}, ensure_ascii=False)


@mcp.tool()
def kb_ingest(text: str, agent: str = "unknown") -> str:
    """自然语言录入入口（M2.5）：原文逐字留档 intake/（只增不改），返回抽取规则与提交契约。
    本工具不产生候选、不落盘实体——候选由调用方 Agent 按 I1–I3 规则产出后经 kb.commit 提交。"""
    return json.dumps(kb_core.kb_ingest(text, agent=agent, kb_dir=KB_DIR), ensure_ascii=False)


@mcp.tool()
def kb_commit(candidates: dict, confirm_ids: list, approved_by: str = "agent+user-confirm") -> str:
    """提交录入候选并落盘：{add:[条目], update:[...], edges:[边]}。
    仅 confirm_ids 中的条目落盘；inferred 边未经确认保持 needs_confirm=true。
    gate 校验（schema/引用/不可变字段）不通过则拒绝。"""
    try:
        return json.dumps(kb_core.kb_commit(candidates, confirm_ids, approved_by, kb_dir=KB_DIR),
                          ensure_ascii=False)
    except Exception as e:
        return json.dumps({"committed": False, "error": f"commit 失败：{e}"}, ensure_ascii=False)


@mcp.tool()
def kb_gaps() -> str:
    """列出全部待补字段（unknown）与待确认 inferred 边，驱动下一轮追问。"""
    return json.dumps(kb_core.kb_gaps(kb_dir=KB_DIR), ensure_ascii=False)


@mcp.tool()
def adapter_list() -> str:
    """列出已登记的 adapter 及其能力清单（action/mode/risk）。"""
    return json.dumps({"adapters": adapters.adapter_list(kb_dir=KB_DIR)}, ensure_ascii=False)


@mcp.tool()
def data_fetch(dataset_id: str, params: dict | None = None,
               agent: str = "unknown", confirm_stale: bool = False) -> str:
    """经 dataset 登记的 fetch_via 现取真实数据（不落盘本体，P1）。
    分页：结果带 has_more 时自动翻页聚合全部 records（上限 MAX_PAGES=20）；
    显式传 page_token 则按手动翻页处理。params 可含 fetch_action 覆盖同 adapter 的只读 action。
    门禁 G6 状态拒绝：dataset status=stale/retired 一律拒绝取数，confirm_stale 无法绕过；
    stale 需人工更新后 kb_set_status 恢复 active，retired 文案会引导恢复路径（0.1.3 起 retired 也拒绝）。
    G5 仅 readonly action。审计留痕 kb/runs/tool-calls.jsonl（P6）。"""
    try:
        p = dict(params or {})
        if confirm_stale:
            p["confirm_stale"] = True
        return json.dumps(kb_data.data_fetch(dataset_id, p, agent=agent, kb_dir=KB_DIR),
                          ensure_ascii=False)
    except kb_data.FetchDenied as e:
        return json.dumps({"ok": False, "denied": True, "reason": str(e)},
                          ensure_ascii=False)
    except kb_core.KbError as e:
        return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)


@mcp.tool()
def kb_set_status(id: str, status: str, reason: str = "", agent: str = "unknown") -> str:
    """使能/停用通道（M2.6）：把任意条目 status 置为 active | stale | retired。
    active=使能/恢复上线；stale=数据过期待更新；retired=下线/废弃（如本体已由其他条目承接）。
    门禁：stale/retired 必须附 reason；status 变更自动写 status_reason/status_changed_at/status_changed_by。
    联动：dataset status=stale/retired 后 data_fetch 拒绝取数（G6）。
    删除请用 kb_remove（不可逆）。审计留痕 kb/runs/tool-calls.jsonl（P6）。"""
    try:
        return json.dumps(kb_maint.kb_set_status(id, status, reason, agent=agent, kb_dir=KB_DIR),
                          ensure_ascii=False)
    except kb_maint.MaintDenied as e:
        return json.dumps({"ok": False, "denied": True, "reason": str(e)}, ensure_ascii=False)
    except kb_core.KbError as e:
        return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)


@mcp.tool()
def kb_remove(id: str, reason: str = "", confirm: bool = False,
              approved_by: str = "", agent: str = "unknown") -> str:
    """删除通道（M2.6，不可逆）：删除条目 YAML + 自动摘除涉及该 id 的关系边 + 清理其他条目的列表型引用成员。
    门禁：必须 confirm=true 且附 reason（审计要求）；
    存在单引用 blocker（如 dataset.fetch_via 指向待删 adapter）时拒绝并列出清单，
    需先处理引用方——本工具不做级联删除。schema-snapshots 快照保留（runs/ 只增不改）。
    建议先用 kb_set_status(id, 'retired', reason) 软下线观察，再执行删除。
    审计留痕 kb/runs/tool-calls.jsonl（P6）。"""
    try:
        return json.dumps(kb_maint.kb_remove(id, reason, confirm=confirm,
                                             agent=agent, approved_by=approved_by, kb_dir=KB_DIR),
                          ensure_ascii=False)
    except kb_maint.MaintDenied as e:
        return json.dumps({"ok": False, "denied": True, "reason": str(e)}, ensure_ascii=False)
    except kb_core.KbError as e:
        return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)


@mcp.tool()
def task_list() -> str:
    """列出可执行任务模板（M4）。"""
    return json.dumps({"tasks": kb_task.task_list(kb_dir=KB_DIR)}, ensure_ascii=False)


@mcp.tool()
def task_preview(id: str, params: dict | None = None, agent: str = "unknown") -> str:
    """干跑任务：展示将执行哪些步骤、影响面与风险，返回 preview_token（G4：run 前置必调）。"""
    try:
        return json.dumps(kb_task.task_preview(id, params, agent=agent, kb_dir=KB_DIR), ensure_ascii=False)
    except (kb_core.KbError, kb_task.TaskError) as e:
        return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)


@mcp.tool()
def task_run(id: str, params: dict | None = None, preview_token: str = "",
             confirm_steps: list | None = None, agent: str = "unknown") -> str:
    """执行任务。G4：必须携带 task.preview 签发的 preview_token 与相同 params；
    G5：write 步骤需在 confirm_steps 中逐条确认；审计写 kb/runs/（P6）。"""
    try:
        return json.dumps(kb_task.task_run(id, params, preview_token, confirm_steps,
                                           agent=agent, kb_dir=KB_DIR), ensure_ascii=False)
    except kb_task.TaskDenied as e:
        return json.dumps({"ok": False, "denied": True, "reason": str(e)}, ensure_ascii=False)
    except (kb_core.KbError, kb_task.TaskError) as e:
        return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)


SERVER_MODE_ALIASES = {"server", "http", "streamable-http", "sse"}
DEFAULT_SERVER_HOST = "127.0.0.1"
DEFAULT_SERVER_PORT = 8931


def main(kb_dir: Path | str | None = None,
         mode: str | None = None,
         host: str | None = None,
         port: int | None = None) -> None:
    """启动 MCP Server。kb_dir 显式传入优先于环境变量。

    mode 取值：
      stdio（默认）          —— 单客户端 stdio 接入（原行为，完全向后兼容）。
      server / http / sse    —— 网络服务模式，多客户端经 host:port 接入同一 KB 实例。
    mode/host/port 未显式给出时依次取环境变量 KBOS_MCP_MODE / KBOS_MCP_HOST / KBOS_MCP_PORT。
    """
    global KB_DIR
    if kb_dir:
        KB_DIR = resolve_kb_dir(kb_dir)

    mode = (mode or os.environ.get("KBOS_MCP_MODE") or "stdio").strip().lower()

    if mode == "stdio":
        mcp.run()
    elif mode in SERVER_MODE_ALIASES:
        host = host or os.environ.get("KBOS_MCP_HOST") or DEFAULT_SERVER_HOST
        port = int(port or os.environ.get("KBOS_MCP_PORT") or DEFAULT_SERVER_PORT)
        mcp.settings.host = host
        mcp.settings.port = port
        transport = "sse" if mode == "sse" else "streamable-http"
        print(f"[kbos-mcp] server mode: transport={transport} http://{host}:{port}"
              f"{'/sse' if transport == 'sse' else '/mcp'}", file=sys.stderr)
        mcp.run(transport=transport)
    else:
        raise SystemExit(f"未知运行模式：{mode!r}（可选：stdio / server / sse）")


def cli() -> None:
    ap = argparse.ArgumentParser(description="kbos MCP Server (stdio / server)")
    ap.add_argument("--kb", default=None, help="kb 目录（默认 KBOS_KB_DIR 或 cwd/kb）")
    ap.add_argument("--mode", default=None,
                    help="运行模式：stdio（默认）| server（网络服务，streamable-http）| sse；"
                         "也可用环境变量 KBOS_MCP_MODE")
    ap.add_argument("--host", default=None, help="server 模式监听地址（默认 KBOS_MCP_HOST 或 127.0.0.1）")
    ap.add_argument("--port", type=int, default=None,
                    help="server 模式监听端口（默认 KBOS_MCP_PORT 或 8931）")
    args = ap.parse_args()
    main(args.kb, mode=args.mode, host=args.host, port=args.port)


def cli_server() -> None:
    """独立入口：默认以网络服务模式启动（等价 kbos-mcp --mode server）。"""
    sys.argv += ["--mode", "server"]
    cli()


if __name__ == "__main__":
    cli()
