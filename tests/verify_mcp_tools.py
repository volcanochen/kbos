# -*- coding: utf-8 -*-
"""一次性验证脚本：mcp_server 可加载、新维护工具已注册、版本号正确。"""
import asyncio
import sys

import kbos
import kbos.mcp_server as m

print("kbos version:", kbos.__version__)
print("kb_dir:", m.KB_DIR)

tools = asyncio.run(m.mcp.list_tools())
names = sorted(t.name for t in tools)
print("tools(%d):" % len(names), ", ".join(names))
assert "kb_set_status" in names, "kb_set_status 未注册"
assert "kb_remove" in names, "kb_remove 未注册"
print("OK: kb_set_status / kb_remove 已注册")
