"""B 站接口层 —— 所有网络请求集中在这里。

设计要点（见 docs/SPEC.md §7）：
- 只用标准库 `urllib`，不带第三方依赖；
- 所有调用走统一的节流器（最小间隔 + 随机抖动），遇风控自动退避；
- 接口是否需要 WBI 签名集中在 `_raw()` 一处判断，日后要补只改这里。

实测记录（2026-10-18，无登录态、无签名）：
- `fav/resource/ids`、`fav/resource/list`、`web-interface/view` 均 HTTP 200；
- `fav/resource/infos` 第二次调用即 HTTP 412（风控页）→ 弃用；
- 已删除稿件在 `web-interface/view` 返回 `code 62002 稿件不可见`。
"""

from __future__ import annotations

import functools
import http.client
import json
import random
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request


@functools.lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext | None:
    """构造带完整公网根证书的 SSL 上下文。

    全新 Windows 11 的系统根证书库默认只有十余张基础证书，且 Python OpenSSL 不会触发
    Windows CryptoAPI 自动联网补根证书，直接调 urlopen 访问 B 站会报
    CERTIFICATE_VERIFY_FAILED。这里保留系统默认信任库，同时并入 certifi 的 Mozilla 根证书。
    """
    try:
        import certifi
    except ImportError:
        return None
    ctx = ssl.create_default_context()
    cafile = certifi.where()
    if cafile:
        ctx.load_verify_locations(cafile=cafile)
    return ctx

API = "https://api.bilibili.com"
PASSPORT = "https://passport.bilibili.com"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
REFERER = "https://www.bilibili.com/"

OK_CODE = 0
# 「视频已不可访问」的返回码：实测删稿/不可见为 62002，另含 -404/-403
UNAVAILABLE_CODES = frozenset({-404, -403, 62002})
# 只有接口明确答「没有这个资源」才算永久失败。宁可漏判（下一轮再报同一个错），
# 也不能把 -101 未登录 / -352 风控 / -412 拦截 / 5xx 当永久：scan 会按这个口径
# 累加 fail_count，连续三轮就自动停掉守望（见 store.FAIL_LIMIT）。
GONE_CODES = frozenset({-404})
RISK_CODE = -352          # 风控
RISK_HTTP = frozenset({412, 429})
# 风控类失败的统一口径：只罚一次、立刻抛不可重试，等下一轮调度再来。
# scan 用它区分「被风控」和「夹真的读不到」：前者不能计入连续失败、不能停守望。
RISK_CODES = frozenset({RISK_CODE}) | RISK_HTTP

MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 封面留证最多收 8 MiB，别让一张图吃掉磁盘/内存
IMAGE_CONTENT_TYPE = "image/"


class ApiError(Exception):
    """接口调用失败。`code` 为 B 站返回码或 HTTP 状态码；`retryable` 表示值得重试。"""

    def __init__(self, message: str, code: int | None = None, url: str = "", retryable: bool = True):
        super().__init__(message)
        self.code = code
        self.url = url
        self.retryable = retryable


class RateLimiter:
    """最小间隔 + 随机抖动；被风控时临时拉长间隔。"""

    def __init__(self, min_interval: float = 0.6, jitter: float = 0.4):
        self.min_interval = max(0.0, min_interval)
        self.jitter = max(0.0, jitter)
        self.penalty_until = 0.0
        self._last = 0.0

    def wait(self, *, respect_penalty: bool = True) -> None:
        now = time.monotonic()
        target = self._last + self.min_interval
        if respect_penalty:
            target = max(target, self.penalty_until)
        delta = target - now
        if delta > 0:
            time.sleep(delta)
        j = random.uniform(0, self.jitter) if self.jitter else 0.0
        if j:
            time.sleep(j)
        self._last = time.monotonic()

    def penalize(self, seconds: float) -> None:
        self.penalty_until = max(self.penalty_until, time.monotonic() + seconds)


class Budget:
    """一次扫描内允许的「核实」调用次数上限（见 SPEC §7）。"""

    def __init__(self, limit: int):
        self.limit = max(0, int(limit))
        self.used = 0

    @property
    def left(self) -> int:
        return max(0, self.limit - self.used)

    def spend(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


def parse_cookies(raw_headers) -> dict:
    """从响应头里取出 Cookie（扫码登录成功后 Set-Cookie 会带 SESSDATA 等）。"""
    out: dict = {}
    for header in raw_headers.get_all("Set-Cookie") or []:
        head = header.split(";", 1)[0].strip()
        if "=" not in head:
            continue
        name, value = head.split("=", 1)
        out[name.strip()] = value.strip()
    return out


class Client:
    def __init__(
        self,
        cookies: dict | None = None,
        limiter: RateLimiter | None = None,
        timeout: float = 20.0,
        image_limiter: RateLimiter | None = None,
    ):
        self.cookies = dict(cookies or {})
        self.limiter = limiter or RateLimiter()
        # 封面在静态图 CDN 上：调用方可传更轻的独立节流器，别跟接口风控惩罚串行
        self.image_limiter = image_limiter or self.limiter
        self.timeout = timeout

    # ---- 底座 -------------------------------------------------------------

    def _raw(self, url: str, params: dict | None = None) -> tuple[int, bytes, object]:
        if params:
            url = url + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": REFERER,
                "Accept": "application/json, text/plain, */*",
            },
        )
        if self.cookies:
            req.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in self.cookies.items()))
        try:
            ctx = ssl_context()
            open_kw = {"context": ctx} if ctx is not None else {}
            with urllib.request.urlopen(req, timeout=self.timeout, **open_kw) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read()
            except Exception:  # noqa: BLE001  # pragma: no cover - 读错误页失败就算了
                pass
            return exc.code, body, exc.headers

    def fetch_image(self, url: str) -> bytes | None:
        """取一张图（封面）。失败返回 None——留证是尽力而为，不能因为一张图卡住扫描。

        与 JSON 接口同样走节流器；只收 image/*、最多 MAX_IMAGE_BYTES，
        否则风控页/HTML 错误页也会被当成封面存下来（那种文件永远校验不过，白占地方）。
        """
        if not url:
            return None
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Referer": REFERER})
        # 封面在静态图 CDN 上，别把接口的风控惩罚串行套过来；礼貌最小间隔仍保留
        self.image_limiter.wait(respect_penalty=False)
        try:
            ctx = ssl_context()
            open_kw = {"context": ctx} if ctx is not None else {}
            with urllib.request.urlopen(req, timeout=self.timeout, **open_kw) as resp:
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if resp.status != 200 or not ctype.startswith(IMAGE_CONTENT_TYPE):
                    return None
                data = resp.read(MAX_IMAGE_BYTES + 1)
                if len(data) > MAX_IMAGE_BYTES:
                    return None
                return data or None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
            return None

    def _call(
        self,
        url: str,
        params: dict | None = None,
        *,
        expect_ok: bool = True,
        retries: int = 3,
    ) -> dict:
        last: ApiError | None = None
        for attempt in range(1, retries + 1):
            self.limiter.wait()
            try:
                status, body, _ = self._raw(url, params)
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
                last = ApiError(f"网络错误：{exc}", url=url)
                # 最后一次失败就抛错了：别再白等一轮退避
                if attempt < retries:
                    time.sleep(1.5 * attempt)
                continue

            if status in RISK_HTTP:
                # 风控只罚一次、立刻抛：以前这里再 sleep(10*attempt)，上层又按 retryable 重试，
                # 单次 412 能堵两分钟。等下一轮调度再来，别在单次调用里叠退避。
                self.limiter.penalize(30.0)
                raise ApiError("被风控，稍后再试", code=status, url=url, retryable=False)
            if status >= 500:
                # 服务端故障不是风控：保留有限重试；退避只经节流器，不再叠加 sleep。
                # 最后一次不再罚共享限流器：马上要抛错了，别把下一轮冻 90 秒。
                last = ApiError(f"HTTP {status}（服务端错误）", code=status, url=url)
                if attempt < retries:
                    self.limiter.penalize(30.0 * attempt)
                continue

            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self.limiter.penalize(30.0)
                last = ApiError("返回不是 JSON（可能被风控页面拦截）", code=status, url=url)
                continue

            code = payload.get("code")
            if code == RISK_CODE:
                self.limiter.penalize(60.0)
                raise ApiError("被风控，稍后再试", code=code, url=url, retryable=False)
            if expect_ok and code != OK_CODE:
                # 接口明确回答「不行」——不重试，交给上层判定是不是永久失败
                raise ApiError(
                    payload.get("message") or f"code={code}",
                    code=code,
                    url=url,
                    retryable=code not in GONE_CODES,
                )
            return payload

        raise last or ApiError("未知错误", url=url)

    # ---- 登录 -------------------------------------------------------------

    def nav(self) -> dict:
        """登录态检查。返回 {is_login, mid, uname, ...}（未登录也不抛错）。"""
        payload = self._call(f"{API}/x/web-interface/nav", expect_ok=False)
        code = payload.get("code")
        data = payload.get("data")
        if code == -101:
            data = {"isLogin": False}
        elif code != OK_CODE or not isinstance(data, dict) or not isinstance(data.get("isLogin"), bool):
            # 接口异常时不能把缺失的 isLogin 转成 False，误导用户重新扫码。
            raise ApiError(payload.get("message") or f"登录状态检查异常（code={code}）", code=code)
        return {
            "code": code,
            "is_login": data["isLogin"],
            "mid": data.get("mid"),
            "uname": data.get("uname"),
        }

    def qrcode_generate(self) -> dict:
        payload = self._call(f"{PASSPORT}/x/passport-login/web/qrcode/generate")
        data = payload.get("data") or {}
        return {"url": data.get("url", ""), "qrcode_key": data.get("qrcode_key", "")}

    def qrcode_poll(self, qrcode_key: str) -> dict:
        """轮询扫码状态。成功时返回 cookies（Set-Cookie 里带的登录凭据）。"""
        self.limiter.wait()
        try:
            status, body, headers = self._raw(
                f"{PASSPORT}/x/passport-login/web/qrcode/poll", {"qrcode_key": qrcode_key}
            )
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            # 二维码轮询是高频短请求：一次断流/半截响应不能把登录框打崩
            return {"code": None, "message": f"轮询失败：{exc}", "cookies": {}}
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {"code": status, "message": "轮询失败", "cookies": {}}
        data = payload.get("data") or {}
        return {
            "code": data.get("code", payload.get("code")),
            "message": data.get("message", payload.get("message")),
            "cookies": parse_cookies(headers),
        }

    # ---- 收藏夹 -----------------------------------------------------------

    @staticmethod
    def _folder_row(item: dict) -> dict:
        return {
            "media_id": str(item.get("id") or item.get("fid") or item.get("media_id")),
            "title": item.get("title") or "",
            "media_count": item.get("media_count") or 0,
            "attr": item.get("attr"),
            "cover": item.get("cover") or "",
        }

    def fav_folders(self, mid: str | int) -> list[dict]:
        """自己创建的全部收藏夹（含封面 URL）。data 为 null 时返回空列表。

        `/created/list-all` 不返回封面，改用分页的 `/created/list`；接口无数据时
        退回旧接口，至少保证刷新收藏夹不会整个失败。
        """
        out: list[dict] = []
        seen: set[str] = set()
        for page in range(1, 51):
            # 业务码（未登录/风控）必须冒出来：以前当「0 个收藏夹」，界面会报「刷新完成：0 个」
            payload = self._call(
                f"{API}/x/v3/fav/folder/created/list",
                {"up_mid": mid, "pn": page, "ps": 20},
            )
            data = payload.get("data")
            if not data:
                break
            items = data.get("list") or []
            for item in items:
                media_id = item.get("id") or item.get("fid") or item.get("media_id")
                if media_id is None or str(media_id) in seen:
                    continue
                seen.add(str(media_id))
                out.append(self._folder_row(item))
            if not data.get("has_more") or not items:
                break
        if out:
            return out

        payload = self._call(f"{API}/x/v3/fav/folder/created/list-all", {"up_mid": mid})
        data = payload.get("data")
        if not data:
            return []
        for item in data.get("list") or []:
            media_id = item.get("id") or item.get("fid") or item.get("media_id")
            if media_id is None:
                continue
            out.append(self._folder_row(item))
        return out

    def fav_ids(self, media_id: str | int) -> list[dict]:
        """收藏夹全部内容 id —— 对账用的权威成员名单，一次返回、不分页。"""
        payload = self._call(f"{API}/x/v3/fav/resource/ids", {"media_id": media_id})
        data = payload.get("data")
        if isinstance(data, dict):
            data = data.get("list") if data.get("list") is not None else data.get("medias")
        # 名单缺失时不能按空夹处理，否则会把未返回的成员误判成取消收藏。
        if not isinstance(data, list):
            raise ApiError("收藏夹成员名单不可读（可能需要登录）", code=-1)
        out = []
        for item in data:
            if not isinstance(item, dict):
                raise ApiError("收藏夹成员名单格式异常", code=-1)
            bvid = item.get("bvid") or item.get("bv_id") or ""
            if not bvid:
                continue
            out.append({"bvid": bvid, "aid": str(item.get("id") or ""), "type": item.get("type")})
        return out

    def fav_pages(self, media_id: str | int, page_size: int = 20):
        """逐页产出明细（标题/UP/收藏时间/attr）。`data == null` → 未登录或无权限。"""
        page = 1
        while True:
            payload = self._call(
                f"{API}/x/v3/fav/resource/list",
                {
                    "media_id": media_id,
                    "pn": page,
                    "ps": page_size,
                    "platform": "web",
                    "order": "mtime",
                    "type": 0,
                },
            )
            data = payload.get("data")
            if data is None:
                # data 为空 ≠ 夹没了：常见原因是登录过期或风控。算临时失败，下一轮再试
                raise ApiError("收藏夹不可读（可能需要登录）", code=-1)
            yield data
            if not data.get("has_more"):
                break
            page += 1
            if page > 500:  # 保险丝
                break

    def fav_medias(self, media_id: str | int) -> tuple[dict, list[dict]]:
        """把某夹的明细一次取全。返回 (info, medias)。"""
        info: dict = {}
        medias: list[dict] = []
        for data in self.fav_pages(media_id):
            if not info:
                info = data.get("info") or {}
            medias.extend(data.get("medias") or [])
        return info, medias

    # ---- 视频核实 ---------------------------------------------------------

    def view(self, bvid: str | None = None, aid: str | None = None) -> tuple[int, dict | None, str]:
        """查询单个视频。返回 (code, data, message)。不可用码见 UNAVAILABLE_CODES。"""
        params = {}
        if bvid:
            params["bvid"] = bvid
        elif aid:
            params["aid"] = aid
        else:
            raise ValueError("bvid 与 aid 至少给一个")
        payload = self._call(f"{API}/x/web-interface/view", params, expect_ok=False)
        return payload.get("code"), payload.get("data"), payload.get("message") or ""
