# -*- coding: utf-8 -*-
"""adp.feishu-base —— 飞书多维表格（Base）取数适配器（M3，只读）。

认证：凭据为自建应用的 App ID + App Secret，从环境变量注入（凭据本体不落盘）：
    FEISHU_APP_ID / FEISHU_APP_SECRET
每次调用用其换取 tenant_access_token 并在进程内缓存（提前 60s 过期自动刷新）。
auth_ref 仅作记录用途（env://FEISHU_APP_ID,env://FEISHU_APP_SECRET）。
实现走飞书开放 API 标准域：
    POST /open-apis/auth/v3/tenant_access_token/internal
    GET  /open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/records
    GET  /open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/fields
"""
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request

HOST = "https://open.feishu.cn"   # 飞书开放 API 标准域（Base token 全局唯一，不受自建域影响）

# 进程内 token 缓存：{token, expires_at}
_token_cache = {"token": None, "expires_at": 0.0}


def _open_direct(req: "urllib.request.Request", timeout: int):
    """经 http.client 直连（绕开 urllib 的代理机制——本机代理变量可能指向
    不可达的本地代理；open.feishu.cn 为外网域名，直连可达）。"""
    u = urllib.parse.urlparse(req.full_url)
    conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout)
    path = u.path + ("?" + u.query if u.query else "")
    headers = dict(req.header_items())
    body = req.data
    conn.request(req.get_method(), path, body=body, headers=headers)
    return conn


def _send(req, timeout: int):
    """先走系统默认（兼容确需代理的网络），失败则直连兜底。返回 response 上下文。"""
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError):
        return _open_direct(req, timeout).getresponse()


def _post_json(url: str, payload: dict, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, method="POST",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        resp = _send(req, timeout)
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            return {"ok": True, "status": resp.status, "body": json.loads(raw)}
        except json.JSONDecodeError:
            return {"ok": False, "status": resp.status,
                    "detail": f"响应非 JSON（可能网关/登录页拦截）：{raw[:150]}"}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        return {"ok": False, "status": e.code, "detail": f"HTTP {e.code}: {detail}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"ok": False, "status": None, "detail": f"连接失败：{e}"}


def _request(url: str, token: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, method="GET", headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=utf-8",
    })
    try:
        resp = _send(req, timeout)
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            return {"ok": True, "status": resp.status, "body": json.loads(raw)}
        except json.JSONDecodeError:
            return {"ok": False, "status": resp.status,
                    "detail": f"响应非 JSON（可能网关/登录页拦截）：{raw[:150]}"}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        return {"ok": False, "status": e.code, "detail": f"HTTP {e.code}: {detail}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"ok": False, "status": None, "detail": f"连接失败：{e}"}


def _tenant_token(ctx: dict) -> dict:
    """用 FEISHU_APP_ID/FEISHU_APP_SECRET 换取 tenant_access_token（带缓存）。"""
    import os
    env = ctx.get("env", os.environ)
    app_id = env.get("FEISHU_APP_ID")
    app_secret = env.get("FEISHU_APP_SECRET")
    if not app_id or not app_secret:
        return {"ok": False, "status": "no_credentials",
                "detail": "凭据未注入：请配置环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET"}
    if _token_cache["token"] and time.time() < _token_cache["expires_at"]:
        return {"ok": True, "token": _token_cache["token"]}
    r = _post_json(f"{HOST}/open-apis/auth/v3/tenant_access_token/internal",
                   {"app_id": app_id, "app_secret": app_secret})
    if not r["ok"]:
        return {"ok": False, "status": r.get("status"), "detail": f"换取 token 失败：{r.get('detail')}"}
    body = r["body"]
    if body.get("code") != 0:
        return {"ok": False, "status": body.get("code"),
                "detail": f"换取 token 失败：code={body.get('code')} msg={body.get('msg')}"}
    _token_cache["token"] = body["tenant_access_token"]
    _token_cache["expires_at"] = time.time() + max(body.get("expire", 7200) - 60, 60)
    return {"ok": True, "token": _token_cache["token"]}


def feishu_base_list_records(params: dict, ctx: dict) -> dict:
    """params: {base_token, table_id, page_size?, page_token?}
    返回 records 列表（现取现用，不落盘）。
    page_size 默认取飞书单页上限 500：配合 kb_data 自动分页护栏（20 次）
    可覆盖 1 万条，避免小页默认值触发护栏误截断（2026-12-15 测试活动表
    420 条封顶事故：默认 20 条/页 × 20 次翻页 = 420，表尾记录被静默截断）。"""
    t = _tenant_token(ctx)
    if not t["ok"]:
        return t
    url = (f"{HOST}/open-apis/bitable/v1/apps/{params['base_token']}"
           f"/tables/{params['table_id']}/records"
           f"?page_size={params.get('page_size', 500)}")
    if params.get("page_token"):
        url += f"&page_token={params['page_token']}"
    r = _request(url, t["token"])
    if not r["ok"]:
        return r
    data = r["body"].get("data") or {}
    return {"ok": True, "records": data.get("items") or [],
            "page_token": data.get("page_token"),
            "has_more": data.get("has_more", False),
            "meta": {"fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}}


def feishu_base_search_records(params: dict, ctx: dict) -> dict:
    """带过滤条件的记录查询（Feishu records/search POST API，只读）。
    params: {base_token, table_id,
             conditions: [{field_name, operator, value}],  # operator: is/isNot/contains/
                                                           # isEmpty/isNotEmpty/isGreater/isLess...
             conjunction?: "and"|"or", page_size?, auth_ref?}
    注意：飞书 search API 对以下字段过滤会静默返回 0：
    - date 字段（type 5）：条件拆出，客户端过滤
    - AutoNumber 编号字段（type 1005）：条件拆出，客户端过滤
      （2026-12-14 实锤：`测试UID is PH_TA_000815`、`任务id is ...` 均静默返 0）
    本实现将上述条件拆出，API 只带其余条件并分页取回，在客户端过滤。"""
    t = _tenant_token(ctx)
    if not t["ok"]:
        return t
    conds = params.get("conditions") or []
    page_size = int(params.get("page_size", 20))

    # 识别 date（type 5）/AutoNumber（type 1005）字段，拆分条件
    date_fields, auton_fields = set(), set()
    if conds:
        fr = feishu_base_list_fields({"base_token": params["base_token"],
                                     "table_id": params["table_id"]}, ctx)
        if fr.get("ok"):
            for f in fr.get("fields", []):
                if f.get("type") == 5:
                    date_fields.add(f["field_name"])
                elif f.get("type") == 1005 or f.get("ui_type") == "AutoNumber":
                    auton_fields.add(f["field_name"])
    client_fields = date_fields | auton_fields
    deduped = False
    date_conds = [c for c in conds if c.get("field_name") in date_fields]
    auton_conds = [c for c in conds if c.get("field_name") in auton_fields]
    api_conds = [c for c in conds if c.get("field_name") not in client_fields]

    def _search(conds_, page_token=None, size=500):
        body = {"page_size": size}
        if conds_:  # 空条件带 filter 会被飞书静默返回 0 条
            body["filter"] = {"conjunction": params.get("conjunction", "and"),
                              "conditions": conds_}
        if page_token:
            body["page_token"] = page_token
        url = (f"{HOST}/open-apis/bitable/v1/apps/{params['base_token']}"
               f"/tables/{params['table_id']}/records/search")
        req = urllib.request.Request(url, method="POST",
                                     data=json.dumps(body).encode("utf-8"),
                                     headers={"Authorization": f"Bearer {t['token']}",
                                              "Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = (json.loads(resp.read().decode("utf-8", errors="replace")).get("data") or {})
            return data
        except urllib.error.HTTPError as e:
            return {"_error": f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:200]}"}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return {"_error": f"连接失败：{e}"}

    if not api_conds:
        # 全部条件都拆到客户端（date/AutoNumber）或无条件时，API 侧无 filter。
        # 注意不能退回 list_records：列表 API 会把富文本字段压成纯文本，丢内嵌
        # 链接（关联台区缺陷表 等字段依赖 search 分段，2026-12-15 实锤）。
        # search 无 filter 时 page_token 可能失效（每页重复返回同前 500 条，
        # 2026-12-14），用 record_id 去重护栏：检测到重复页即截断并标记。
        records, has_more, page_token = [], True, None
        seen_ids = set()
        deduped = False
        while has_more and len(records) < 2000:
            data = _search(None, page_token)
            if "_error" in data:
                return {"ok": False, "detail": data["_error"]}
            page_items = data.get("items") or []
            new_items = [it for it in page_items if it.get("record_id") not in seen_ids]
            if page_items and not new_items:
                deduped = True  # page_token 失效：重复返回，截断
                break
            for it in new_items:
                seen_ids.add(it.get("record_id"))
            records += new_items
            has_more, page_token = data.get("has_more"), data.get("page_token")
        if deduped and len(records) < 2000:
            # search 分页失效截断后，用 list_records 补齐尾部（列表 API 分页稳定，
            # 但富文本内嵌链接会丢——仅影响补齐部分，已在 meta 标注）
            p, lr_has_more = {"base_token": params["base_token"],
                              "table_id": params["table_id"], "page_size": 500}, True
            while lr_has_more and len(records) < 2000:
                lr = feishu_base_list_records(p, ctx)
                if not lr.get("ok"):
                    break
                for it in lr.get("records") or []:
                    if it.get("record_id") not in seen_ids:
                        seen_ids.add(it.get("record_id"))
                        records.append(it)
                p["page_token"] = lr.get("page_token")
                lr_has_more = bool(lr.get("has_more")) and p["page_token"]
    else:
        data = _search(api_conds)
        if "_error" in data:
            return {"ok": False, "detail": data["_error"]}
        records, has_more, page_token = data.get("items") or [], data.get("has_more"), data.get("page_token")
        # 分页取全（上限 2000 条），供客户端日期过滤
        while has_more and page_token and len(records) < 2000:
            data = _search(api_conds, page_token)
            if "_error" in data:
                break
            records += data.get("items") or []
            has_more, page_token = data.get("has_more"), data.get("page_token")

    if date_conds:
        records = [r for r in records
                   if _match_dates(r.get("fields") or {}, date_conds)]
    if auton_conds:
        records = [r for r in records
                   if _match_auton(r.get("fields") or {}, auton_conds)]

    return {"ok": True, "records": records[:page_size] if page_size < len(records) else records,
            "matched_total": len(records),
            "has_more": len(records) > page_size,
            "meta": {"fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                     "date_filtered_client_side": bool(date_conds),
                     "client_side_fields": sorted(client_fields) if client_fields else [],
                     "pagination_deduped": bool(deduped)}}


def _auton_text(v) -> str:
    """把字段值渲染成比对用字符串（含富文本/字典结构）。"""
    if isinstance(v, list):
        return " ".join(_auton_text(x) for x in v)
    if isinstance(v, dict):
        return str(v.get("text") or v.get("value") or v.get("name") or "")
    return str(v or "")


def _match_auton(fields: dict, auton_conds: list) -> bool:
    """客户端 AutoNumber 条件匹配：is→全等、isNot→取反、contains→子串。"""
    ok = True
    for c in auton_conds:
        raw = fields.get(c["field_name"])
        if raw is None:
            ok = False
            break
        text = _auton_text(raw).strip()
        cv = c.get("value")
        vals = [str(x).strip() for x in cv] if isinstance(cv, list) else [str(cv or "").strip()]
        op = c.get("operator")
        if op == "is":
            ok = text in vals
        elif op == "isNot":
            ok = text not in vals
        elif op == "contains":
            ok = any(v in text for v in vals if v)
        elif op == "notContains":
            ok = all(v not in text for v in vals if v)
        else:  # 其余算符不支持客户端匹配，放行
            ok = True
        if not ok:
            break
    return ok


def _to_ms(v) -> float | None:
    """把条件值转为毫秒时间戳（支持 ms 数字/字符串、YYYY-MM-DD）。"""
    import datetime
    try:
        n = float(v)
        return n if n > 1e11 else n * 1000  # 秒 → ms
    except (ValueError, TypeError):
        pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return time.mktime(time.strptime(str(v), fmt)) * 1000
        except ValueError:
            continue
    return None


def _match_dates(fields: dict, date_conds: list) -> bool:
    """客户端日期条件匹配。字段值可能是 ms(int/str) 或 {'value': ...}。"""
    import datetime
    ok = True
    for c in date_conds:
        raw = fields.get(c["field_name"])
        if raw is None:
            ok = False
            break
        if isinstance(raw, dict):
            raw = raw.get("value") or raw.get("timestamp")
        try:
            vms = float(raw)
            if vms < 1e11:
                vms *= 1000
        except (ValueError, TypeError):
            ok = False
            break
        limit = _to_ms(c.get("value", [None])[0] if c.get("value") else None)
        if limit is None:
            continue
        op = c.get("operator")
        if op == "isGreater":
            ok &= vms > limit
        elif op == "isGreaterEqual":
            ok &= vms >= limit
        elif op == "isLess":
            ok &= vms < limit
        elif op == "isLessEqual":
            ok &= vms <= limit
        elif op == "is":
            # 同一天即视为相等
            d1 = datetime.datetime.fromtimestamp(vms / 1000).date()
            d2 = datetime.datetime.fromtimestamp(limit / 1000).date()
            ok &= d1 == d2
        else:
            ok = False
            break
        if not ok:
            break
    return ok


def feishu_base_list_tables(params: dict, ctx: dict) -> dict:
    """列出 Base 下全部数据表（GET /bitable/v1/apps/{base_token}/tables，只读分页取全）。
    params: {base_token, page_size?}
    返回 {ok, tables: [{table_id, name}], total}。供集合类 dataset（如活动记录表族）
    枚举同族表与 kb_healthcheck 覆盖面核对。"""
    t = _tenant_token(ctx)
    if not t["ok"]:
        return t
    tables, page_token = [], None
    for _ in range(50):  # 分页上限保护：单 Base 最多 5000 页不可能，50 页×100 足够
        url = (f"{HOST}/open-apis/bitable/v1/apps/{params['base_token']}/tables"
               f"?page_size={params.get('page_size', 100)}")
        if page_token:
            url += f"&page_token={page_token}"
        r = _request(url, t["token"])
        if not r["ok"]:
            return r
        data = r["body"].get("data") or {}
        tables += [{"table_id": it.get("table_id"), "name": it.get("name")}
                   for it in (data.get("items") or [])]
        if not data.get("has_more") or not data.get("page_token"):
            break
        page_token = data["page_token"]
    return {"ok": True, "tables": tables, "total": len(tables),
            "meta": {"fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}}


def feishu_base_list_fields(params: dict, ctx: dict) -> dict:
    """params: {base_token, table_id}。供 healthcheck 做 schema 比对。"""
    t = _tenant_token(ctx)
    if not t["ok"]:
        return t
    url = (f"{HOST}/open-apis/bitable/v1/apps/{params['base_token']}"
           f"/tables/{params['table_id']}/fields?page_size=100")
    r = _request(url, t["token"])
    if not r["ok"]:
        return r
    items = (r["body"].get("data") or {}).get("items") or []
    return {"ok": True, "fields": items}


def feishu_base_rename_table(params: dict, ctx: dict) -> dict:
    """重命名 Base 内数据表（PATCH /bitable/v1/apps/{app_token}/tables/{table_id}，写操作）。
    params: {base_token, table_id, new_name}
    仅允许"补【TA号】前缀"类改名：新名必须包含旧名主体（防误改其他表）。"""
    t = _tenant_token(ctx)
    if not t["ok"]:
        return t
    import re as _re
    old_core = _re.sub(r"【[^】]*】\s*", "", params.get("old_name") or "")
    new_name = params.get("new_name") or ""
    if old_core and old_core not in new_name:
        return {"ok": False, "status": "rename_guard",
                "detail": f"改名保护：新名必须包含旧名主体（去掉【TA号】前缀后的「{old_core}」）"}
    req = urllib.request.Request(
        f"{HOST}/open-apis/bitable/v1/apps/{params['base_token']}/tables/{params['table_id']}",
        method="PATCH",
        data=json.dumps({"name": new_name}).encode("utf-8"),
        headers={"Authorization": f"Bearer {t['token']}",
                 "Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        if body.get("code") != 0:
            return {"ok": False, "status": body.get("code"), "detail": f"code={body.get('code')} msg={body.get('msg')}"}
        return {"ok": True, "table_id": params["table_id"], "name": (body.get("data") or {}).get("name"),
                "meta": {"renamed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "detail": f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:200]}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"ok": False, "status": None, "detail": f"连接失败：{e}"}


def feishu_base_update_record(params: dict, ctx: dict) -> dict:
    """更新单条记录的指定字段（PUT /bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}，写操作）。
    params: {base_token, table_id, record_id, fields: {字段名: 值}}
    仅支持文本/超链接字段：值为字符串或 {link, text} 列表。"""
    t = _tenant_token(ctx)
    if not t["ok"]:
        return t
    req = urllib.request.Request(
        f"{HOST}/open-apis/bitable/v1/apps/{params['base_token']}"
        f"/tables/{params['table_id']}/records/{params['record_id']}",
        method="PUT",
        data=json.dumps({"fields": params["fields"]}).encode("utf-8"),
        headers={"Authorization": f"Bearer {t['token']}",
                 "Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        if body.get("code") != 0:
            return {"ok": False, "status": body.get("code"), "detail": f"code={body.get('code')} msg={body.get('msg')}"}
        return {"ok": True, "record_id": params["record_id"],
                "meta": {"updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "detail": f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:200]}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"ok": False, "status": None, "detail": f"连接失败：{e}"}


def healthcheck(ctx: dict) -> dict:
    import os
    env = ctx.get("env", os.environ)
    ok = bool(env.get("FEISHU_APP_ID")) and bool(env.get("FEISHU_APP_SECRET"))
    return {"adapter": "adp.feishu-base",
            "status": "ok" if ok else "degraded",
            "detail": "" if ok
                      else "凭据未注入（FEISHU_APP_ID/FEISHU_APP_SECRET），无法现取数据"}
