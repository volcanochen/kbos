# -*- coding: utf-8 -*-
"""adp.local-file —— 本地文件只读适配器（M3）。

用途：读取 KB 已登记的本机文件源（source kind=file），如 test-knowledge 目录。
安全约束（fail-closed，与 url_router 全量管控同口径）：
  1. 沙箱根 = locator.url_match.path_prefix（KB 登记，Agent 不可篡改调用参数绕过——
     url_match 与 url 同在 dataset locator，由 data_fetch 原样下发）；
  2. 未登记 url_match.path_prefix 的调用一律拒绝（不给 "读本机任意文件" 的口子）；
  3. 仅 readonly 动作，写盘不存在。

返回口径与 adp.http 对齐：content_preview 只带前 2000 字，不落盘本体（P1）。
"""
import os
from pathlib import Path

_PREVIEW_CHARS = 2000


def _norm(p: str) -> str:
    """本地路径归一化：file:// 剥离、反斜杠转正斜杠、去尾部多余斜杠比较用 casefold。"""
    s = str(p or "").strip()
    if s.lower().startswith("file:///"):
        s = s[8:]
    elif s.lower().startswith("file://"):
        s = s[7:]
    return s.replace("\\", "/")


def _within(root: str, target: str) -> bool:
    """casefold 比较，规避 Windows 大小写不敏感导致的越权绕过。"""
    r, t = _norm(root).rstrip("/").casefold(), _norm(target).casefold()
    return t == r or t.startswith(r + "/")


def _sandbox(params: dict) -> tuple[str, str]:
    """从 params 提取 (沙箱根, 目标路径)。根缺失或目标越界均拒绝。"""
    um = params.get("url_match") or {}
    root = um.get("path_prefix") if isinstance(um, dict) else None
    if not root:
        raise PermissionError(
            "未登记 locator.url_match.path_prefix（沙箱根缺失），"
            "本地文件适配器拒绝访问；请先在 KB 补登记 url_match")
    target = params.get("url") or params.get("dir") or root
    if not _within(root, target):
        raise PermissionError(
            f"路径越界：{params.get('url') or params.get('dir')} 不在登记目录 {root} 内")
    return root, _norm(target)


def file_ls(params: dict, ctx: dict) -> dict:
    """params: {url | dir, url_match}。列沙箱目录，返回 entries[{name,isDir,size}]。"""
    try:
        _, d = _sandbox(params)
    except PermissionError as e:
        return {"ok": False, "detail": str(e)}
    p = Path(d if d.endswith("/") or d.endswith("\\") or Path(d).is_dir() else d)
    if not p.exists():
        return {"ok": False, "detail": f"目录不存在：{d}"}
    if p.is_file():
        entries = [{"name": p.name, "isDir": False, "size": p.stat().st_size}]
    else:
        entries = [{"name": c.name, "isDir": c.is_dir(),
                    "size": c.stat().st_size if c.is_file() else None}
                   for c in sorted(p.iterdir())]
    return {"ok": True, "dir": _norm(params.get("dir") or params.get("url") or _norm(params.get("url_match", {}).get("path_prefix", ""))),
            "entries": entries}


def file_read(params: dict, ctx: dict) -> dict:
    """params: {url, url_match}。读沙箱内文件，返回 ok/size/content_preview（前 2000 字）。"""
    try:
        _, f = _sandbox(params)
    except PermissionError as e:
        return {"ok": False, "detail": str(e)}
    p = Path(f)
    if not p.exists():
        return {"ok": False, "detail": f"文件不存在：{f}"}
    if not p.is_file():
        return {"ok": False, "detail": f"不是文件（目录请用 file_ls）：{f}"}
    size = p.stat().st_size
    try:
        head = p.read_text(encoding="utf-8", errors="replace")[:_PREVIEW_CHARS]
    except OSError as e:
        return {"ok": False, "detail": f"读取失败：{e}"}
    return {"ok": True, "path": f, "size": size,
            "content_preview": head,
            "preview_truncated": size > _PREVIEW_CHARS}


def healthcheck(ctx: dict, kb_dir=None) -> dict:
    # 无固定目标：由 healthcheck 任务按各 dataset locator 逐个调用 file_ls 校验
    return {"adapter": "adp.local-file", "status": "ok",
            "detail": "无状态只读适配器，按 dataset locator 逐个校验"}
