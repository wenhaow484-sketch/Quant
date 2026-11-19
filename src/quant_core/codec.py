"""原始值无损封装；普通字段仍作为原名 Parquet 列保存。"""
import base64
from datetime import date, datetime
import hashlib
import json
import math
import re
import numpy as np
import pandas as pd

SENSITIVE = re.compile(r"password|passwd|token|authorization|username|secret|credential|api.?key", re.I)


def _secret_bytes(secrets):
    # 供应商返回二进制字段时，也不能通过 Base64 绕过已知凭据脱敏。
    values = {s.encode("utf-8") if isinstance(s, str) else bytes(s)
              for s in secrets if isinstance(s, (str, bytes, bytearray, memoryview)) and len(s)}
    return sorted(values, key=len, reverse=True)


def pack(value, secrets=()):
    if type(value) is str and isinstance(secrets, tuple) and not secrets:
        return value
    if type(value) in (int, bool) or (type(value) is float and math.isfinite(value)):
        return value
    if value is None: return {"$type":"none"}
    if value is pd.NA: return {"$type":"pd_na"}
    if value is pd.NaT: return {"$type":"nat"}
    if isinstance(value, np.generic): value = value.item()
    if isinstance(value, (pd.Timestamp, datetime)):
        return {"$type":"timestamp", "value":value.isoformat()}
    if isinstance(value, date): return {"$type":"date", "value":value.isoformat()}
    if isinstance(value, bytes):
        for secret in _secret_bytes(secrets):
            value = value.replace(secret, b"[REDACTED]")
        return {"$type":"bytes", "value":base64.b64encode(value).decode()}
    if isinstance(value, float) and not math.isfinite(value): return {"$type":"float", "value":str(value)}
    if isinstance(value, str):
        for secret in _secret_bytes(secrets):
            try:
                text = secret.decode("utf-8")
            except UnicodeDecodeError:
                continue
            value = value.replace(text, "[REDACTED]")
        return value
    if isinstance(value, (bool,int,float)): return value
    if isinstance(value, dict):
        return {"$type":"dict", "value":[[pack(k,secrets),"[REDACTED]" if SENSITIVE.search(str(k)) else pack(v,secrets)] for k,v in value.items()]}
    if isinstance(value, (tuple,list)):
        return {"$type":"tuple" if isinstance(value,tuple) else "list", "value":[pack(v,secrets) for v in value]}
    raise TypeError("不支持无损编码的原始类型")


def unpack(value):
    if not isinstance(value,dict) or "$type" not in value: return value
    t=value["$type"]
    if t=="none": return None
    if t=="pd_na": return pd.NA
    if t=="nat": return pd.NaT
    if t=="timestamp": return pd.Timestamp(value["value"])
    if t=="date": return date.fromisoformat(value["value"])
    if t=="bytes": return base64.b64decode(value["value"])
    if t=="float": return float(value["value"])
    if t=="dict": return {unpack(k):unpack(v) for k,v in value["value"]}
    items=[unpack(v) for v in value["value"]]
    return tuple(items) if t=="tuple" else items


def _columns(frame):
    if not frame.columns.is_unique or not all(isinstance(c,str) for c in frame.columns):
        raise ValueError("Raw 只支持唯一字符串列名，拒绝静默改列")
    if any(c.startswith("__raw_") for c in frame.columns): raise ValueError("原字段与保留列名冲突")
    return list(frame.columns)


def _packed_rows(frame, columns, secrets):
    hidden = [bool(SENSITIVE.search(c)) for c in columns]
    # 按列保留标量类型，避免逐单元iloc；无列但有索引的帧仍须保留全部行。
    values=frame.itertuples(index=False,name=None) if columns else (() for _ in range(len(frame)))
    for row in values:
        yield ["[REDACTED]" if redact else pack(value,secrets) for redact,value in zip(hidden,row)]


_encode_row = json.JSONEncoder(ensure_ascii=False,allow_nan=False,separators=(",",":")).encode


def _metadata(frame, columns, payload_hash):
    return {"columns":columns,"dtypes":{c:str(t) for c,t in frame.dtypes.items()},"index_names":list(frame.index.names),
            "index_kind":type(frame.index).__name__,"redacted_columns":[c for c in columns if SENSITIVE.search(c)],
            "rows":len(frame),"raw_kind":"sdk_response_dataframe","payload_sha256":payload_hash}


def frame_metadata(frame, secrets=()):
    """Calculate the stored payload digest without materializing a second table."""
    columns = _columns(frame)
    digest = hashlib.sha256()
    for i, row in enumerate(_packed_rows(frame, columns, secrets)):
        if i:
            digest.update(b"\n")
        digest.update(_encode_row(row).encode("utf-8"))
    return _metadata(frame, columns, digest.hexdigest())


def encode_frame(frame, secrets=()):
    columns = _columns(frame)
    rows = list(_packed_rows(frame,columns,secrets))
    payload = [_encode_row(row) for row in rows]
    native=pd.DataFrame([[unpack(v) for v in row] for row in rows],columns=columns)
    native["__raw_ordinal"]=pd.Series(range(len(frame)),dtype="int64")
    native["__raw_index"]=pd.Series([json.dumps(pack(v,secrets),ensure_ascii=False,allow_nan=False) for v in frame.index],dtype="str")
    native["__raw_payload"]=pd.Series(payload,dtype="str")
    meta = _metadata(frame, columns, hashlib.sha256("\n".join(payload).encode()).hexdigest())
    return native,meta


def decode_frame(stored, meta):
    ordered=stored.sort_values("__raw_ordinal")
    result=pd.DataFrame([[unpack(v) for v in json.loads(row)] for row in ordered["__raw_payload"]],columns=meta["columns"])
    for c,dtype in meta["dtypes"].items():
        if c not in meta["redacted_columns"]:
            try: result[c]=result[c].astype(dtype)
            except (TypeError,ValueError): raise ValueError("Raw dtype 恢复失败") from None
    index=[unpack(json.loads(v)) for v in ordered["__raw_index"]]
    result.index=pd.MultiIndex.from_tuples(index,names=meta["index_names"]) if meta["index_kind"]=="MultiIndex" else pd.Index(index,name=meta["index_names"][0])
    return result
