from __future__ import annotations

import json
import logging
import re
import socket
import time
from dataclasses import dataclass
from enum import Enum
from html import unescape
from http.client import HTTPException
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from struct import iter_unpack
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, parse_qs, unquote, urljoin, urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from . import __version__
from .config import DEFAULT_BACKUP_PROBE_URL, DEFAULT_CONFIG, HBUT_SSIDS, http_origin
from .link import CampusLink, ForwardingConflict, bound_handlers, current_ssid, select_campus_link
from .services import known_service, service_code, service_label


_SCHOOL_ENTRY = "http://1.1.1.1/"
_ENTRY_UPGRADE = "https://1.1.1.1/"
_BACKUP_BODY = b"Microsoft NCSI"
_TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
_DISCOVERY_TIMEOUT = 3


class PortalError(RuntimeError):
    """Raised when the portal cannot be discovered or contacted."""


class ManualLoginRequired(PortalError):
    """An explicit portal response requires action by the signed-in user."""


class _NetworkChanged(Exception):
    """Abort discovery between requests, without touching authentication."""


class _TransportError(PortalError):
    """The original destination was unavailable before any redirect."""

    def __init__(self, message: str, *, unreachable: bool = False):
        super().__init__(message)
        self.unreachable = unreachable


class NetworkState(Enum):
    ONLINE = "已在线"
    OTHER_WIFI = "当前 Wi-Fi 不在校园网列表，已暂停认证"
    WIFI_UNKNOWN = "无法读取 Wi-Fi 名称，等待网络就绪或 Windows 位置权限"
    PORTAL_ONLINE = "门户已登录，外网待确认"
    AUTH_REQUIRED = "门户要求认证"
    LINK_DOWN = "链路未就绪"
    UNKNOWN = "暂时无法判断"


class LoginState(Enum):
    ONLINE = "已经在线"
    VERIFIED = "认证完成"
    PENDING = "等待联网确认"
    MANUAL = "需要人工处理"
    RETRY = "稍后重试"


AUTH_VERIFIED_MESSAGE = "自动认证成功，联网复核通过"


@dataclass
class HttpResponse:
    status: int
    url: str
    body: bytes
    headers: Any = None
    redirected: bool = False

    def has_redirect_hint(self) -> bool:
        return self.redirected or any(key.lower() in {"location", "refresh", "uri"} for key in self.headers or {})

    def matches_body(self, expected: bytes) -> bool:
        # A bounded read can return a truncated body. http.client also hides
        # the body of a 204 even when the server advertises nonzero content.
        return self.body == expected and not any(
            (key.lower() == "transfer-encoding" and self.status == 204) or
            (key.lower() == "content-length" and value.strip() != str(len(expected)))
            for key, value in (self.headers or {}).items()
        )


@dataclass
class ProbeResult:
    state: NetworkState
    status: Optional[int] = None
    url: str = ""
    body: str = ""
    error: str = ""
    link: Optional[CampusLink] = None
    source: str = ""
    unreachable_ssid: Optional[bytes] = None
    timings: str = ""
    interrupted: bool = False

    @property
    def online(self) -> bool:
        return self.state is NetworkState.ONLINE


@dataclass
class LoginResult:
    state: LoginState
    message: str
    user_index: str = ""
    accepted_at: Optional[float] = None

    @property
    def success(self) -> bool:
        return self.state in (LoginState.ONLINE, LoginState.VERIFIED)


class _PortalRedirects(HTTPRedirectHandler):
    def __init__(self, base: str):
        self.portal_origin = http_origin(base)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if (req.get_method() == "GET" and req.full_url == _SCHOOL_ENTRY
                and code == 301 and newurl == _ENTRY_UPGRADE):
            # The public landing site normally upgrades to HTTPS. Surface the
            # 301 without following it or treating it as a captive redirect.
            return None
        if (req.get_method() != "GET" or
                http_origin(newurl) not in (http_origin(req.full_url), self.portal_origin)):
            raise PortalError("重定向超出允许范围")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _transport_error(exc: BaseException) -> str:
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, ForwardingConflict):
        return "TUN 与网卡 IPv4 转发冲突风险，已跳过请求"
    if isinstance(reason, socket.gaierror):
        return "DNS 解析失败"
    if isinstance(reason, TimeoutError):
        return "连接超时"
    if isinstance(reason, (ConnectionError, HTTPException)):
        return "连接中断"
    return "网络请求失败"


def _allows_backup(url: str, response: HttpResponse) -> bool:
    """Only a direct, transient public probe failure can be retried elsewhere."""
    if response.url != url or response.redirected:
        return False
    if re.search(
        rb"<form\b|<input\b|authinterface|eportal|wlanuserip|http-equiv\s*=|location\s*[.=]"
        rb"|\blog[ -]?in\b|captive[ -]?portal",
        response.body, re.IGNORECASE,
    ):
        return False
    if url == _SCHOOL_ENTRY and response.status == 301:
        return (response.headers or {}).get("Location") == _ENTRY_UPGRADE
    if response.has_redirect_hint():
        return False
    return response.status in _TRANSIENT_STATUS or (url == _SCHOOL_ENTRY and response.status == 200)


class _InputParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.inputs: Dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "input":
            return
        attributes = {key.lower(): value or "" for key, value in attrs}
        key = attributes.get("id") or attributes.get("name")
        if key:
            self.inputs[key] = attributes.get("value", "")


def decode_body(body: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "gbk"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def double_url_encode(value: str) -> str:
    """Match the portal's encodeURIComponent(encodeURIComponent(value))."""

    return quote(quote(value, safe=""), safe="")


def _bool_setting(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    return None


def _portal_rsa_block(digits: List[int], exponent: int, modulus: int) -> int:
    """Match RSAUtils, including its unsigned 32-bit carries for wide input."""
    block = sum(digit << (16 * i) for i, digit in enumerate(digits))
    if all(digit <= 0xffff for digit in digits):
        return pow(block, exponent, modulus)

    # Packing two UTF-16 units as if they were bytes can produce digits wider
    # than 16 bits. The browser's first square uses JS's (product >>> 16).
    # Later squares operate on normalized residues and use ordinary arithmetic.
    square = [0] * (2 * len(digits))
    for i, left in enumerate(digits):
        carry = 0
        for j, right in enumerate(digits):
            product = square[i + j] + left * right + carry
            square[i + j] = product & 0xffff
            carry = (product & 0xffffffff) >> 16
        square[i + len(digits)] = carry
    squared_block = sum(digit << (16 * i) for i, digit in enumerate(square))
    odd_factor = block if exponent & 1 else 1
    return (odd_factor * pow(squared_block, exponent >> 1, modulus)) % modulus


def rsa_encrypt_js(value: str, exponent_hex: str, modulus_hex: str, *, reverse_units: bool = False) -> str:
    """Encode a portal RSA field. encryptedPassword() first reverses JS code units."""

    try:
        exponent = int(exponent_hex.strip(), 16)
        modulus = int(modulus_hex.strip(), 16)
    except ValueError as exc:
        raise PortalError("门户 RSA 公钥格式无效") from exc
    if exponent <= 0 or modulus <= 0:
        raise PortalError("门户 RSA 公钥为空")

    digit_count = (modulus.bit_length() + 15) // 16
    chunk_size = 2 * (digit_count - 1)
    if chunk_size <= 0:
        raise PortalError("门户 RSA 公钥长度无效")

    utf16 = value.encode("utf-16-le", errors="surrogatepass")
    codes = [unit for (unit,) in iter_unpack("<H", utf16)]
    if reverse_units:
        codes.reverse()
    codes.extend([0] * (-len(codes) % chunk_size))

    encrypted_blocks = []
    for offset in range(0, len(codes), chunk_size):
        digits = [codes[i] + (codes[i + 1] << 8) for i in range(offset, offset + chunk_size, 2)]
        hex_block = format(_portal_rsa_block(digits, exponent, modulus), "x")
        encrypted_blocks.append(hex_block.zfill(4 * ((len(hex_block) + 3) // 4)))
    return " ".join(encrypted_blocks)


class EPortalClient:
    def __init__(self, config: Mapping[str, Any], password: str, logger: Optional[logging.Logger] = None) -> None:
        self.config = config
        self.password = password
        self.logger = logger or logging.getLogger(__name__)
        self.cookies = CookieJar()
        self.link: Optional[CampusLink] = None
        self._select_link = select_campus_link
        self.portal_base = str(config.get("portal_base_url") or "")
        self.origin = http_origin(self.portal_base)
        names = config.get("campus_ssids")
        if names is None:
            names = HBUT_SSIDS if self.origin[1] == "172.16.54.18" else ()
        self._allowed_ssids = {name.encode("utf-8") for name in names}
        self._read_ssid = current_ssid
        self.stop_requested = lambda: False
        self.network_generation = lambda: 0
        self._ssid = None
        # Campus credentials must go directly to the local portal, even if a
        # system-wide HTTP proxy is configured for normal browsing.
        self.opener = build_opener(
            ProxyHandler({}), _PortalRedirects(self.portal_base), HTTPCookieProcessor(self.cookies),
            *bound_handlers(lambda: None if self.stop_requested() else self.link),
        )
        self.user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36 SchoolWebAutoConnect/" + __version__
        )

    def clear_session_cookies(self) -> None:
        """Forget portal state on a new session, even on the same interface."""
        self.cookies.clear()

    def _backup_enabled(self) -> bool:
        expected = DEFAULT_CONFIG["probe_expected_body"]
        return (
            self.link is not None and self.link.index > 0
            and self.portal_base == DEFAULT_CONFIG["portal_base_url"]
            and self.config.get("probe_url") == DEFAULT_CONFIG["probe_url"]
            and self.config.get("probe_expected_body", expected) == expected
            and self.config.get("backup_probe_url", DEFAULT_BACKUP_PROBE_URL) == DEFAULT_BACKUP_PROBE_URL
        )

    def _discovery_timeout(self, *, split: bool = False) -> float:
        timeout = min(_DISCOVERY_TIMEOUT, max(1, int(self.config.get("timeout_seconds", 8))))
        return timeout / 2 if split else timeout

    def _request_backup(self, link: CampusLink) -> HttpResponse:
        # This opener has no access to portal cookies, request headers or
        # redirect targets. Pin the same physical link for its only GET.
        opener = build_opener(ProxyHandler({}), _NoRedirects(),
                              *bound_handlers(lambda: None if self.stop_requested() else link))
        opener.addheaders = []
        request = Request(DEFAULT_BACKUP_PROBE_URL, headers={"Cache-Control": "no-cache"})
        return self._read_response(opener, request, self._discovery_timeout(split=True), len(_BACKUP_BODY) + 1)

    def _request(
        self,
        url: str,
        method: str = "GET",
        data: Optional[bytes] = None,
        referer: str = "",
        *,
        discovery: bool = False,
    ) -> HttpResponse:
        if self.stop_requested():
            raise PortalError("监控已停止")
        if method != "GET" or data is not None:
            self._validate_credential_endpoint(url)
            if self.link and self.link.kind == "WLAN" and self._allowed_ssids:
                # Roaming can keep the same interface index and IPv4 address.
                if self._ssid is None or self._read_ssid(self.link.index) != self._ssid:
                    raise PortalError("Wi-Fi 连接已变化，等待重新探测")
            if url.endswith("/InterFace.do?method=login"):
                self.logger.info("向配置的门户提交认证")
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
        }
        if referer:
            headers["Referer"] = referer
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        request = Request(url, data=data, headers=headers, method=method)
        if discovery:
            timeout = self._discovery_timeout(split=url == DEFAULT_CONFIG["probe_url"] and self._backup_enabled())
        else:
            timeout = max(1, int(self.config.get("timeout_seconds", 8)))
        return self._read_response(self.opener, request, timeout)

    @staticmethod
    def _read_response(opener, request: Request, timeout: float, limit: int = 128 * 1024) -> HttpResponse:
        result = None
        try:
            try:
                response = opener.open(request, timeout=timeout)
            except HTTPError as error:
                response = error
            with response:
                result = HttpResponse(int(response.getcode()), response.geturl(), b"", response.headers,
                                      redirected=bool(getattr(request, "redirect_dict", None)))
                result.body = response.read(limit)
                return result
        except (OSError, HTTPException) as error:
            # urllib keeps the followed URLs on the initial Request. A timeout
            # after redirection is evidence of interception, not an outage.
            if getattr(request, "redirect_dict", None) or (result and (
                result.url != request.full_url or result.has_redirect_hint()
                or (result.status != 200 and result.status not in _TRANSIENT_STATUS)
            )):
                raise PortalError(_transport_error(error)) from None
            reason = error.reason if isinstance(error, URLError) else error
            # Exclude permission errors, exhausted sockets and partial HTTP bodies.
            no_route = (isinstance(reason, (TimeoutError, socket.gaierror, ConnectionResetError,
                                             ConnectionAbortedError))
                        or getattr(reason, "winerror", None) in (10050, 10051, 10064, 10065))
            raise _TransportError(_transport_error(error), unreachable=result is None and no_route) from None
        except ValueError:
            raise PortalError("请求地址格式不正确") from None

    def _context(self, login_url: str, html: str) -> str:
        # Prefer the access controller context from this discovery unless a
        # deployment has explicitly configured an override.
        query = str(self.config.get("query_string") or urlsplit(login_url).query or
                    self._field(self._parse_inputs(html), "queryString"))
        keys = {key.lower() for key in parse_qs(query.lstrip("?"))}
        if keys.intersection({"wlanuserip", "wlanacname", "wlanacip", "wlanuseripv6",
                              "wlanusermac", "mac", "nasip", "userip"}):
            return query.lstrip("?")
        return ""

    def _classify(self, response: HttpResponse, probe_url: str, source: str) -> ProbeResult:
        url = response.url
        origin = http_origin(url)
        body = decode_body(response.body)
        if source == "外网探测" and url == probe_url and not response.has_redirect_hint():
            expected = str(self.config.get("probe_expected_body", DEFAULT_CONFIG["probe_expected_body"])).strip()
            if not expected and probe_url == DEFAULT_CONFIG["probe_url"]:
                expected = DEFAULT_CONFIG["probe_expected_body"]
            if (not expected and response.status == 204 and response.matches_body(b"") or
                    response.status == 200 and expected and body.strip() == expected):
                return ProbeResult(NetworkState.ONLINE, response.status)
        if response.status == 200 and origin == self.origin:
            if self._looks_like_login_page(url, body) and self._context(url, body):
                return ProbeResult(NetworkState.AUTH_REQUIRED, response.status, url, body)
            parts = urlsplit(url)
            if (source in ("学校发现入口", "外网探测") and parts.path.lower().endswith("/success.jsp") and
                    parse_qs(parts.query).get("userIndex") and
                    any(s in body for s in ("成功连接校园网", "登录成功", "login success"))):
                return ProbeResult(NetworkState.PORTAL_ONLINE, response.status)
        return ProbeResult(NetworkState.UNKNOWN, response.status, error="页面未提供有效的认证状态")

    def probe(self) -> ProbeResult:
        generation = self.network_generation()
        timings = []

        def timed(stage, function, *args, **kwargs):
            if generation != self.network_generation():
                raise _NetworkChanged
            started = time.perf_counter()
            try:
                return function(*args, **kwargs)
            finally:
                timings.append("{} {:.0f}ms".format(stage, 1000 * (time.perf_counter() - started)))

        try:
            result = self._probe(timed)
            if generation != self.network_generation():
                raise _NetworkChanged
        except _NetworkChanged:
            result = ProbeResult(NetworkState.UNKNOWN, error="探测期间网络发生变化", interrupted=True)
        result.timings = "，".join(timings)
        return result

    def _probe(self, timed) -> ProbeResult:
        link = self._select_link(self.origin[1])
        ssid = None
        if link and link.kind == "WLAN" and self._allowed_ssids:
            ssid = self._read_ssid(link.index)
            if ssid not in self._allowed_ssids:
                self.clear_session_cookies()
                self.link = self._ssid = None
                state = NetworkState.WIFI_UNKNOWN if ssid is None else NetworkState.OTHER_WIFI
                return ProbeResult(state, source="Wi-Fi 名称")
        if link != self.link or ssid != self._ssid:
            self.clear_session_cookies()
            self.link = link
            self._ssid = ssid
            if link is not None:
                self.logger.info("校园网探测使用 %s，接口编号 %d", link.kind, link.index)
        if link is None:
            return ProbeResult(NetworkState.LINK_DOWN, error="等待校园网接入网卡取得 IPv4 地址")
        external = str(self.config.get("probe_url") or "")
        if not external:
            raise PortalError("未配置 probe_url")
        candidates = []
        if self.origin[1] == "172.16.54.18":
            candidates.append(("学校发现入口", _SCHOOL_ENTRY))
        candidates.append(("外网探测", external))
        configured = str(self.config.get("login_url") or "").strip()
        if configured:
            if http_origin(configured) != self.origin:
                return ProbeResult(NetworkState.UNKNOWN, error="配置的登录地址与门户主机或协议、端口不匹配")
            candidates.append(("配置的门户", configured))
        candidates.extend([("门户首页", self.portal_base),
                           ("门户登录页", urljoin(self.portal_base.rstrip("/") + "/", "index.jsp"))])
        attempted = set()
        reasons = []
        portal_session = None
        allow_backup = self._backup_enabled()
        # Never infer a broken association from DNS or a particular HTTP code.
        # Require a complete round of transport failures on the campus defaults.
        unreachable = (allow_backup and not configured and ssid in (name.encode() for name in HBUT_SSIDS))
        for stage, url in candidates:
            if self.stop_requested():
                return ProbeResult(NetworkState.UNKNOWN, error="监控已停止")
            live = stage in ("外网探测", "学校发现入口")
            if portal_session and not live:
                break
            if url in attempted:
                continue
            attempted.add(url)
            try:
                response = timed(stage, self._request, url, discovery=True)
                unreachable = False
                state = self._classify(response, external, stage)
                if response.status == 511:
                    allow_backup = False
                if live and allow_backup and state.state is NetworkState.UNKNOWN:
                    allow_backup = _allows_backup(url, response)
                if state.state is NetworkState.UNKNOWN and live and response.status == 200:
                    # Some controllers return a literal JavaScript location in
                    # an HTML landing page instead of an HTTP redirect.
                    jump = re.search(
                        r"""(?:\blocation(?:\.href)?\s*=|\blocation\.replace\(\s*)["']([^"']+)["']""",
                        decode_body(response.body), re.IGNORECASE)
                    if jump:
                        allow_backup = False
                        target = urljoin(response.url, unescape(jump.group(1)))
                        if http_origin(target) == self.origin and target not in attempted:
                            attempted.add(target)
                            follow = timed("门户跳转", self._request, target, discovery=True)
                            state = self._classify(follow, external, stage)
                state.link = link
                state.source = stage
                if state.state is NetworkState.PORTAL_ONLINE:
                    portal_session = state
                    continue
                if state.state is not NetworkState.UNKNOWN:
                    if reasons:
                        state.error = "；".join(reasons)
                    return state
                reasons.append("{} HTTP {}".format(stage, state.status))
            except PortalError as error:
                if not isinstance(error, _TransportError) or not error.unreachable:
                    unreachable = False
                if not isinstance(error, _TransportError):
                    allow_backup = False
                reasons.append("{}：{}".format(stage, error))
            except ValueError:
                unreachable = False
                allow_backup = False
                reasons.append("{}：跳转地址无效".format(stage))

        # Always give trusted pages a chance to supply a fresh form first.
        # A bare portal homepage or index without AC context is inconclusive.
        if allow_backup and not portal_session and not self.stop_requested():
            try:
                response = timed("备用外网探测", self._request_backup, link)
                unreachable = False
                if (response.status == 200 and response.url == DEFAULT_BACKUP_PROBE_URL
                        and response.matches_body(_BACKUP_BODY) and not response.has_redirect_hint()):
                    return ProbeResult(NetworkState.ONLINE, response.status, link=link,
                                       source="备用外网探测", error="；".join(reasons))
                reasons.append("备用外网探测 HTTP {}".format(response.status))
            except PortalError as error:
                if not isinstance(error, _TransportError) or not error.unreachable:
                    unreachable = False
                reasons.append("备用外网探测：{}".format(error))
        return portal_session or ProbeResult(NetworkState.UNKNOWN, error="；".join(reasons), link=link,
                                             unreachable_ssid=ssid if unreachable else None)

    @staticmethod
    def _looks_like_login_page(url: str, body: str) -> bool:
        segments = unquote(urlsplit(url).path).lower().split("/")
        if any(part.split(".")[0] in {"admin", "manage", "management", "selfservice"}
               for part in segments):
            return False
        lower = body.lower()
        has_user = bool(re.search(r"\b(?:id|name)\s*=\s*['\"]username['\"]", lower))
        has_password = bool(
            re.search(
                r"\b(?:id|name)\s*=\s*['\"](?:pwd|password)['\"]", lower
            )
        )
        has_login_api = (
            "interface.do?method=login" in lower
            or "authinterface" in lower
            or "login_bch.js" in lower
            or "net_access_type" in lower
        )
        return has_user and has_password and has_login_api

    def _validate_credential_endpoint(self, url: str) -> None:
        if http_origin(url) != self.origin:
            raise PortalError("拒绝向与配置门户主机、协议或端口不同的地址提交凭据")

    def _fetch_page_info(self, login_url: str, query_string: str) -> Dict[str, Any]:
        """Read non-mutating portal metadata used by the login page."""

        endpoint = urljoin(login_url, "./InterFace.do?method=pageInfo")
        payload = ("queryString=" + double_url_encode(query_string)).encode("ascii")
        try:
            response = self._request(endpoint, method="POST", data=payload, referer=login_url)
        except PortalError as error:
            self.logger.debug("读取门户 pageInfo 失败: %s", error)
            return {}
        try:
            metadata = json.loads(decode_body(response.body))
        except json.JSONDecodeError:
            self.logger.debug("门户 pageInfo 返回格式无法识别")
            return {}
        return metadata if isinstance(metadata, dict) else {}

    @staticmethod
    def _parse_inputs(html: str) -> Dict[str, str]:
        parser = _InputParser()
        parser.feed(html)
        return parser.inputs

    @staticmethod
    def _field(inputs: Mapping[str, str], *names: str) -> str:
        for name in names:
            if name in inputs:
                return inputs[name]
        lower = {key.lower(): value for key, value in inputs.items()}
        for name in names:
            if name.lower() in lower:
                return lower[name.lower()]
        return ""

    def _effective_username(self, html: str) -> str:
        username = str(self.config.get("username") or "").strip()
        prefix = str(self.config.get("username_prefix") or "")
        if not prefix:
            match = re.search(r"\bprefixValue\s*=\s*['\"]([^'\"]*)", html)
            if match:
                prefix = match.group(1)
        return prefix + username

    def _password_settings(
        self,
        inputs: Mapping[str, str],
        login_url: str,
        html: str,
        metadata: Mapping[str, Any],
    ) -> Tuple[str, bool]:
        configured = self.config.get("password_encrypt", "auto")
        if isinstance(configured, str) and configured.strip().lower() == "auto":
            flags = (_bool_setting(self._field(inputs, "passwordEncrypt")),
                     _bool_setting(metadata.get("passwordEncrypt")))
            if all(flag is None for flag in flags):
                raise PortalError("门户尚未声明密码加密方式，暂缓认证")
            encrypt = True in flags
        else:
            encrypt = _bool_setting(configured)
            if encrypt is None:
                raise PortalError("password_encrypt 必须是 auto、true 或 false")

        if not encrypt:
            return self.password, False

        mac = str(self.config.get("mac") or "").strip()
        if not mac:
            # The page reads location.search directly, retaining literal '+' and escapes.
            match = re.search(r"[?&]mac=([^&]+)", "?" + urlsplit(login_url).query, re.IGNORECASE | re.ASCII)
            mac = match.group(1) if match else "111111111"
        password = self.password + ">" + mac

        exponent, modulus = self._public_key(inputs, html, metadata)
        if not exponent or not modulus:
            raise PortalError("门户要求 RSA 密码加密，但登录页没有提供公钥")
        return rsa_encrypt_js(password, exponent, modulus, reverse_units=True), True

    def _public_key(
        self,
        inputs: Mapping[str, str],
        html: str,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[str, str]:
        metadata = metadata or {}
        exponent = str(self.config.get("public_key_exponent") or "").strip()
        modulus = str(self.config.get("public_key_modulus") or "").strip()
        if not exponent:
            exponent = self._field(inputs, "publicKeyExponent", "publickeyexponent")
        if not modulus:
            modulus = self._field(inputs, "publicKeyModulus", "publickeymodulus")
        if not exponent:
            exponent = str(metadata.get("publicKeyExponent") or "").strip()
        if not modulus:
            modulus = str(metadata.get("publicKeyModulus") or "").strip()
        public_key = self._field(inputs, "publicKey", "publickey")
        if (not exponent or not modulus) and "&" in public_key:
            key_parts = public_key.split("&", 1)
            exponent = exponent or key_parts[0]
            modulus = modulus or key_parts[1]
        if not exponent or not modulus:
            modulus_match = re.search(
                r"(?:publicKeyModulus|modulus)\s*[:=]\s*['\"]([0-9a-fA-F]+)",
                html,
            )
            exponent_match = re.search(
                r"(?:publicKeyExponent|exponent)\s*[:=]\s*['\"]([0-9a-fA-F]+)",
                html,
            )
            modulus = modulus or (modulus_match.group(1) if modulus_match else "")
            exponent = exponent or (exponent_match.group(1) if exponent_match else "10001")
        return exponent, modulus

    def _build_login_payload(self, login_url: str, html: str) -> bytes:
        inputs = self._parse_inputs(html)
        username = self._effective_username(html)
        if not username:
            raise PortalError("未配置 username")
        if not self.password:
            raise PortalError("未配置校园网密码")

        self._validate_credential_endpoint(login_url)
        query_string = self._context(login_url, html)
        if not query_string:
            raise PortalError("登录页缺少接入控制器参数")
        metadata = self._fetch_page_info(login_url, query_string)
        if any(_bool_setting(metadata.get(k)) is True for k in ("validCodeRequired", "isNeedValidCode")):
            raise ManualLoginRequired("门户要求输入验证码")
        service = self._select_service(inputs, metadata)
        log_service = service_code(service) if known_service(service) else "其他已匹配的服务"
        self.logger.info("认证选择的服务：%s", log_service)

        password, encrypted = self._password_settings(inputs, login_url, html, metadata)

        operator_user_id = str(self.config.get("operator_user_id") or "")
        operator_password = str(self.config.get("operator_password") or "")
        if encrypted and operator_password:
            exponent, modulus = self._public_key(inputs, html, metadata)
            if not exponent or not modulus:
                raise PortalError("运营商密码需要 RSA 公钥，但登录页没有提供公钥")
            operator_password = rsa_encrypt_js(operator_password, exponent, modulus, reverse_units=True)

        # The page double-encodes these fields before AuthInterFace.login()
        # concatenates them into the raw form body.
        fields = [
            ("userId", double_url_encode(username.strip())),
            ("password", double_url_encode(password)),
            ("service", double_url_encode(service)),
            ("queryString", double_url_encode(str(query_string))),
            ("operatorPwd", double_url_encode(operator_password)),
            ("operatorUserId", double_url_encode(operator_user_id)),
            ("validcode", quote(str(self.config.get("validcode") or ""), safe="")),
            ("passwordEncrypt", double_url_encode("true" if encrypted else "false")),
        ]
        body = "&".join("{}={}".format(key, value) for key, value in fields)
        return body.encode("ascii")

    def _select_service(self, inputs: Mapping[str, str], metadata: Mapping[str, Any]) -> str:
        configured = service_code(str(self.config.get("service") or "auto"))
        automatic = configured == "auto"
        hidden = self._field(inputs, "net_access_type", "netAccessType").strip()
        services = metadata.get("service")
        rows = services.values() if isinstance(services, dict) else services if isinstance(services, list) else ()
        wanted = service_code(hidden) if automatic else configured
        matches, defaults, conflicts = set(), set(), set()
        available = False
        for item in rows:
            if not isinstance(item, dict):
                continue
            internal = item.get("serviceName")
            if not isinstance(internal, str) or not internal.strip():
                continue
            available = True
            internal = internal.strip()
            display = item.get("serviceShowName")
            display = display.strip() if isinstance(display, str) else ""
            code, label = service_code(internal), service_code(display)
            if known_service(code) and known_service(label) and code != label:
                conflicts.add(internal)
            if wanted and wanted.casefold() in (code.casefold(), label.casefold()):
                matches.add(internal)
            if _bool_setting(item.get("serviceDefault")):
                defaults.add(internal)

        # Use the live internal value, never try a second operator on failure.
        if not matches and automatic:
            matches = defaults
        if len(matches) > 1 or matches & conflicts:
            raise ManualLoginRequired("门户服务名称或代码存在冲突，请在登录页确认上网线路")
        if matches:
            return matches.pop()
        if available:
            if automatic:
                raise ManualLoginRequired("门户未指定默认服务，请选择上网线路")
            raise ManualLoginRequired(f"门户未提供所选服务{service_label(configured)}，请检查上网线路")
        # Older portals sometimes expose only the preselected form field.
        if not services and hidden and service_code(hidden) != "auto":
            if automatic or service_code(hidden).casefold() == configured.casefold():
                return hidden
        raise PortalError("门户服务列表暂不可用")

    @staticmethod
    def _manual_reason(message: str) -> str:
        text = message.casefold()
        credential_reason = "门户提示账号或密码有误"
        bad_credentials = any(term in text for term in (
            "密码错误", "密码不正确", "密码有误", "账号错误", "用户不存在",
            "invalid password", "incorrect password", "invalid credentials",
        ))
        code = r"(?:(?:图形|图片|短信)?验证码|captcha|verification code)"
        if re.search(code, text):
            clauses = re.split(r"[，,。；;！!\n]", text)
            current = [clause for clause in clauses if re.search(code, clause) and not re.search(
                r"下次|再次输错|再输错|再错|若再|如果再|next time|next attempt", clause
            )]
            if not current and bad_credentials:
                return credential_reason
            credential_words = r"密码|账号|帐号|账户|用户名|password|username|credentials"
            prompt = (r"(?:请(?:先|重新|正确)?|必须|需要)(?:输入|填写|完成)?(?:正确的)?\s*" + code
                      + r"|please enter (?:the )?" + code + "|" + code + r" (?:is )?required")
            for clause in current:
                alternatives = re.search(credential_words, clause) and re.search(r"或|\bor\b", clause)
                if not alternatives and re.search(prompt, clause):
                    return "门户要求手动完成验证码"
            code_error = (code + r"\s*(?:错误|不正确|有误|无效|已?过期|失效|不能为空|(?:is )?(?:invalid|incorrect|expired))"
                          + r"|(?:invalid|incorrect|wrong|expired) " + code)
            if not re.search(credential_words, text) and any(re.search(code_error, clause) for clause in current):
                return "门户要求手动完成验证码"
            return "门户未通过认证，请在官方登录页核对账号并按页面提示操作"
        if bad_credentials:
            return credential_reason
        groups = [
            (("欠费", "余额不足", "套餐到期"), "门户提示欠费、余额不足或套餐到期"),
            (("未绑定", "绑定运营商", "未开通"), "门户提示运营商服务未绑定或未开通"),
            (("改密", "修改密码", "冻结", "锁定"), "门户要求处理账号状态"),
        ]
        for terms, reason in groups:
            if any(term in text for term in terms):
                return reason
        return ""

    def _submit(self, status: ProbeResult) -> LoginResult:
        self._validate_credential_endpoint(status.url)
        endpoint = urljoin(status.url, "./InterFace.do?method=login")
        self._validate_credential_endpoint(endpoint)
        payload = self._build_login_payload(status.url, status.body)
        response = self._request(endpoint, method="POST", data=payload, referer=status.url)
        if response.status != 200:
            raise PortalError("门户认证接口返回 HTTP {}".format(response.status))
        try:
            reply = json.loads(decode_body(response.body))
        except ValueError:
            raise PortalError("门户返回了无法识别的认证结果") from None
        if not isinstance(reply, dict):
            raise PortalError("门户认证结果格式无效")
        if str(reply.get("result")).lower() == "success":
            accepted_at = time.monotonic()
            user_index = str(reply.get("userIndex") or "")
            self.logger.info("门户已受理认证")
            try:
                follow_up = self.probe()
                confirmed = follow_up.online and follow_up.link == status.link
            except (OSError, HTTPException, PortalError):
                confirmed = False
            if confirmed:
                return LoginResult(LoginState.VERIFIED, AUTH_VERIFIED_MESSAGE, user_index)
            return LoginResult(LoginState.PENDING, "门户已受理认证，等待联网确认", user_index,
                               accepted_at=accepted_at)
        reason = self._manual_reason(str(reply.get("message") or reply.get("msg") or ""))
        if reason:
            return LoginResult(LoginState.MANUAL, reason)
        return LoginResult(LoginState.RETRY, "门户拒绝了本次认证")

    def login(self, status: Optional[ProbeResult] = None) -> LoginResult:
        # watch owns the retry clock. A standalone login uses the configured
        # retry limit and obtains a fresh observation before every submission.
        attempts = 1 if status is not None else int(self.config.get("max_retries", 3))
        for attempt in range(attempts):
            observation = status if status is not None else self.probe()
            if observation.online:
                return LoginResult(LoginState.ONLINE, "当前已经在线")
            if observation.state is not NetworkState.AUTH_REQUIRED:
                return LoginResult(LoginState.RETRY, observation.error or observation.state.value)
            try:
                result = self._submit(observation)
            except ManualLoginRequired as error:
                return LoginResult(LoginState.MANUAL, str(error))
            except PortalError as error:
                result = LoginResult(LoginState.RETRY, str(error))
            if result.state is not LoginState.RETRY or attempt + 1 == attempts:
                return result
            time.sleep(int(self.config.get("retry_delay_seconds", 10)))
        raise PortalError("认证重试次数必须为正数")
