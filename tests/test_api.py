"""接口层的重试/退避/解析：把网络换掉，只验决策逻辑。

这些分支以前一行测试都没有（api.py 覆盖率 29%），退避改错也没人拦。
"""

import http.client
import json
import time
import unittest
import urllib.error
from unittest.mock import patch

from favsentinel import api


def _client() -> api.Client:
    return api.Client(limiter=api.RateLimiter(0.0, 0.0), timeout=1)


class CallRetryTests(unittest.TestCase):
    def _call(self, client, responses, **kwargs):
        responses = list(responses)
        calls = []

        def fake_raw(url, params=None):
            calls.append(url)
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        client._raw = fake_raw
        with patch.object(api.time, "sleep") as slept:
            try:
                result = client._call("https://example/x", **kwargs)
            finally:
                self.calls = calls
                self.slept = slept
        return result

    def test_单次412只罚一次_不睡_立刻抛不可重试(self):
        limiter = api.RateLimiter(0.0, 0.0)
        client = api.Client(limiter=limiter)
        calls = []

        def fake_raw(url, params=None):
            calls.append(url)
            return (412, b"", None)

        client._raw = fake_raw
        started = time.monotonic()
        with patch.object(limiter, "penalize", wraps=limiter.penalize) as penalized:
            with self.assertRaises(api.ApiError) as ctx:
                client._call("https://example/x")
        elapsed = time.monotonic() - started
        self.assertEqual(ctx.exception.code, 412)
        self.assertFalse(ctx.exception.retryable, "风控立刻交还上层，别在单次调用里重试")
        self.assertIn("风控", str(ctx.exception))
        self.assertEqual(len(calls), 1, "单次 412 不许在调用内重试")
        self.assertEqual(penalized.call_count, 1, "风控只罚一次")
        self.assertLess(elapsed, 5, f"单次 412 阻塞了 {elapsed:.1f} 秒")

    def test_风控业务码_352也只罚一次立刻抛(self):
        body = json.dumps({"code": -352, "message": "风控"}).encode()
        limiter = api.RateLimiter(0.0, 0.0)
        client = api.Client(limiter=limiter)
        calls = []

        def fake_raw(url, params=None):
            calls.append(url)
            return (200, body, None)

        client._raw = fake_raw
        started = time.monotonic()
        with patch.object(limiter, "penalize", wraps=limiter.penalize) as penalized:
            with self.assertRaises(api.ApiError) as ctx:
                client._call("https://example/x")
        self.assertEqual(ctx.exception.code, -352)
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(len(calls), 1)
        self.assertEqual(penalized.call_count, 1)
        self.assertLess(time.monotonic() - started, 5)

    def test_服务端5xx保留有限重试(self):
        with self.assertRaises(api.ApiError) as ctx:
            self._call(_client(), [(503, b"", None)] * 3)
        self.assertEqual(ctx.exception.code, 503)
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(len(self.calls), 3, "服务端故障值得有限重试")

    def test_业务错误码不重试(self):
        # -404「没有这个资源」才是永久失败：不重试，scan 才会计入「读不到」
        body = json.dumps({"code": -404, "message": "啥都木有"}).encode()
        with self.assertRaises(api.ApiError) as ctx:
            self._call(_client(), [(200, body, None)])
        self.assertEqual(ctx.exception.code, -404)
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(len(self.calls), 1, "接口明确说不行就别再试")

    def test_未登录服务端忙都算临时失败(self):
        """这些码记成永久，一次登录过期就会把整张守望列表停掉（见 store.FAIL_LIMIT）。"""
        for code in (-101, -504, -509):
            body = json.dumps({"code": code, "message": "x"}).encode()
            with self.assertRaises(api.ApiError) as ctx:
                self._call(_client(), [(200, body, None)] * 3)
            self.assertEqual(ctx.exception.code, code)
            self.assertTrue(ctx.exception.retryable, f"code={code} 应当临时失败")

    def test_风控业务码不可重试(self):
        """风控不让上层叠重试（scan 另有 RISK_CODES 排除，不计入连续失败）。"""
        body = json.dumps({"code": -352, "message": "x"}).encode()
        with self.assertRaises(api.ApiError) as ctx:
            self._call(_client(), [(200, body, None)])
        self.assertEqual(ctx.exception.code, -352)
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(len(self.calls), 1, "风控不在单次调用里重试")

    def test_网络错误重试后抛网络错误(self):
        err = urllib.error.URLError("连接被拒")
        with self.assertRaises(api.ApiError) as ctx:
            self._call(_client(), [err, err, err])
        self.assertIn("网络错误", str(ctx.exception))
        self.assertTrue(ctx.exception.retryable)

    def test_expect_ok_False_时业务码原样返回(self):
        body = json.dumps({"code": -101, "data": {"isLogin": False}}).encode()
        payload = self._call(_client(), [(200, body, None)], expect_ok=False)
        self.assertEqual(payload["code"], -101)

    def test_最后一次5xx不再睡也不再罚共享限流器(self):
        limiter = api.RateLimiter(0.0, 0.0)
        client = api.Client(limiter=limiter)
        client._raw = lambda url, params=None: (503, b"", None)
        with patch.object(api.time, "sleep") as slept, \
             patch.object(limiter, "penalize") as penalized:
            with self.assertRaises(api.ApiError):
                client._call("https://example/x")
        self.assertEqual(slept.call_count, 0, "5xx 只经限流器退避，不叠加 sleep")
        self.assertEqual(penalized.call_count, 2, "最后一次抛错前别把限流器冻 90 秒")

    def test_最后一次网络异常也不再睡(self):
        limiter = api.RateLimiter(0.0, 0.0)
        client = api.Client(limiter=limiter)
        client._raw = lambda url, params=None: (_ for _ in ()).throw(urllib.error.URLError("断网"))
        with patch.object(api.time, "sleep") as slept:
            with self.assertRaises(api.ApiError):
                client._call("https://example/x")
        self.assertEqual(slept.call_count, 2)

    def test_半截响应_HTTPException_也算网络错误(self):
        client = _client()
        client._raw = lambda url, params=None: (_ for _ in ()).throw(
            http.client.IncompleteRead(b"partial")
        )
        with patch.object(api.time, "sleep"):
            with self.assertRaises(api.ApiError) as ctx:
                client._call("https://example/x", retries=1)
        self.assertIn("网络错误", str(ctx.exception))

    def test_qrcode_poll_半截响应不把登录框打崩(self):
        client = _client()
        client._raw = lambda url, params=None: (_ for _ in ()).throw(
            http.client.IncompleteRead(b"partial")
        )
        result = client.qrcode_poll("key")
        self.assertIsNone(result["code"])
        self.assertIn("轮询失败", result["message"])

    def test_返回不是_JSON_要当成风控(self):
        with self.assertRaises(api.ApiError) as ctx:
            self._call(_client(), [(200, b"<html>risk</html>", None)] * 3)
        self.assertIn("不是 JSON", str(ctx.exception))


class EndpointShapeTests(unittest.TestCase):
    def test_nav_只把明确未登录当成需要重登(self):
        client = _client()
        for code, data in ((-500, None), (-504, {"isLogin": False}), (0, None), (0, {})):
            with self.subTest(code=code, data=data), patch.object(
                client, "_raw", return_value=(200, json.dumps({"code": code, "data": data}).encode(), None)
            ):
                with self.assertRaises(api.ApiError) as caught:
                    client.nav()
                self.assertEqual(caught.exception.code, code)
                self.assertTrue(caught.exception.retryable)
        with patch.object(client, "_call", return_value={"code": -101, "data": None}):
            self.assertFalse(client.nav()["is_login"])
        with patch.object(client, "_call", return_value={"code": 0, "data": {"isLogin": False}}):
            self.assertFalse(client.nav()["is_login"])

    def test_nav_把登录态与账号整形出来(self):
        client = _client()
        client._call = lambda url, params=None, **kw: {
            "code": 0, "data": {"isLogin": True, "mid": 9, "uname": "甲"}
        }
        info = client.nav()
        self.assertTrue(info["is_login"])
        self.assertEqual(info["mid"], 9)
        self.assertEqual(info["uname"], "甲")

    def test_view_返回_不可用码而不是抛错(self):
        client = _client()
        client._call = lambda url, params=None, **kw: {
            "code": 62002, "data": None, "message": "稿件不可见"
        }
        code, data, message = client.view(bvid="BV1xx")
        self.assertEqual(code, 62002)
        self.assertIsNone(data)
        self.assertEqual(message, "稿件不可见")

    def test_fav_ids_遇到_data_null_要报不可读且算临时失败(self):
        # data 为空多数是登录过期/风控：报错，但不能当「夹没了」，否则会停掉守望
        client = _client()
        client._call = lambda url, params=None, **kw: {"code": 0, "data": None}
        with self.assertRaises(api.ApiError) as ctx:
            client.fav_ids("42")
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("不可读", str(ctx.exception))

    def test_fav_ids_仅明确的空数组表示名单为空(self):
        client = _client()
        for data in ({}, {"list": None}, {"medias": None}, "", [None]):
            with self.subTest(data=data), patch.object(client, "_call", return_value={"code": 0, "data": data}):
                with self.assertRaises(api.ApiError):
                    client.fav_ids("42")
        for data in ([], {"list": []}, {"medias": []}):
            with self.subTest(data=data), patch.object(client, "_call", return_value={"code": 0, "data": data}):
                self.assertEqual(client.fav_ids("42"), [])

    def test_收藏夹列表失败不能当成0个夹(self):
        """-101/风控以前被 expect_ok=False 吞掉，界面报「刷新完成：0 个收藏夹」。"""
        client = _client()

        def boom(url, params=None, **kw):
            raise api.ApiError("账号未登录", code=-101)

        client._call = boom
        with self.assertRaises(api.ApiError):
            client.fav_folders("42")


class CookieAndBudgetTests(unittest.TestCase):
    def test_parse_cookies_取多个头并忽略垃圾(self):
        class Headers:
            def get_all(self, name):
                return ["SESSDATA=abc; Path=/", "bili_jct=xyz; Path=/", "junk"]

        self.assertEqual(api.parse_cookies(Headers()), {"SESSDATA": "abc", "bili_jct": "xyz"})

    def test_budget_用完就不再花(self):
        budget = api.Budget(2)
        self.assertTrue(budget.spend())
        self.assertTrue(budget.spend())
        self.assertFalse(budget.spend())
        self.assertEqual(budget.left, 0)


class FetchImageTests(unittest.TestCase):
    def _resp(self, status, ctype, data):
        class Resp:
            headers = {"Content-Type": ctype}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, limit=None):
                return data[:limit] if limit else data

        resp = Resp()
        resp.status = status
        return resp

    def test_非图片_content_type_要丢掉(self):
        resp = self._resp(200, "text/html", b"<html>")
        with patch.object(api.urllib.request, "urlopen", return_value=resp):
            self.assertIsNone(_client().fetch_image("https://i/1.jpg"))

    def test_超过上限的图不要(self):
        big = b"x" * (api.MAX_IMAGE_BYTES + 1)
        resp = self._resp(200, "image/jpeg", big)
        with patch.object(api.urllib.request, "urlopen", return_value=resp):
            self.assertIsNone(_client().fetch_image("https://i/1.jpg"))

    def test_半截响应返回_None_不让扫描崩(self):
        client = _client()
        with patch.object(
            api.urllib.request, "urlopen",
            side_effect=http.client.IncompleteRead(b"partial"),
        ):
            self.assertIsNone(client.fetch_image("https://i0.hdslb.com/x.jpg"))

    def test_显式图片限流器与接口限流器分开(self):
        class Resp:
            status = 200
            headers = {"Content-Type": "image/jpeg"}

            def read(self, _n=-1):
                return b"\xff\xd8\xff" + b"x" * 600

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        main = unittest.mock.Mock()
        image = unittest.mock.Mock()
        client = api.Client(limiter=main, image_limiter=image, timeout=1)
        with patch.object(api.urllib.request, "urlopen", return_value=Resp()):
            self.assertTrue(client.fetch_image("https://i0.hdslb.com/x.jpg"))
        main.wait.assert_not_called()
        image.wait.assert_called_once_with(respect_penalty=False)

    def test_正常图片原样返回(self):
        resp = self._resp(200, "image/jpeg; charset=binary", b"jpegbytes")
        with patch.object(api.urllib.request, "urlopen", return_value=resp):
            self.assertEqual(_client().fetch_image("https://i/1.jpg"), b"jpegbytes")


if __name__ == "__main__":
    unittest.main()
