"""PandaData 1.0.4 官方固定域采集；认证仅在进程内存中保留。"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from datetime import date
from http.client import IncompleteRead
import hashlib
import importlib
import importlib.metadata
import inspect
import io
import logging
import os
from pathlib import Path
import re
import ssl
import threading
import time
import tomllib
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import BaseHandler, HTTPRedirectHandler, HTTPSHandler, build_opener

import pandas as pd

from .config import Settings, resolve_config_path
from .request_control import CONTROL_CATEGORIES, RequestControlError, RequestController, quota_module


_OFFICIAL_HOST = "pandadata.pandaaiquant.com"
_METHOD_PARAMS = {
    "get_stock_daily": {"symbol", "start_date", "end_date", "fields", "indicator", "st"},
    "get_stock_detail": {"symbol", "fields", "status", "date"},
    "get_stock_status_change": {"symbol", "start_date", "end_date", "fields"},
    "get_trade_cal": {"start_date", "end_date", "exchange", "is_trading_day", "fields"},
}
_SESSION_LOCK = threading.Lock()
_SYMBOL = re.compile(r"^[0-9]{6}\.(SH|SZ|BJ)$")


class ProviderError(RuntimeError):
    """只携带固定错误类别；调用方可以安全打印。"""

    def __init__(self, category: str):
        self.category = category
        super().__init__(f"PandaData: {category}")


class _DiscardOutput(io.TextIOBase):
    def write(self, value):
        return len(value)

    def flush(self):
        pass


@contextmanager
def _quiet_sdk():
    # SDK 的输出可能包含认证响应或异常正文，不捕获到日志文件或报告。
    previous = logging.root.manager.disable
    with redirect_stdout(_DiscardOutput()), redirect_stderr(_DiscardOutput()):
        logging.disable(logging.CRITICAL)
        try:
            yield
        finally:
            logging.disable(previous)


def _category(exc: Exception) -> str:
    if isinstance(exc, (ProviderError, RequestControlError)):
        return exc.category
    # 原文仅用于内部分类，绝不保存在异常、errors 或元信息中。
    message = str(exc).lower()
    if isinstance(exc, ssl.SSLCertVerificationError) or any(
        marker in message for marker in ("certificate verify failed", "certificate_verify_failed", "证书")
    ):
        return "tls_certificate"
    for fixed in ("redirect_blocked", "request_origin_blocked", "request_budget_exhausted", *CONTROL_CATEGORIES):
        if fixed in message:
            return fixed
    code = getattr(exc, "code", None)
    if code is None:
        match = re.search(r"(?:错误码\s*|http\s+)([0-9]{3,6})", message)
        code = int(match.group(1)) if match else None
    try:
        code = int(code) if code is not None else None
    except (ValueError, TypeError):
        code = None
    if code in {401, *range(200001, 200008)}:
        return "authentication"
    if code in {403, *range(200101, 200105)}:
        return "permission"
    if code == 500009:
        return "supplier_daily_limit"
    if code == 429 or code in range(500001, 500007):
        return "rate_limit"
    if any(marker in message for marker in ("timeout", "timed out", "connection", "network", "getaddrinfo")):
        return "network_or_timeout"
    if isinstance(exc, (ImportError, ModuleNotFoundError)):
        return "sdk_unavailable"
    return "interface_exception"


def _compact_date(value) -> str:
    if not isinstance(value, str):
        raise ProviderError("invalid_date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ProviderError("invalid_date") from None
    return parsed.strftime("%Y%m%d")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 拒绝所有重定向，避免认证头或 POST 凭据跨来源/降级发送。
        raise ProviderError("redirect_blocked")


class _BoundRequest(BaseHandler):
    handler_order = 100

    def __init__(self, provider):
        self.provider = provider

    def http_request(self, request):
        target = urlsplit(request.full_url)
        if (target.scheme, target.netloc) != self.provider._origin:
            raise ProviderError("request_origin_blocked")
        if target.username or target.password or target.fragment:
            raise ProviderError("request_origin_blocked")
        # SDK 登录会冗余附带可还原原密码的 Basic 头；中央登录仅发送 JSON
        # username/MD5，业务请求仍使用 Token。认证失败也不回退发送 Basic。
        authorization = request.get_header("Authorization", "")
        if isinstance(authorization, str) and authorization.lower().startswith("basic "):
            request.remove_header("Authorization")
        if self.provider.max_calls is not None and self.provider._network_calls >= self.provider.max_calls + 1:
            raise ProviderError("request_budget_exhausted")
        self.provider._network_calls += 1
        return request

    https_request = http_request


class _MeasuredResponse:
    """只计解压前HTTP响应体字节，不检查或记录内容；read本身有硬上限。"""
    def __init__(self, response, entry, cap, read=None):
        self.response, self.entry, self.cap = response, entry, cap
        self._read = read or response.read
        body = response if read is None else getattr(response, 'fp', None)
        self._read1 = getattr(body, 'read1', None) if entry.get('quota_module') == 'stock_minute' else None

    def _count(self, size):
        self.entry['response_body_bytes'] += size
        self.entry['http_elapsed_seconds'] = time.monotonic() - self.entry['_started']
        if self.entry['response_body_bytes'] > self.cap:
            self.close()
            raise RequestControlError('response_size_limit')

    def read(self, amount=-1):
        remaining = self.cap - self.entry['response_body_bytes']
        wanted = remaining + 1 if amount is None or amount < 0 else min(amount, remaining + 1)
        try:
            if self._read1 is None:
                chunk = self._read(wanted)
                self._count(len(chunk))
                return chunk
            # Account for each returned socket-buffer fragment before another read can time out.
            chunks = []
            while wanted > 0:
                chunk = self._read1(min(wanted, 64 * 1024))
                if not chunk:
                    break
                self._count(len(chunk))
                chunks.append(chunk)
                wanted -= len(chunk)
            return b''.join(chunks)
        except IncompleteRead as exc:
            self._count(len(exc.partial))
            raise

    def readinto(self, buffer):
        chunk = self.read(len(buffer))
        buffer[:len(chunk)] = chunk
        return len(chunk)

    read1 = read

    def close(self):
        self.response.close()

    def __getattr__(self, name):
        return getattr(self.response, name)


class _MeasuredOpener:
    def __init__(self, opener, provider):
        self.opener, self.provider = opener, provider

    def open(self, request, timeout=None):
        provider = self.provider
        if provider._control is None:
            provider._control = RequestController(provider.settings)
        size = len(request.data or b'')
        kind = 'business' if provider._active_method else 'authentication'
        module = quota_module(provider._active_method)
        identifier = provider._control.acquire(size, kind, module)
        entry = {'request_id': identifier, 'kind': kind, 'quota_module': module, 'request_body_bytes': size,
                 'response_body_bytes': 0, 'http_elapsed_seconds': 0., '_started': time.monotonic(),
                 'content_type': None, 'content_encoding': None, '_finished': False}
        provider._transfers.append(entry)
        try:
            response = self.opener.open(request, timeout=min(provider.timeout, timeout or provider.timeout))
        except HTTPError as error:
            measured = _MeasuredResponse(error, entry, provider._control.policy.response_cap_bytes, read=error.read)
            error.read = measured.read
            provider._responses.append(measured)
            raise
        mime = str(response.headers.get('Content-Type', '')).split(';')[0].strip().lower()
        entry['content_type'] = mime if re.fullmatch(r'[\w.+-]+/[\w.+-]+', mime) else 'unknown'
        encoding = str(response.headers.get('Content-Encoding', '')).lower()
        entry['content_encoding'] = encoding if encoding in ('', 'gzip', 'zstd') else 'other'
        measured = _MeasuredResponse(response, entry, provider._control.policy.response_cap_bytes)
        provider._responses.append(measured)
        return measured


class PandaDataProvider:
    """单进程、单会话的小样本采集器；同一上下文最多两只显式股票。

    ``fetch`` 只接受四个 SDK 原方法名，返回 SDK DataFrame 原字段。
    项目长期授权HTTP；始终绑定官方固定网关，HTTPS模式仍校验证书。
    """

    def __init__(self, settings: Settings, allow_http=True, max_calls=None, timeout=15):
        self.settings = settings
        self.allow_http = allow_http
        self.max_calls = max_calls
        self.timeout = timeout
        self.meta = {"credentials_persisted": False, "login_basic_auth": False}
        self.errors = []
        self._stack = None
        self._clients = []
        self._sdk = None
        self._cache_path = None
        self._fetch_calls = 0
        self._network_calls = 0
        self._sample_symbols = set()
        self._entered = False
        self._lock_held = False
        self._used = False
        self._sensitive_values = ()
        self._control: RequestController | None = None
        self._active_method = None
        self._transfers = []
        self._responses = []
        self.last_metrics = {}

    def _finish_transfers(self, start=0, category=None):
        for response in self._responses:
            response.close()
        self._responses.clear()
        for entry in self._transfers[start:]:
            if not entry['_finished']:
                measured_terminal = category == 'network_or_timeout' and entry['quota_module'] == 'stock_minute'
                self._control.finish(entry['request_id'], entry['response_body_bytes'], category,
                                     measured_terminal=measured_terminal)
                entry['_finished'] = True

    def transfer_metrics(self):
        return [{key: value for key, value in entry.items() if not key.startswith('_')}
                for entry in self._transfers]

    @property
    def sensitive_values(self):
        """仅供活动会话内的 Raw 编码器脱敏，禁止写入日志或元信息。"""
        return self._sensitive_values

    def _failure(self, exc):
        category = _category(exc)
        self.errors.append({"exception_type": type(exc).__name__, "category": category})
        return ProviderError(category)

    def _gateway(self):
        if type(self.allow_http) is not bool:
            raise ProviderError("invalid_http_authorization")
        if self.max_calls is not None and (type(self.max_calls) is not int or self.max_calls<1):
            raise ProviderError("invalid_call_limit")
        if isinstance(self.timeout, bool) or not isinstance(self.timeout, (int, float)) or not 0 < self.timeout <= 120:
            raise ProviderError("invalid_timeout")
        configured = str(self.settings.base_url)
        target = urlsplit(configured)
        if target.username or target.password or target.query or target.fragment or target.path not in ("", "/"):
            raise ProviderError("invalid_gateway")
        if (target.scheme not in ("http","https") or target.hostname!=_OFFICIAL_HOST or
            target.netloc not in (_OFFICIAL_HOST,_OFFICIAL_HOST+(':80' if target.scheme=='http' else ':443'))):
            raise ProviderError("request_origin_blocked")
        if self.allow_http:
            # 长期许可仅适用于官方固定origin，不能由配置重定向凭据。
            gateway = f"http://{_OFFICIAL_HOST}"
        elif target.scheme == "https" and target.hostname:
            gateway = configured.rstrip("/")
        else:
            raise ProviderError("https_required")
        parsed = urlsplit(gateway)
        self._origin = (parsed.scheme, parsed.netloc)
        self.meta["gateway"] = gateway
        return gateway

    def _credentials(self):
        config_path = resolve_config_path(self.settings.config_path)
        with Path(config_path).open("rb") as handle:
            local = tomllib.load(handle).get("pandadata", {})
        username = os.getenv("PANDA_DATA_USERNAME") or os.getenv("DEFAULT_USERNAME") or local.get("username", "")
        password = os.getenv("PANDA_DATA_PASSWORD") or os.getenv("DEFAULT_PASSWORD") or local.get("password", "")
        if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
            raise ProviderError("credentials_missing")
        return username, password

    def __enter__(self):
        try:
            if self._used:
                raise ProviderError("provider_already_used")
            self._used = True
            gateway = self._gateway()
            username, password = self._credentials()
            self._sensitive_values = (username, password, hashlib.md5(password.encode("utf-8")).hexdigest())
            if not _SESSION_LOCK.acquire(blocking=False):
                raise ProviderError("concurrent_sdk_session")
            self._lock_held = True
            self._stack = ExitStack()
            with _quiet_sdk():
                version = importlib.metadata.version("panda_data")
                if version != "1.0.4":
                    raise ProviderError("sdk_version_requires_review")
                self._sdk = importlib.import_module("panda_data")
                auth = importlib.import_module("panda_data.auth_manager")
                login = importlib.import_module("panda_data.readers.init_token")
                transport = importlib.import_module("panda_data.transport.http")
                client_module = importlib.import_module("panda_data.client.service")
                self._cache_path = Path(auth._get_user_json_path())
                if self._cache_path.exists() or self._cache_path.is_symlink():
                    raise ProviderError("existing_sdk_cache_requires_review")
                if auth.is_authenticated() or client_module._factory is not None:
                    raise ProviderError("existing_sdk_session_requires_review")
                source_root = Path(self._sdk.__file__).resolve().parent
                files = (
                    "readers/market_reader.py", "readers/market_reference_reader.py",
                    "readers/trading_tools_reader.py", "readers/init_token.py",
                    "auth_manager.py", "client.py", "client/service.py", "transport/http.py",
                )
                self.meta.update(sdk_version=version, source_hashes={
                    name: hashlib.sha256((source_root / name).read_bytes()).hexdigest() for name in files
                })

                def secure_opener(http_client):
                    opener = build_opener(
                        HTTPSHandler(context=ssl.create_default_context()), _NoRedirect(), _BoundRequest(self)
                    )
                    return _MeasuredOpener(opener, self)

                original_config = login.HTTPClientConfig
                original_init = login.init_client

                def bounded_login_config(**kwargs):
                    return original_config(**(kwargs | {
                        "timeout": self.timeout, "max_retries": 0, "verify_ssl": True,
                    }))

                def bounded_init(**kwargs):
                    client = original_init(**(kwargs | {
                        "timeout": self.timeout, "max_retries": 0, "verify_ssl": True,
                    }))
                    self._clients.append(client)
                    return client

                # 不改 SDK 安装文件或退出删除钩子；会话结束恢复全部内存补丁。
                for owner, name, value in (
                    (auth, "_persist_credentials", lambda *a, **k: None),
                    (auth, "_read_persisted_credentials", lambda: None),
                    (auth, "re_login", lambda *a, **k: False),
                    (auth, "auto_login_from_disk", lambda *a, **k: False),
                    (auth, "_auth_state", auth._AuthState()),
                    (client_module, "_factory", None),
                    (transport, "_auth_re_login", lambda *a, **k: False),
                    (transport, "_auth_auto_login", lambda *a, **k: False),
                    (transport.HTTPClient, "_build_opener", secure_opener),
                    (transport.HTTPClient, "start_connection_monitoring", lambda *a, **k: None),
                    (login, "HTTPClientConfig", bounded_login_config),
                    (login, "init_client", bounded_init),
                ):
                    self._stack.enter_context(patch.object(owner, name, value))
                token = self._sdk.init_token(username=username, password=password, base_url=gateway)
                if isinstance(token, str) and token:
                    self._sensitive_values += (token,)
                if not isinstance(token, str) or not token or not auth.is_authenticated() or not self._clients:
                    raise ProviderError("authentication_not_established")
                if self._cache_path.exists():
                    raise ProviderError("unexpected_sdk_cache")
                self._entered = True
                self._finish_transfers()
            return self
        except Exception as exc:
            safe_error = self._failure(exc)
            self._finish_transfers(category=safe_error.category)
            self.__exit__(None, None, None)
            raise safe_error from None
        except BaseException as exc:
            self.__exit__(type(exc), exc, None)
            raise

    def _params(self, method, params):
        if method not in _METHOD_PARAMS:
            raise ProviderError("method_not_allowed")
        if not isinstance(params, dict) or set(params) - _METHOD_PARAMS[method]:
            raise ProviderError("invalid_parameters")
        result = dict(params)
        if method != "get_trade_cal":
            symbols = result.get("symbol")
            symbols = [symbols] if isinstance(symbols, str) else symbols
            if not isinstance(symbols, list) or not 1 <= len(symbols) <= 2:
                raise ProviderError("explicit_sample_symbols_required")
            if any(not isinstance(value, str) or not _SYMBOL.fullmatch(value) for value in symbols):
                raise ProviderError("invalid_symbol")
            if len(set(symbols)) != len(symbols):
                raise ProviderError("duplicate_request_symbol")
            if len(self._sample_symbols | set(symbols)) > 2:
                raise ProviderError("sample_symbol_limit_reached")
            result["symbol"] = symbols
        if method != "get_stock_detail":
            start = _compact_date(result.get("start_date"))
            end = _compact_date(result.get("end_date"))
            if start > end or int(end[:4]) - int(start[:4]) > 5:
                raise ProviderError("invalid_date_range")
            result.update(start_date=start, end_date=end)
        elif result.get("date") is not None:
            result["date"] = _compact_date(result["date"])
        if method == "get_stock_daily":
            if result.get("st", True) is not True or result.get("indicator", "") not in ("", None):
                raise ProviderError("filtered_sample_not_allowed")
            result.update(st=True, indicator="")
        if method == "get_trade_cal" and result.get("exchange", "SH") != "SH":
            raise ProviderError("calendar_exchange_unverified")
        result.setdefault("fields", [])
        return result

    def fetch(self, method: str, params: dict) -> pd.DataFrame:
        start, tick, category = len(self._transfers), time.monotonic(), None
        try:
            if not self._entered:
                raise ProviderError("provider_not_authenticated")
            if self.max_calls is not None and self._fetch_calls >= self.max_calls:
                raise ProviderError("call_limit_reached")
            if self._cache_path.exists() or self._cache_path.is_symlink():
                raise ProviderError("unexpected_sdk_cache")
            bounded = self._params(method, params)
            fn = getattr(self._sdk, method)
            inspect.signature(fn).bind(**bounded)
            self._sample_symbols.update(bounded.get("symbol", []))
            self._fetch_calls += 1
            self._active_method = method
            with _quiet_sdk():
                result = fn(**bounded)
            if not isinstance(result, pd.DataFrame):
                raise ProviderError("unexpected_response_type")
            return result
        except Exception as exc:
            safe_error = self._failure(exc)
            category = safe_error.category
            raise safe_error from None
        except BaseException:
            category = 'interrupted'
            raise
        finally:
            self._finish_transfers(start, category)
            current = self.transfer_metrics()[start:]
            self.last_metrics = {'request_body_bytes': sum(m['request_body_bytes'] for m in current),
                                 'response_body_bytes': sum(m['response_body_bytes'] for m in current),
                                 'http_calls': len(current), 'sdk_elapsed_seconds': time.monotonic() - tick,
                                 'responses': current,
                                 'byte_scope': 'HTTP_body_before_decompression_excludes_headers_and_TCP'}
            self._active_method = None

    def __exit__(self, exc_type, exc, traceback):
        self._entered = False
        try:
            self._finish_transfers(category='interrupted' if exc_type else None)
            with _quiet_sdk():
                for client in reversed(self._clients):
                    try:
                        client.close()
                    except Exception as close_error:
                        self._failure(close_error)
                self._clients.clear()
                if self._stack is not None:
                    self._stack.close()
                    self._stack = None
        finally:
            self._sensitive_values = ()
            self._sdk = None
            if self._lock_held:
                _SESSION_LOCK.release()
                self._lock_held = False
        return False
