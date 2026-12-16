"""非 PandaData 外部数据源的统一受控 HTTP 守卫。

强制要求：仅限登记 HTTPS 主机、关闭环境代理劫持（trust_env=False）、
禁止自动重定向（allow_redirects=False）、流式响应字节上限与凭据回显阻断。
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from urllib.parse import urlparse

import requests

DEFAULT_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_TIMEOUT: tuple[float, float] = (10.0, 55.0)


class HttpGuardError(ValueError):
    """违反外部 HTTP 安全守卫边界（域名、协议、体积上限或凭据回显）。"""


def validate_https_url(url: str, *, allowed_hosts: Collection[str]) -> str:
    """校验 URL 必须为标准 HTTPS、无内嵌凭据、且主机命中白名单。"""
    if not isinstance(url, str) or not url:
        raise HttpGuardError("无效的外部请求地址")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    allowed = {item.lower() for item in allowed_hosts}
    if parsed.scheme != "https":
        raise HttpGuardError("外部受控请求仅允许 HTTPS")
    if parsed.username or parsed.password:
        raise HttpGuardError("禁止在请求地址中嵌入凭据")
    if parsed.port not in (None, 443):
        raise HttpGuardError("外部受控请求仅允许标准 443 端口")
    if host not in allowed:
        raise HttpGuardError(f"目标主机不在受控白名单内: {host or '<empty>'}")
    return url


def new_guarded_session() -> requests.Session:
    """创建隔离环境变量代理与 .netrc 的 requests.Session。"""
    session = requests.Session()
    session.trust_env = False
    return session


def read_bounded_body(
    response: requests.Response,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    chunk_size: int = 65536,
    secrets: Iterable[str] = (),
) -> bytes:
    """流式读取响应正文，强制限制最大字节数并阻断凭据明文回显。"""
    if max_bytes <= 0:
        raise ValueError("max_bytes 必须为正整数")
    buffer = bytearray()
    for chunk in response.iter_content(chunk_size):
        if not chunk:
            continue
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise HttpGuardError(f"响应正文超过上限 {max_bytes} 字节")
    body = bytes(buffer)
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 8 and secret.encode("utf-8") in body:
            raise HttpGuardError("响应正文意外包含凭据，已阻断")
    return body
