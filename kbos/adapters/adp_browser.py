# -*- coding: utf-8 -*-
"""adp.browser —— 网页取数适配器（M3 骨架）。

目标：只有网页没有 API 的内网系统，按 locator.selector_hint 抓表格。
实现依赖 Playwright + 内网可达性；本机环境未就绪前所有动作返回明确降级，
healthcheck 返回 broken 以便 kb_healthcheck 将对应 dataset 标 stale。
"""


def _not_ready(dataset_id: str = "") -> dict:
    return {"ok": False, "status": "not_ready",
            "detail": "adp.browser 依赖 Playwright 与内网可达性，环境未就绪；"
                      "如需取数请先配置浏览器环境（M3 后续或人工取数）"}


def browser_fetch_table(params: dict, ctx: dict) -> dict:
    """params: {url, selector_hint?, dataset_id?}"""
    return _not_ready(params.get("dataset_id", ""))


def healthcheck(ctx: dict) -> dict:
    return {"adapter": "adp.browser", "status": "broken",
            "detail": "Playwright/内网未就绪，依赖此 adapter 的 dataset 应标 stale"}
