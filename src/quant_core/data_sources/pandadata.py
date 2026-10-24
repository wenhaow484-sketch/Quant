"""PandaData 1.0.4 有界只读调用、凭据保护和运行能力检查。"""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
import hashlib
import importlib
import importlib.metadata
import inspect
import io
import logging
import os
from pathlib import Path
import re
import time
import tomllib
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import OpenerDirector

import pandas as pd

from ..config import PROJECT_ROOT, resolve_config_path


METHODS = ("get_stock_daily", "get_stock_detail", "get_stock_status_change", "get_trade_list", "get_trade_cal")
SECRET_KEY = re.compile(r"password|passwd|token|authorization|credential|username|secret", re.I)


def scrub(value, secrets=()):
    """报告不保存凭据、SDK 日志和异常原文；原始业务数据仅作必要脱敏。"""
    if isinstance(value, dict):
        return {str(k): "[REDACTED]" if SECRET_KEY.search(str(k)) and str(k) != "credentials_persisted" else scrub(v, secrets) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [scrub(v, secrets) for v in value]
    if isinstance(value, str):
        for secret in sorted((s for s in secrets if s), key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
    return value


def classify_error(exc):
    code = getattr(exc, "code", None)
    # init_token 会重新包装 ServiceError 并丢失 code；只提取固定数字，不保存异常全文。
    message = str(exc)
    if code is None:
        match = re.search(r"(?:错误码\s*|HTTP\s+)(\d{3,6})", message)
        code = int(match.group(1)) if match else None
    if any(w in message.lower() for w in ("certificate_verify_failed", "certificate verify failed", "证书")):
        category = "tls_certificate"
    elif code in {401, *range(200001, 200008)} or type(exc).__name__ == "AuthenticationError":
        category = "authentication"
    elif code in {403, *range(200101, 200105)}:
        category = "permission"
    elif code in {400002} or any(w in message.lower() for w in ("timed out", "timeout", "connection", "urlopen", "getaddrinfo")):
        category = "network_or_timeout"
    elif code in range(100000, 100009):
        category = "invalid_request"
    elif code in range(500001, 500007) or code == 429:
        category = "rate_limit"
    else:
        category = "interface_exception"
    result = {"category": category, "code": code, "exception_type": type(exc).__name__}
    if category == "tls_certificate":
        result["tls_reason"] = next((w for w in ("self-signed", "hostname mismatch", "expired", "unable to get local issuer certificate", "unable to verify the first certificate") if w in message.lower()), "unknown")
    return result


@dataclass(repr=False)
class Credentials:
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    base_url: str = field(default="", repr=False)

    @property
    def ready(self):
        return bool(self.username and self.password)


def load_credentials(config_path=None):
    with (PROJECT_ROOT / "config/settings.example.toml").open("rb") as handle:
        defaults = tomllib.load(handle).get("pandadata", {})
    with resolve_config_path(config_path).open("rb") as handle:
        local = tomllib.load(handle).get("pandadata", {})
    values = defaults | local
    return Credentials(
        os.getenv("PANDA_DATA_USERNAME") or os.getenv("DEFAULT_USERNAME") or values.get("username", ""),
        os.getenv("PANDA_DATA_PASSWORD") or os.getenv("DEFAULT_PASSWORD") or values.get("password", ""),
        os.getenv("PANDA_DATA_BASE_URL") or values.get("base_url", ""),
    )


@contextmanager
def quiet_sdk():
    # SDK 可能把错误响应、账号或 Token 打到日志；不转存这些输出。
    previous = logging.root.manager.disable
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        logging.disable(logging.CRITICAL)
        try:
            yield
        finally:
            logging.disable(previous)


class PandaDataClient:
    def __init__(self, timeout=15):
        self.timeout = timeout
        self.secrets = []
        self.authenticated = False
        self.sdk = None
        self.probe = {}
        try:
            with quiet_sdk():
                self.sdk = importlib.import_module("panda_data")
            self.probe = {"status": "PASS", "sdk_version": importlib.metadata.version("panda_data"), "signatures": {}, "source_hashes": {}}
            for name in METHODS:
                fn = getattr(self.sdk, name)
                self.probe["signatures"][name] = str(inspect.signature(fn))
                source = Path(inspect.getsourcefile(fn))
                self.probe["source_hashes"][name] = hashlib.sha256(source.read_bytes()).hexdigest()
            validator = importlib.import_module("panda_data.utils.param_check_utils").validate_exchange
            self.probe["exchange_validation"] = {}
            for exchange in ("SH", "SZ", "BJ"):
                try:
                    validator(exchange)
                    self.probe["exchange_validation"][exchange] = "accepted_locally"
                except Exception as exc:
                    self.probe["exchange_validation"][exchange] = classify_error(exc)
        except Exception as exc:
            self.probe = {"status": "ERROR", **classify_error(exc)}

    def authenticate(self, credentials):
        if self.probe["status"] != "PASS":
            return {"status": "ERROR", "category": "sdk_unavailable"}
        if not credentials.ready:
            return {"status": "UNVERIFIED", "category": "credentials_missing", "remote_attempted": False}
        # SDK 1.0.4 默认写安装目录下 user.json。审计只保留内存认证，禁止该隐式写入。
        if self.probe["sdk_version"] != "1.0.4":
            return {"status": "UNVERIFIED", "category": "sdk_version_requires_review", "remote_attempted": False}
        parts = urlsplit(credentials.base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            return {"status": "ERROR", "category": "invalid_base_url", "remote_attempted": False}
        self.secrets = [credentials.username, credentials.password, hashlib.md5(credentials.password.encode()).hexdigest()]
        auth = importlib.import_module("panda_data.auth_manager")
        # 保留SDK退出清理行为；已有缓存时不启动客户端，避免覆盖或清理他人会话。
        if Path(auth._get_user_json_path()).exists():
            return {"status": "UNVERIFIED", "category": "existing_sdk_cache_requires_review", "remote_attempted": False}
        login = importlib.import_module("panda_data.readers.init_token")
        original = login.HTTPClientConfig
        connection = {"transport": parts.scheme, "service_origin": f"{parts.scheme}://{parts.netloc}", "credentials_persisted": False}
        try:
            with quiet_sdk(), patch.object(auth, "_persist_credentials", return_value=None), patch.object(
                login, "HTTPClientConfig", side_effect=lambda **kw: original(**(kw | {"timeout": self.timeout, "max_retries": 0}))
            ):
                token = self.sdk.init_token(username=credentials.username, password=credentials.password, base_url=credentials.base_url)
                self.secrets.append(token)
                self.sdk.init(username=credentials.username, password=credentials.password, base_url=credentials.base_url, timeout=self.timeout, max_retries=0)
                self.authenticated = bool(self.sdk.is_authenticated())
            return connection | {"status": "PASS" if self.authenticated else "ERROR", "category": "authenticated" if self.authenticated else "invalid_session", "remote_attempted": True}
        except Exception as exc:
            return connection | {"status": "ERROR", "remote_attempted": True, **classify_error(exc)}

    def call(self, method, params):
        start = time.monotonic()
        record = {"method": method, "params": params, "remote_attempted": False}
        if not self.authenticated:
            return None, record | {"status": "UNVERIFIED", "category": "authentication_not_established", "elapsed_seconds": 0}
        try:
            fn = getattr(self.sdk, method)
            inspect.signature(fn).bind(**params)
            auth = importlib.import_module("panda_data.auth_manager")
            original_open = OpenerDirector.open
            def observed_open(opener, *args, **kwargs):
                record["remote_attempted"] = True
                return original_open(opener, *args, **kwargs)
            with quiet_sdk(), patch.object(auth, "_persist_credentials", return_value=None), patch.object(OpenerDirector, "open", new=observed_open):
                record["sdk_invoked"] = True
                frame = fn(**params)
            if not isinstance(frame, pd.DataFrame):
                raise TypeError("PandaData response is not DataFrame")
            record.update(status="PASS", category="empty_response" if frame.empty else "response_received", rows=len(frame), columns=list(frame.columns))
            return frame, record | {"elapsed_seconds": round(time.monotonic() - start, 3)}
        except Exception as exc:
            return None, record | {"status": "ERROR", **classify_error(exc), "elapsed_seconds": round(time.monotonic() - start, 3)}
