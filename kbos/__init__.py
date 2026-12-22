# -*- coding: utf-8 -*-
"""kbos —— 知识库管理内核。

框架仓（第三层）：知识的管理者，不是知识的所有者。
知识本体在应用仓的 kb/ 目录，通过 KBOS_KB_DIR 环境变量或显式 kb_dir 参数指向。

kb 目录解析优先级：
  1. 显式 kb_dir 参数（各函数均支持）
  2. 环境变量 KBOS_KB_DIR（应用入口 serve.py 在 import kbos 前设置）
  3. 当前工作目录下的 kb/（兼容 CLI 直接运行）
"""
import os
from pathlib import Path

__version__ = "0.1.4"


def resolve_kb_dir(explicit: Path | str | None = None) -> Path:
    """解析 kb 目录。显式参数 > 环境变量 KBOS_KB_DIR > cwd/kb。"""
    if explicit:
        return Path(explicit)
    env = os.environ.get("KBOS_KB_DIR")
    if env:
        return Path(env)
    return Path.cwd() / "kb"
