"""Bounded PandaData Dragon/Tiger requests and immutable business receipts."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
import json
import re

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .infra.artifacts import json_new, utc_now
from .infra.parquet import parquet_new
from .infra.publication import update_pointer
from .infra.artifacts import file_reference
from .minute_source import store_wire
from .provider import PandaDataProvider, ProviderError
from .infra.publication import PublicationReader
from .research_dataset import is_shsz_ashare

KIND = "stock_lhb_v1"
LIST = "get_lhb_list"
DETAIL = "get_lhb_detail"
FIELDS = {
    LIST: (
        "symbol",
        "date",
        "type",
        "reason",
        "amount",
        "volume",
        "amplitude",
        "change_rate",
        "deviation",
        "turnover",
        "start_date",
        "end_date",
    ),
    DETAIL: ("symbol", "date", "type", "reason", "side", "rank", "agency", "b_value", "s_value"),
}
PATHS = {LIST: "/getAbnormalData", DETAIL: "/getAbnormalDetailData"}
BATCH_SIZE = 500


def parameters(method, day, symbols=None):
    if method not in FIELDS:
        raise ValueError("unregistered_lhb_method")
    compact = date.fromisoformat(day).strftime("%Y%m%d")
    params = dict(start_date=compact, end_date=compact)
    if symbols is not None:
        if (
            not symbols
            or len(symbols) > BATCH_SIZE
            or symbols != sorted(set(symbols))
            or not all(is_shsz_ashare(s) for s in symbols)
        ):
            raise ValueError("invalid_lhb_symbol_batch")
        params["symbol"] = list(symbols)
    return params


def request_folder(settings, method, params):
    return (
        settings.raw
        / KIND
        / params["start_date"][:6]
        / params["start_date"]
        / method
        / ("all" if "symbol" not in params else fingerprint(params["symbol"]))
    )


def normalize_wire(settings, body):
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "received.parquet"
        path.write_bytes(body)
        with duckdb.connect(config={"threads": 1}) as db:
            return db.execute("select * from read_parquet(?,hive_partitioning=false)", [str(path)]).df()


def business_failure(body):
    """Record only a numeric code and a fixed classification, never the supplier's raw error text."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(payload, dict) or str(payload.get("code")) in ("0", "200", "None"):
        return None
    code = str(payload.get("code"))
    msg = str(payload.get("message") or payload.get("msg") or "").lower()
    if not re.fullmatch(r"[0-9]{1,9}", code):
        code = "other"
    if (
        code == "500009"
        or any(x in msg for x in ("每日", "当日", "今日", "今天", "daily", "流量已", "流量超"))
        and any(x in msg for x in ("上限", "超", "用完", "限制", "limit", "不足", "耗尽", "配额"))
    ):
        category = "supplier_daily_limit"
    elif any(x in msg for x in ("频繁", "限流", "频率", "每分钟", "rate limit", "too many", "调用过快")):
        category = "rate_limit"
    elif any(x in msg for x in ("token", "认证", "登录", "login")) or code in ("401", "200002", "200004"):
        category = "authentication"
    elif any(x in msg for x in ("权限", "订阅", "未购买")) or code == "403":
        category = "permission"
    else:
        category = "supplier_code_" + code
    return dict(category=category, code=code)


class LhbProvider(PandaDataProvider):
    def __init__(self, settings):
        super().__init__(settings, allow_http=False, timeout=45)
        self._approved_lhb = None

    def _params(self, method, params):
        if self._approved_lhb != (method, params):
            raise ProviderError("request_outside_lhb_plan")
        return dict(params)

    def receive(self, method, params):
        from panda_data.exceptions import ServiceError
        from panda_data.transport.http import HTTPClient

        day = date.fromisoformat(params["start_date"]).isoformat()
        if parameters(method, day, params.get("symbol")) != params:
            raise ValueError("invalid_lhb_request")
        original = HTTPClient._parse_response
        body = bytearray()
        info = {}

        def capture(client, response, endpoint=""):
            path = urlsplit(response.geturl()).path
            if not path.endswith(PATHS[method]) or response.getcode() != 200:
                raise ProviderError("unexpected_lhb_endpoint_or_status")
            info.update(
                endpoint=path,
                http_status=200,
                content_type=response.headers.get("Content-Type", ""),
                encoding=response.headers.get("Content-Encoding", ""),
                content_length=response.headers.get("Content-Length"),
            )
            reader = response.read

            def read(*args, **kwargs):
                chunk = reader(*args, **kwargs)
                body.extend(chunk)
                return chunk

            with patch.object(response, "read", read):
                try:
                    parsed = original(client, response, endpoint)
                except ServiceError as exc:
                    if (
                        not str(exc).startswith("Failed to read Parquet file:")
                        or body[:4] != b"PAR1"
                        or body[-4:] != b"PAR1"
                    ):
                        raise
                    frame = normalize_wire(self.settings, body)
                    parsed = {"__dataframe__": frame, "data": frame}
            if not isinstance(parsed, dict) or str(parsed.get("code")) not in ("0", "200", "None"):
                raise ProviderError("invalid_lhb_business_response")
            info["sdk_code"] = parsed.get("code")
            return parsed

        self._approved_lhb = (method, params)
        self.business_error = None
        try:
            with patch.object(HTTPClient, "_parse_response", capture):
                frame = self.fetch(method, params)
        except ProviderError:
            self.business_error = business_failure(body)
            if self.business_error:
                raise ProviderError(self.business_error["category"]) from None
            raise
        finally:
            self._approved_lhb = None
        size = len(body)
        if (
            not size
            or self.last_metrics["http_calls"] != 1
            or size != self.last_metrics["response_body_bytes"]
            or (info.get("content_length") is not None and int(info["content_length"]) != size)
        ):
            raise ProviderError("incomplete_lhb_business_response")
        if "json" in info["content_type"].lower() and not info["encoding"]:
            payload = json.loads(body)
            if not isinstance(payload, dict) or str(payload.get("code")) not in ("0", "200"):
                raise ProviderError("unverified_lhb_json_envelope")
            if isinstance(payload.get("data"), list) and len(payload["data"]) != len(frame):
                raise ProviderError("lhb_json_sdk_row_mismatch")
        if body[:4] != b"PAR1" and any(x.encode() in body for x in self.sensitive_values if len(x) >= 4):
            raise ProviderError("unexpected_sensitive_business_response")
        return frame, bytes(body), info


def get_receipt(settings, method, day, symbols=None, *, provider=None, refresh=False):
    """Verify a cached raw capture or take one new revision under the job's single writer lock."""
    params = parameters(method, day, symbols)
    folder = request_folder(settings, method, params)
    pointer = folder / "latest.json"
    if pointer.is_file() and not refresh:
        ref = json.loads(pointer.read_bytes())
        reader = PublicationReader(settings)
        rec = reader.json(ref)
        if rec["method"] != method or rec["params"] != params:
            raise ValueError("lhb_cached_request_mismatch")
        reader.file(rec["wire"])
        reader.file(rec["data"])
        return ref, rec
    if provider is None:
        raise FileNotFoundError("lhb_raw_missing")
    frame, body, info = provider.receive(method, params)
    observed_at = utc_now()
    binary = body[:4] == body[-4:] == b"PAR1"
    wire = store_wire(folder, body, ".parquet" if binary else ".body")
    data = wire if binary else folder / (wire.stem + "-sdk.parquet")
    if not data.exists():
        parquet_new(frame if len(frame.columns) else pd.DataFrame(columns=FIELDS[method]), data)
    with duckdb.connect(config={"threads": 1}) as db:
        count = db.execute(
            "select count(*) from read_parquet(?,hive_partitioning=false)", [str(data)]
        ).fetchall()[0][0]
    if count != len(frame):
        raise ValueError("lhb_raw_row_count_mismatch")
    rec = dict(
        method=method,
        params=params,
        observed_at=observed_at,
        rows=count,
        wire_bytes=len(body),
        wire=file_reference(settings, wire),
        data=file_reference(settings, data),
        response=info,
        sdk_version=provider.meta["sdk_version"],
        gateway=provider.meta["gateway"],
        reader_sha256=provider.meta["source_hashes"]["readers/market_reference_reader.py"],
        metrics=provider.last_metrics,
    )
    target = folder / (provider.last_metrics["responses"][0]["request_id"] + ".json")
    json_new(target, rec)
    ref = file_reference(settings, target)
    update_pointer(pointer, ref)
    return ref, rec


def read_frame(settings, rec, db):
    path = PublicationReader(settings).file(rec["data"])
    frame = db.execute("select * from read_parquet(?,hive_partitioning=false)", [str(path)]).df()
    if len(frame) != rec["rows"]:
        raise ValueError("lhb_raw_count_changed")
    fields = FIELDS[rec["method"]]
    if frame.empty:
        return pd.DataFrame(columns=fields)
    if not set(fields).issubset(frame.columns) or frame.columns.duplicated().any():
        raise ValueError("lhb_unexpected_schema")
    frame = frame.loc[:, list(fields)].copy()
    params = rec["params"]
    if not frame.date.astype(str).eq(params["start_date"]).all() or (
        "symbol" in params and not frame.symbol.isin(params["symbol"]).all()
    ):
        raise ValueError("lhb_outside_request_scope")
    return frame
