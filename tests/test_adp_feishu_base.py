# -*- coding: utf-8 -*-
"""adp.feishu-base 单测（mock 网络层，不打真实飞书 API）。

覆盖 2026-12-17 AutoNumber 服务端过滤修正的核心行为：
1. _auton_digits 归一化规则；
2. AutoNumber is 条件归一化后服务端下推（请求体 filter 断言）；
3. 1254018 InvalidFilter 自动降级客户端过滤（meta 标记 + 结果正确）;
4. body 级错误码（HTTP200 + code!=0）显式上抛，不吞成空结果；
5. 无 filter 分页失效 record_id 去重护栏（pagination_deduped）+ list_records 补齐；
6. date（type 5）条件仍拆出客户端过滤（client_side_fields）；
7. 普通文本条件服务端下推回归。

运行：python -m unittest kbos.tests.test_adp_feishu_base -v
"""
import json
import unittest
from unittest import mock

from kbos.adapters import adp_feishu_base as adp

BASE_TOKEN = "bktFake"
TABLE_ID = "tblFake"


class _FakeResp:
    """模拟 urlopen 返回的响应（支持 with 上下文）。"""

    def __init__(self, payload, status=200):
        self._payload = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeUrlopen:
    """按 URL 分发的假 urlopen，记录全部请求（url/method/body）供断言。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, req, timeout=None):
        url = req.full_url
        body = None
        if req.data:
            body = json.loads(req.data.decode("utf-8"))
        self.calls.append({"url": url, "method": req.get_method(), "body": body})
        return _FakeResp(self.handler(url, req.get_method(), body))


def _fields_payload():
    # 测试用例编号为 AutoNumber(type 1005)，创建时间为 date(type 5)
    return {"code": 0, "data": {"items": [
        {"field_name": "测试用例编号", "type": 1005, "ui_type": "AutoNumber"},
        {"field_name": "创建时间", "type": 5},
        {"field_name": "用例名称", "type": 1},
    ]}}


def _rec(rid, auton, name="用例A"):
    return {"record_id": rid, "fields": {"测试用例编号": auton, "用例名称": name}}


def _search_payload(items, has_more=False, page_token=None):
    data = {"items": items, "has_more": has_more, "total": len(items)}
    if page_token:
        data["page_token"] = page_token
    return {"code": 0, "data": data}


def _run(fake, params):
    """公共执行：patch token 与 urlopen，跑 feishu_base_search_records。"""
    with mock.patch.object(adp, "_tenant_token",
                           return_value={"ok": True, "token": "fake"}), \
         mock.patch("kbos.adapters.adp_feishu_base.urllib.request.urlopen", fake):
        return adp.feishu_base_search_records(params, {})


class TestAutonDigits(unittest.TestCase):
    def test_normalization(self):
        self.assertEqual(adp._auton_digits("PH_TC_002001"), "002001")
        self.assertEqual(adp._auton_digits("PH_TA_000815"), "000815")
        self.assertEqual(adp._auton_digits("12"), "12")
        self.assertEqual(adp._auton_digits("PH_TC_005548 "), "005548")  # 容忍尾部空白
        self.assertIsNone(adp._auton_digits("abc"))
        self.assertIsNone(adp._auton_digits(""))


class TestAutonServerPush(unittest.TestCase):
    def test_is_full_value_normalized_and_pushed(self):
        """完整展示值 PH_TC_002001 → 归一化 002001 后进 filter，服务端命中。"""
        fake = _FakeUrlopen(lambda url, method, body: (
            _fields_payload() if method == "GET" else
            _search_payload([_rec("r1", "PH_TC_002001")])))
        res = _run(fake, {
            "base_token": BASE_TOKEN, "table_id": TABLE_ID,
            "conditions": [{"field_name": "测试用例编号", "operator": "is",
                            "value": ["PH_TC_002001"]}],
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["matched_total"], 1)
        # 请求体断言：filter conditions value 已归一化为数字串
        search_calls = [c for c in fake.calls if c["url"].endswith("/records/search")]
        self.assertEqual(len(search_calls), 1)
        cond = search_calls[0]["body"]["filter"]["conditions"][0]
        self.assertEqual(cond["value"], ["002001"])
        self.assertEqual(cond["operator"], "is")
        # meta 断言
        self.assertTrue(res["meta"]["autonumber_server_side"])
        self.assertFalse(res["meta"]["autonumber_fallback_client_side"])
        self.assertEqual(res["meta"]["autonumber_normalized"],
                         [{"field_name": "测试用例编号", "operator": "is",
                           "sent_value": "002001"}])
        self.assertNotIn("测试用例编号", res["meta"]["client_side_fields"])

    def test_range_operators_pushed(self):
        """isGreater/isLess 范围查询同样归一化下推（尾部记录定位路径）。"""
        fake = _FakeUrlopen(lambda url, method, body: (
            _fields_payload() if method == "GET" else
            _search_payload([_rec("r2", "PH_TC_005548")])))
        res = _run(fake, {
            "base_token": BASE_TOKEN, "table_id": TABLE_ID,
            "conditions": [
                {"field_name": "测试用例编号", "operator": "isGreater", "value": ["5547"]},
                {"field_name": "测试用例编号", "operator": "isLess", "value": ["5549"]},
            ],
            "conjunction": "and",
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["matched_total"], 1)
        cond = [c for c in fake.calls if c["url"].endswith("/records/search")][0]["body"]["filter"]["conditions"]
        self.assertEqual([c["value"] for c in cond], [["5547"], ["5549"]])
        self.assertTrue(res["meta"]["autonumber_server_side"])


class TestAutonFallback(unittest.TestCase):
    def test_fallback_on_1254018(self):
        """服务端拒（HTTP200+1254018）→ 降级客户端过滤，标记 meta，结果正确。"""
        state = {"search_calls": 0}

        def handler(url, method, body):
            if method == "GET":
                return _fields_payload()
            state["search_calls"] += 1
            if state["search_calls"] == 1:
                return {"code": 1254018, "msg": "InvalidFilter"}
            # 降级后无 filter 全量扫描（去重护栏路径）
            return _search_payload([_rec("r1", "PH_TC_002001"),
                                    _rec("r2", "PH_TC_009999")], has_more=False)

        fake = _FakeUrlopen(handler)
        res = _run(fake, {
            "base_token": BASE_TOKEN, "table_id": TABLE_ID,
            "conditions": [{"field_name": "测试用例编号", "operator": "is",
                            "value": ["PH_TC_002001"]}],
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["matched_total"], 1)
        self.assertEqual(res["records"][0]["fields"]["测试用例编号"], "PH_TC_002001")
        self.assertTrue(res["meta"]["autonumber_fallback_client_side"])
        self.assertFalse(res["meta"]["autonumber_server_side"])
        self.assertIn("测试用例编号", res["meta"]["client_side_fields"])

    def test_contains_operator_stays_client_side(self):
        """contains 类算符未实测服务端口径，保守留客户端（无下推请求带 auton 条件）。"""
        fake = _FakeUrlopen(lambda url, method, body: (
            _fields_payload() if method == "GET" else
            _search_payload([_rec("r1", "PH_TC_002001"), _rec("r2", "PH_TC_002002")])))
        res = _run(fake, {
            "base_token": BASE_TOKEN, "table_id": TABLE_ID,
            "conditions": [{"field_name": "测试用例编号", "operator": "contains",
                            "value": ["002001"]}],
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["matched_total"], 1)
        self.assertFalse(res["meta"]["autonumber_server_side"])
        self.assertIn("测试用例编号", res["meta"]["client_side_fields"])
        # 下推请求的 filter 不含 AutoNumber 条件（无 api_conds → 无 filter）
        for c in fake.calls:
            if c["url"].endswith("/records/search"):
                self.assertNotIn("filter", c["body"] or {})


class TestBodyErrorSurfaced(unittest.TestCase):
    def test_body_error_not_swallowed(self):
        """HTTP200 + code!=0（非 AutoNumber 场景）必须显式上抛 ok=False。"""
        fake = _FakeUrlopen(lambda url, method, body: (
            _fields_payload() if method == "GET" else
            {"code": 1254040, "msg": "NotFound Table"}))
        res = _run(fake, {
            "base_token": BASE_TOKEN, "table_id": TABLE_ID,
            "conditions": [{"field_name": "用例名称", "operator": "contains",
                            "value": ["MQTT"]}],
        })
        self.assertFalse(res["ok"])
        self.assertIn("显式上抛", res["detail"])
        self.assertIn("1254040", res["detail"])

    def test_http_error_surfaced(self):
        """HTTP 层错误（urlopen 抛 HTTPError）同样显式上抛。

        注意：_send 对 urlopen 失败有"直连兜底"，mock 必须同时封堵
        _open_direct，否则兜底会真连 open.feishu.cn（测试期禁止外联）。"""
        import io
        import urllib.error

        def raise_http_error(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 400, "field validation failed", {},
                io.BytesIO(b"bad filter"))

        with mock.patch.object(adp, "_tenant_token",
                               return_value={"ok": True, "token": "fake"}), \
             mock.patch("kbos.adapters.adp_feishu_base.urllib.request.urlopen",
                        raise_http_error), \
             mock.patch.object(adp, "_open_direct", raise_http_error):
            res = adp.feishu_base_search_records({
                "base_token": BASE_TOKEN, "table_id": TABLE_ID,
                "conditions": [{"field_name": "用例名称", "operator": "is",
                                "value": ["x"]}],
            }, {})
        self.assertFalse(res["ok"])
        self.assertIn("HTTP400", res["detail"])


class TestSendRetry(unittest.TestCase):
    """2026-12-18 快照任务 tasks 通道事故回归：TLS 握手超时等瞬态网络错误
    必须自动重试（默认通道→直连交替），不得单次失败即整通道 ok:false。"""

    def test_transient_timeout_then_direct_success(self):
        """urlopen 握手超时 → 直连兜底命中，结果正常返回。"""
        ok_resp = _FakeResp({"code": 0, "data": {"items": [
            {"record_id": "r1", "fields": {}}]}})
        calls = {"urlopen": 0, "direct": 0}

        def flaky_urlopen(req, timeout=None):
            calls["urlopen"] += 1
            raise TimeoutError("The handshake operation timed out")

        class _FakeConn:
            def getresponse(self):
                return ok_resp

        def direct_ok(req, timeout):
            """首轮直连也超时，第二轮命中——覆盖跨轮重试路径。"""
            calls["direct"] += 1
            if calls["direct"] == 1:
                raise TimeoutError("The handshake operation timed out")
            return _FakeConn()

        with mock.patch.object(adp, "_tenant_token",
                               return_value={"ok": True, "token": "fake"}), \
             mock.patch("kbos.adapters.adp_feishu_base.urllib.request.urlopen",
                        flaky_urlopen), \
             mock.patch.object(adp, "_open_direct", direct_ok), \
             mock.patch.object(adp.time, "sleep"):
            res = adp.feishu_base_list_records(
                {"base_token": BASE_TOKEN, "table_id": TABLE_ID}, {})
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["records"]), 1)
        self.assertEqual(calls["urlopen"], 2)   # 第 2 轮重试命中
        self.assertEqual(calls["direct"], 2)    # 每轮都有直连兜底

    def test_persistent_failure_raises_after_retries(self):
        """两路持续超时 → 重试用尽后显式上抛（由调用方包装成 ok:false+连接失败）。"""
        def always_timeout(req, timeout=None):
            raise TimeoutError("The handshake operation timed out")

        def direct_timeout(req, timeout):
            raise TimeoutError("The handshake operation timed out")

        with mock.patch.object(adp, "_tenant_token",
                               return_value={"ok": True, "token": "fake"}), \
             mock.patch("kbos.adapters.adp_feishu_base.urllib.request.urlopen",
                        always_timeout), \
             mock.patch.object(adp, "_open_direct", direct_timeout), \
             mock.patch.object(adp.time, "sleep"):
            res = adp.feishu_base_list_records(
                {"base_token": BASE_TOKEN, "table_id": TABLE_ID}, {})
        self.assertFalse(res["ok"])
        self.assertIn("连接失败", res["detail"])
        self.assertIn("handshake", res["detail"])


class TestDedupGuard(unittest.TestCase):
    def test_pagination_deduped_and_completion(self):
        """无 filter 时 page_token 失效（重复页）→ 去重截断 + list_records 补齐。"""
        dup_page = [_rec("r1", "PH_TC_000001"), _rec("r2", "PH_TC_000002")]

        def handler(url, method, body):
            if method == "GET":
                if "/records?" in url:
                    return {"code": 0, "data": {"items": [], "has_more": False}}
                return _fields_payload()
            # search：永远重复返回同页（page_token 失效）
            return _search_payload(dup_page, has_more=True, page_token="tok")

        fake = _FakeUrlopen(handler)
        res = _run(fake, {"base_token": BASE_TOKEN, "table_id": TABLE_ID,
                          "conditions": []})
        self.assertTrue(res["ok"])
        self.assertEqual(res["matched_total"], 2)  # 去重后不重复计数
        self.assertTrue(res["meta"]["pagination_deduped"])


class TestDateSplitAndTextPush(unittest.TestCase):
    def test_date_condition_split_client_side(self):
        """date(type 5) 条件拆出客户端：API 侧无 filter，client_side_fields 标注。"""
        rec = {"record_id": "r1",
               "fields": {"创建时间": 1767225600000}}  # 2026-01-01（ms）
        fake = _FakeUrlopen(lambda url, method, body: (
            _fields_payload() if method == "GET" else
            _search_payload([rec])))
        res = _run(fake, {
            "base_token": BASE_TOKEN, "table_id": TABLE_ID,
            "conditions": [{"field_name": "创建时间", "operator": "isGreater",
                            "value": ["2025-12-31"]}],
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["matched_total"], 1)
        self.assertTrue(res["meta"]["date_filtered_client_side"])
        self.assertIn("创建时间", res["meta"]["client_side_fields"])
        for c in fake.calls:
            if c["url"].endswith("/records/search"):
                self.assertNotIn("filter", c["body"] or {})

    def test_text_condition_pushed_regression(self):
        """普通文本条件服务端下推回归：filter 原样透传，只回匹配行。"""
        fake = _FakeUrlopen(lambda url, method, body: (
            _fields_payload() if method == "GET" else
            _search_payload([_rec("r1", "PH_TC_002001", name="MQTT 连接测试")])))
        res = _run(fake, {
            "base_token": BASE_TOKEN, "table_id": TABLE_ID,
            "conditions": [{"field_name": "用例名称", "operator": "contains",
                            "value": ["MQTT"]}],
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["matched_total"], 1)
        cond = [c for c in fake.calls if c["url"].endswith("/records/search")][0]["body"]["filter"]["conditions"][0]
        self.assertEqual(cond, {"field_name": "用例名称", "operator": "contains",
                                "value": ["MQTT"]})
        self.assertEqual(res["meta"]["client_side_fields"], [])
        self.assertFalse(res["meta"]["pagination_deduped"])


if __name__ == "__main__":
    unittest.main()
