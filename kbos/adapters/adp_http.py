# -*- coding: utf-8 -*-
"""adp.http —— 通用 REST/HTTP 取数适配器（M3，只读）。

认证：auth_ref=env://VAR_NAME 时，从环境变量取 token，
以 `Authorization: Bearer <token>` 头携带（凭据不落盘）。
auth_ref=envbasic://VAR_NAME 时，环境变量值格式为 "user:password/token"，
以 `Authorization: Basic base64(user:pass)` 头携带（Jenkins API Token 即此方式）。
"""
import json
import urllib.error
import urllib.request


def _headers(ctx: dict, auth_ref: str | None) -> dict:
    h = {"User-Agent": "test-brain-adp-http/0.1"}
    if auth_ref and str(auth_ref).startswith("env://"):
        import os
        var = str(auth_ref).split("env://", 1)[1]
        tok = ctx.get("env", os.environ).get(var)
        if tok:
            h["Authorization"] = f"Bearer {tok}"
    elif auth_ref and str(auth_ref).startswith("envbasic://"):
        import base64
        import os
        var = str(auth_ref).split("envbasic://", 1)[1]
        pair = ctx.get("env", os.environ).get(var)
        if pair:
            b64 = base64.b64encode(pair.encode("utf-8")).decode("ascii")
            h["Authorization"] = f"Basic {b64}"
    return h


def _get(url: str, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return {"ok": True, "status": resp.status,
                    "content_type": resp.headers.get("Content-Type", "")}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "detail": f"HTTP {e.code}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"ok": False, "status": None, "detail": f"连接失败：{e}"}


def http_get(params: dict, ctx: dict) -> dict:
    """params: {url, auth_ref?, timeout?}。返回 ok/status/preview（前 2000 字，不落盘）。"""
    url = params.get("url")
    if not url:
        return {"ok": False, "detail": "缺少 url"}
    r = _get(url, _headers(ctx, params.get("auth_ref")), int(params.get("timeout", 15)))
    return r


def healthcheck(ctx: dict, kb_dir=None) -> dict:
    # adp.http 无固定目标，由 healthcheck 任务针对具体 dataset locator 调用
    return {"adapter": "adp.http", "status": "ok",
            "detail": "无状态适配器，按 locator 逐个校验"}
