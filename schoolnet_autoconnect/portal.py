from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, parse_qs, unquote, urljoin, urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)


class PortalError(RuntimeError):
    """Raised when the portal cannot be discovered or contacted."""


@dataclass
class HttpResponse:
    status: int
    url: str
    body: bytes
    headers: Any = None


@dataclass
class ProbeResult:
    online: bool
    status: Optional[int]
    url: str
    body: str = ""
    error: str = ""


@dataclass
class LoginResult:
    success: bool
    message: str
    user_index: str = ""
    already_online: bool = False
    raw: Mapping[str, Any] = field(default_factory=dict)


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


def rsa_encrypt_js(value: str, exponent_hex: str, modulus_hex: str) -> str:
    """Reproduce the portal's legacy RSAUtils.encryptedString behavior.

    The portal's JavaScript packs two character codes into each 16-bit digit,
    pads the final block with zeroes, performs raw RSA, and emits lower-case
    hexadecimal blocks separated by spaces. This is intentionally limited to
    the format used by the ePortal JavaScript implementation.
    """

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

    codes = [ord(character) for character in value]
    while len(codes) % chunk_size:
        codes.append(0)

    encrypted_blocks = []
    for offset in range(0, len(codes), chunk_size):
        block = 0
        for digit_index in range(0, chunk_size, 2):
            low = codes[offset + digit_index]
            high = codes[offset + digit_index + 1]
            block |= (low + (high << 8)) << (16 * (digit_index // 2))
        encrypted = pow(block, exponent, modulus)
        if encrypted == 0:
            encrypted_blocks.append("0000")
        else:
            encrypted_digit_count = (encrypted.bit_length() + 15) // 16
            encrypted_blocks.append(
                format(encrypted, "x").rjust(4 * encrypted_digit_count, "0")
            )
    return " ".join(encrypted_blocks)


class EPortalClient:
    def __init__(self, config: Mapping[str, Any], password: str, logger: Optional[logging.Logger] = None) -> None:
        self.config = config
        self.password = password
        self.logger = logger or logging.getLogger(__name__)
        self.cookies = CookieJar()
        # Campus credentials must go directly to the local portal, even if a
        # system-wide HTTP proxy is configured for normal browsing.
        self.opener = build_opener(
            ProxyHandler({}), HTTPRedirectHandler, HTTPCookieProcessor(self.cookies)
        )
        self.user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36 SchoolWebAutoConnect/0.1"
        )

    def _request(
        self,
        url: str,
        method: str = "GET",
        data: Optional[bytes] = None,
        referer: str = "",
    ) -> HttpResponse:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
        }
        if referer:
            headers["Referer"] = referer
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        request = Request(url, data=data, headers=headers, method=method)
        timeout = max(1, int(self.config.get("timeout_seconds", 8)))
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return HttpResponse(
                    int(response.getcode()),
                    response.geturl(),
                    response.read(128 * 1024),
                    response.headers,
                )
        except HTTPError as error:
            return HttpResponse(
                int(error.code),
                error.geturl(),
                error.read(128 * 1024),
                error.headers,
            )
        except URLError as error:
            raise PortalError("访问门户失败: {}".format(error.reason)) from error
        except TimeoutError as error:
            raise PortalError("访问门户超时") from error

    def probe(self) -> ProbeResult:
        url = str(self.config.get("probe_url") or "").strip()
        if not url:
            raise PortalError("未配置 probe_url")
        try:
            response = self._request(url)
        except PortalError as error:
            return ProbeResult(False, None, url, error=str(error))

        body = decode_body(response.body)
        expected = str(self.config.get("probe_expected_body") or "").strip()
        normalized_body = body.strip().lower()
        expected_match = bool(expected) and expected.lower() in normalized_body
        success_page = self._is_success_page(response.url, body)
        online = response.status == 204 or expected_match or success_page
        return ProbeResult(online, response.status, response.url, body[:300])

    @staticmethod
    def _is_success_page(url: str, body: str) -> bool:
        lower_url = url.lower()
        lower_body = body.lower()
        return (
            "success.jsp" in lower_url
            or "您已成功连接校园网" in body
            or "成功连接校园网" in body
            or "登录成功" in body
            or "login success" in lower_body
        )

    @staticmethod
    def _looks_like_login_page(url: str, body: str) -> bool:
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

    def _fetch_login_page(self) -> Tuple[str, str]:
        configured_url = str(self.config.get("login_url") or "").strip()
        if configured_url:
            response = self._request(configured_url)
            body = decode_body(response.body)
            if self._looks_like_login_page(response.url, body):
                return response.url, body
            if self._is_success_page(response.url, body):
                raise PortalError("当前已经在线")

        probe_url = str(self.config.get("probe_url") or "").strip()
        if probe_url:
            response = self._request(probe_url)
            body = decode_body(response.body)
            if self._looks_like_login_page(response.url, body):
                return response.url, body
            if self._is_success_page(response.url, body):
                raise PortalError("当前已经在线")

        base_url = str(self.config.get("portal_base_url") or "").strip()
        if not base_url:
            raise PortalError("未配置 portal_base_url，且无法从探测请求发现门户")
        candidates = [
            base_url,
            urljoin(base_url.rstrip("/") + "/", "index.jsp"),
        ]
        for candidate in candidates:
            response = self._request(candidate)
            body = decode_body(response.body)
            if self._looks_like_login_page(response.url, body):
                return response.url, body
            if self._is_success_page(response.url, body):
                raise PortalError("当前已经在线")
        raise PortalError("未发现 ePortal 登录页面；请配置 login_url 或提供未登录时的门户地址")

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
            page_value = self._field(inputs, "passwordEncrypt") or str(
                metadata.get("passwordEncrypt") or ""
            )
            encrypt = _bool_setting(page_value) or False
        else:
            encrypt = _bool_setting(configured)
            if encrypt is None:
                raise PortalError("password_encrypt 必须是 auto、true 或 false")

        if not encrypt:
            return self.password, False

        query = parse_qs(urlsplit(login_url).query)
        mac = str(self.config.get("mac") or "").strip()
        if not mac:
            mac = unquote(query.get("mac", ["111111111"])[0])
        password = self.password + ">" + mac

        exponent, modulus = self._public_key(inputs, html, metadata)
        if not exponent or not modulus:
            raise PortalError("门户要求 RSA 密码加密，但登录页没有提供公钥")
        return rsa_encrypt_js(password, exponent, modulus), True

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

        query_string = self.config.get("query_string")
        if query_string is None or str(query_string) == "":
            query_string = urlsplit(login_url).query
        metadata = self._fetch_page_info(login_url, str(query_string))

        configured_service = str(self.config.get("service") or "").strip()
        page_service = self._field(inputs, "net_access_type", "netAccessType")
        service = configured_service
        services = metadata.get("service")
        if isinstance(services, dict):
            if not service or service.lower() == "auto":
                service = page_service
                if not service:
                    for item in services.values():
                        if isinstance(item, dict) and str(item.get("serviceDefault", "")).lower() == "true":
                            service = str(item.get("serviceName") or "")
                            break
            for item in services.values():
                if not isinstance(item, dict):
                    continue
                internal = str(item.get("serviceName") or "")
                display = str(item.get("serviceShowName") or "")
                if service == display:
                    service = internal
                    break
        if not service:
            service = page_service or "default"

        password, encrypted = self._password_settings(inputs, login_url, html, metadata)

        operator_user_id = str(self.config.get("operator_user_id") or "")
        operator_password = str(self.config.get("operator_password") or "")
        if encrypted and operator_password:
            exponent, modulus = self._public_key(inputs, html, metadata)
            if not exponent or not modulus:
                raise PortalError("运营商密码需要 RSA 公钥，但登录页没有提供公钥")
            operator_password = rsa_encrypt_js(operator_password, exponent, modulus)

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

    def _login_once(self) -> LoginResult:
        login_url, html = self._fetch_login_page()
        endpoint = urljoin(login_url, "./InterFace.do?method=login")
        self._validate_credential_endpoint(endpoint)
        payload = self._build_login_payload(login_url, html)
        self.logger.info("提交校园网认证请求: %s", self._safe_url(endpoint))
        response = self._request(endpoint, method="POST", data=payload, referer=login_url)
        text = decode_body(response.body).strip()
        try:
            result = json.loads(text)
        except json.JSONDecodeError:
            raise PortalError("门户返回了无法识别的认证结果 (HTTP {})".format(response.status))
        if not isinstance(result, dict):
            raise PortalError("门户返回的认证结果格式无效")
        is_success = str(result.get("result", "")).lower() == "success"
        message = str(result.get("message") or result.get("msg") or "")
        user_index = str(result.get("userIndex") or "")
        return LoginResult(is_success, message, user_index, raw=result)

    def _validate_credential_endpoint(self, endpoint: str) -> None:
        portal_url = str(self.config.get("portal_base_url") or "").strip()
        portal = urlsplit(portal_url)
        target = urlsplit(endpoint)
        if portal.scheme not in {"http", "https"} or not portal.hostname:
            raise PortalError("portal_base_url 不是有效的 HTTP(S) 门户地址")
        if target.scheme not in {"http", "https"} or not target.hostname:
            raise PortalError("认证提交地址不是有效的 HTTP(S) 地址")
        if target.hostname.casefold() != portal.hostname.casefold():
            raise PortalError(
                "拒绝向非配置门户主机提交账号密码: {}".format(target.hostname)
            )

    @staticmethod
    def _safe_url(url: str) -> str:
        parsed = urlsplit(url)
        return "{}://{}{}".format(parsed.scheme, parsed.netloc, parsed.path)

    def wait_until_online(self, timeout_seconds: int = 12) -> bool:
        deadline = time.monotonic() + max(0, timeout_seconds)
        while True:
            status = self.probe()
            if status.online:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(1)

    def login(self) -> LoginResult:
        status = self.probe()
        if status.online:
            return LoginResult(True, "当前已经在线", already_online=True)

        retries = max(1, int(self.config.get("max_retries", 3)))
        delay = max(0, int(self.config.get("retry_delay_seconds", 10)))
        last = LoginResult(False, "未尝试")
        for attempt in range(1, retries + 1):
            try:
                last = self._login_once()
                if last.success and self.wait_until_online():
                    return last
                if last.success:
                    last = LoginResult(False, "门户报告成功，但网络探测仍未通过", last.user_index, raw=last.raw)
                self.logger.warning("第 %s/%s 次认证未完成: %s", attempt, retries, last.message)
            except PortalError as error:
                last = LoginResult(False, str(error))
                self.logger.warning("第 %s/%s 次认证失败: %s", attempt, retries, error)
            if attempt < retries and delay:
                time.sleep(delay)
        return last
