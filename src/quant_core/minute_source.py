"""Frozen day universes and HTTPS receipts for Shanghai/Shenzhen one-minute research."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .closing_update import latest as latest_closing, plan as closing_plan
from .infra.artifacts import json_new, utc_now
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .market_factor_store import current_market
from .infra.artifacts import file_reference
from .provider import PandaDataProvider, ProviderError
from .infra.publication import PublicationReader
from .research_dataset import is_shsz_ashare

KIND = "stock_minute_v1"
METHODS = {"plain": "get_stock_min", "post": "get_stock_min_post"}
DAILY_POST = "get_stock_daily_post"
PRICE = ["open", "high", "low", "close"]
FIELDS = ["symbol", "date", "minute", "datetime", *PRICE, "volume", "amount", "num_trades"]
DAILY_FIELDS = ["symbol", "date", *PRICE]
DAILY_TRADE_COUNT_FIELDS = ["symbol", "date", "num_trades"]
PATHS = {
    "get_stock_min": "/getStockMin",
    "get_stock_min_post": "/getStockMinPost",
    DAILY_POST: "/getStockDailyPost",
}


def build_plan(settings, start, end, batch_size=512):
    start_d, end_d = date.fromisoformat(start), date.fromisoformat(end)
    if start_d > end_d or not 1 <= batch_size <= 1000:
        raise ValueError("invalid_minute_plan")
    reader = PublicationReader(settings)
    closing = latest_closing(settings)
    if closing:
        base_ref = closing["baseline"]
        market = reader.json(base_ref)
    else:
        base_ref, market = current_market(settings)
    if not market:
        raise ValueError("minute_daily_release_missing")
    months = market["months"]
    sources = {}
    for period in pd.period_range(start_d, end_d, freq="M").astype(str):
        if period in months:
            m = months[period]
            for day in m["calendar"]:
                if start <= day <= end:
                    sources[day] = {
                        "kind": "history",
                        "daily": m["inputs"],
                        "source": m["source"],
                        "identity": m["inputs"],
                        "calendar": m["calendar"],
                    }
        elif not closing or period < closing["tracking_from"][:7]:
            raise ValueError("minute_expected_daily_month_missing:" + period)
    if closing and end >= closing["tracking_from"]:
        if end > closing["as_of"]:
            raise ValueError("minute_end_exceeds_frozen_daily_release")
        calendar = closing_plan(settings, through=end)
        anchor = months[max(months)]["inputs"]
        for day in calendar["dates"]:
            if start <= day <= end:
                if day not in closing["days"]:
                    raise ValueError("minute_expected_daily_partition_missing:" + day)
                item = closing["days"][day]
                sources[day] = {
                    "kind": "closing",
                    "daily": item["data"],
                    "source": item["source"],
                    "identity": anchor,
                    "calendar": calendar["calendars"][day[:4]],
                }
    if not sources:
        raise ValueError("no_published_sessions_in_range")
    return {
        "kind": KIND,
        "from": start,
        "through": end,
        "batch_size": batch_size,
        "frequency": "1m",
        "methods": METHODS,
        "days": dict(sorted(sources.items())),
        "market": base_ref,
        "closing": closing["release"] if closing else None,
    }


def day_reference(settings, day, source):
    reader = PublicationReader(settings)
    file = str(reader.file(source["daily"]))
    with duckdb.connect() as db:
        frame = db.execute(
            "select * from read_parquet(?,hive_partitioning=false) where trade_date=? order by stock_code",
            [file, day],
        ).df()
        if source["kind"] == "closing":
            ids = db.execute(
                """select stock_code,security_id,identity_warning from read_parquet(?,hive_partitioning=false)
                qualify trade_date=max(trade_date) over()""",
                [str(reader.file(source["identity"]))],
            ).df()
            if ids.stock_code.duplicated().any():
                raise ValueError("ambiguous_minute_identity_anchor")
            mapping = ids.set_index("stock_code")
            frame["security_id"] = frame.stock_code.map(mapping.security_id).fillna(frame.stock_code)
            frame["identity_warning"] |= frame.stock_code.map(mapping.identity_warning).eq(True)
    if (
        frame.empty
        or frame.stock_code.duplicated().any()
        or not frame.stock_code.map(is_shsz_ashare).all()
        or frame.is_suspended.isna().any()
        or frame.identity_warning.isna().any()
    ):
        raise ValueError("invalid_daily_minute_universe:" + day)
    frame["identity_warning"] |= frame.security_id.isna() | frame.security_id.duplicated(keep=False)
    return frame


def batches(frame, size):
    codes = sorted(frame.stock_code)
    # A small representative first batch is reused by the normal day run.
    sample = set(codes[:: max(1, len(codes) // 12)][:12]) | {codes[-1]}
    sample.update(c for c in ("000001.SZ", "600000.SH") if c in codes)
    sample.update(sorted(frame.loc[frame.is_suspended, "stock_code"])[:2])
    sample = set(sorted(sample)[:size])
    rest = [code for code in codes if code not in sample]
    return [sorted(sample), *(rest[i : i + size] for i in range(0, len(rest), size))]


def comparison_queries(settings, days, size):
    """The frozen daily partitions have post open/close. Obtain the missing daily high/low in monthly batches."""
    dates = sorted(days)
    if not dates or dates[0][:7] != dates[-1][:7]:
        raise ValueError("daily_comparison_requires_one_month")
    calendar_days = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days + 1
    size = min(size, 20000 // calendar_days)
    reader = PublicationReader(settings)
    inputs = sorted({str(reader.file(source["daily"])) for source in days.values()})
    with duckdb.connect() as db:
        symbols = [
            r[0]
            for r in db.execute(
                """select distinct stock_code from
            read_parquet(?,hive_partitioning=false) where cast(trade_date as date) between ? and ?
            order by stock_code""",
                [inputs, dates[0], dates[-1]],
            ).fetchall()
        ]
    return [
        parameters(DAILY_POST, symbols[i : i + size], dates[0], dates[-1])
        for i in range(0, len(symbols), size)
    ]


def parameters(method, symbols, start, end=None):
    start = date.fromisoformat(start)
    end = date.fromisoformat(end) if end else start
    if (
        method not in PATHS
        or not symbols
        or sorted(set(symbols)) != symbols
        or len(symbols) > 1000
        or not all(is_shsz_ashare(s) for s in symbols)
    ):
        raise ValueError("invalid_minute_request_scope")
    if method != DAILY_POST and end != start:
        raise ValueError("minute_fetch_requires_single_day")
    if not 0 <= (end - start).days <= 31:
        raise ValueError("invalid_daily_comparison_window")
    args = dict(symbol=symbols.copy(), start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"))
    if method == DAILY_POST:
        return args | dict(fields=DAILY_FIELDS.copy(), indicator="", st=True)
    return args | dict(fields=FIELDS.copy(), frequency="1m")


class MinuteProvider(PandaDataProvider):
    def __init__(self, settings):
        super().__init__(settings, allow_http=False, timeout=105)
        self.approved = None

    def _params(self, method, params):
        if self.approved != (method, params):
            raise ProviderError("request_outside_minute_plan")
        return {k: v.copy() if isinstance(v, list) else v for k, v in params.items()}

    def fetch_wire(self, method, params):
        from panda_data.exceptions import ServiceError
        from panda_data.transport.http import HTTPClient

        start = date.fromisoformat(params["start_date"]).isoformat()
        end = date.fromisoformat(params["end_date"]).isoformat()
        expected = parameters(method, params["symbol"], start, end)
        if method == DAILY_POST and start == end and params.get("fields") == DAILY_TRADE_COUNT_FIELDS:
            expected["fields"] = DAILY_TRADE_COUNT_FIELDS.copy()
        if params != expected:
            raise ProviderError("request_outside_minute_plan")
        original = HTTPClient._parse_response
        captured = bytearray()
        info: dict[str, Any] = {}

        def capture(client, response, endpoint=""):
            path = urlsplit(response.geturl()).path
            if not path.endswith(PATHS[method]):
                raise ProviderError("unexpected_minute_endpoint")
            info.update(
                http_status=response.getcode(),
                endpoint=path,
                content_type=response.headers.get("Content-Type", ""),
                encoding=response.headers.get("Content-Encoding") or "",
                content_length=response.headers.get("Content-Length"),
            )
            measured_read = response.read

            def read(*args, **kwargs):
                chunk = measured_read(*args, **kwargs)
                captured.extend(chunk)
                return chunk

            with patch.object(response, "read", read):
                try:
                    result = original(client, response, endpoint)
                except ServiceError as error:
                    if error.code is not None or not str(error).startswith("Failed to read Parquet file:"):
                        raise
                    info["sdk_decode_error"] = type(error.__cause__ or error).__name__
                    frame = decode_received_parquet(self.settings, captured, info, params)
                    info["decoder"] = "duckdb_wire_after_sdk_decode_error"
                    result = {"__dataframe__": frame, "data": frame}
            info["sdk_code"] = result.get("code") if isinstance(result, dict) else None
            return result

        self.approved = (method, params)
        try:
            with patch.object(HTTPClient, "_parse_response", capture):
                frame = self.fetch(method, params)
        except ProviderError:
            if info.get("sdk_decode_error") and captured[:4] == captured[-4:] == b"PAR1":
                folder = raw_folder(self.settings, method, params) / "decode_failures"
                wire = store_wire(folder, captured, ".parquet")
                attempts = self.last_metrics.get("responses", [])
                if attempts:
                    receipt = folder / (attempts[-1]["request_id"] + ".json")
                    json_new(
                        receipt,
                        dict(
                            method=method,
                            params=params,
                            wire=file_reference(self.settings, wire),
                            response=info,
                            metrics=self.last_metrics,
                            observed_at=utc_now(),
                        ),
                    )
            raise
        finally:
            self.approved = None
        if (
            info.get("http_status") != 200
            or str(info.get("sdk_code")) not in ("0", "200", "None")
            or len(captured) != self.last_metrics["response_body_bytes"]
            or self.last_metrics["http_calls"] != 1
        ):
            raise ProviderError("invalid_minute_business_response")
        return frame, bytes(captured), info


def decode_received_parquet(settings, body, info, params):
    """Recover only a complete successful business body's local Parquet decoding, without another transfer."""
    declared = info["content_length"]
    if (
        info["http_status"] != 200
        or "parquet" not in info["content_type"].lower()
        or info["encoding"].lower() not in ("", "identity")
        or (declared is not None and str(declared) != str(len(body)))
        or body[:4] != b"PAR1"
        or body[-4:] != b"PAR1"
    ):
        raise ProviderError("minute_wire_decode_not_verifiable")
    folder = settings.raw / KIND
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".decode-", dir=folder) as tmp:
        file = Path(tmp) / "received.parquet"
        file.write_bytes(body)
        try:
            with duckdb.connect(config={"threads": 1}) as db:
                frame = db.execute("select * from read_parquet(?,hive_partitioning=false)", [str(file)]).df()
        except duckdb.Error:
            raise ProviderError("minute_wire_decode_not_verifiable") from None
    if (
        set(frame) != set(params["fields"])
        or not frame.symbol.isin(params["symbol"]).all()
        or not frame.date.astype(str).between(params["start_date"], params["end_date"]).all()
    ):
        raise ProviderError("minute_wire_decode_not_verifiable")
    return frame


def raw_folder(settings, method, params):
    key = fingerprint({"sdk": "1.0.4", "method": method, "params": params})
    return settings.raw / KIND / method / params["start_date"][:6] / key


def cached_raw(settings, method, params):
    folder = raw_folder(settings, method, params)
    manifest = folder / "receipt.json"
    if not manifest.exists():
        return None
    rec = json.loads(manifest.read_bytes())
    if rec["method"] != method or rec["params"] != params:
        raise ValueError("minute_receipt_request_mismatch")
    reader = PublicationReader(settings)
    for key in ("wire", "data"):
        reader.file(rec[key])
    return file_reference(settings, manifest)


def store_wire(folder, body, suffix):
    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(body).hexdigest()
    wire = folder / (digest + suffix)
    if not wire.exists():
        tmp = folder / (".partial-" + uuid.uuid4().hex)
        try:
            tmp.write_bytes(body)
            os.rename(tmp, wire)
        finally:
            tmp.unlink(missing_ok=True)
    if sha256(wire) != digest:
        raise ValueError("minute_raw_body_checksum")
    return wire


def save_response(settings, provider, method, params):
    # Caller holds the minute writer lock. Publish the immutable receipt last.
    frame, body, info = provider.fetch_wire(method, params)
    folder = raw_folder(settings, method, params)
    is_parquet = body[:4] == body[-4:] == b"PAR1"
    if not is_parquet and any(
        v.encode() in body for v in provider.sensitive_values if isinstance(v, str) and len(v) >= 4
    ):
        raise ProviderError("unexpected_sensitive_business_response")
    wire = store_wire(folder, body, ".parquet" if is_parquet else ".body")
    data = wire
    if not is_parquet:
        data = folder / (wire.stem + "-sdk.parquet")
        if not data.exists():
            if frame.empty and not len(frame.columns):
                frame = pd.DataFrame(columns=params["fields"])
            parquet_new(frame, data)
    with duckdb.connect() as db:
        actual = db.execute(
            "select count(*) from read_parquet(?, hive_partitioning=false)", [str(data)]
        ).fetchall()[0][0]
    if actual != len(frame):
        raise ValueError("minute_wire_sdk_row_mismatch")
    receipt = dict(
        method=method,
        params=params,
        observed_at=utc_now(),
        sdk_version=provider.meta["sdk_version"],
        reader_sha256=provider.meta["source_hashes"]["readers/market_reader.py"],
        gateway=provider.meta["gateway"],
        wire=file_reference(settings, wire),
        data=file_reference(settings, data),
        rows=actual,
        wire_bytes=len(body),
        missing_fields=sorted(set(params["fields"]) - set(frame.columns)) if actual else [],
        response=info,
        metrics=provider.last_metrics,
    )
    json_new(folder / "receipt.json", receipt)
    return file_reference(settings, folder / "receipt.json")
