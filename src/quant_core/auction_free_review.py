"""Verify outstanding small opening-auction volumes against the two daily iFinD fields."""
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json

import duckdb

from .auction_history_sources import load_pointer
from .auction_named_review import review_folder
from .bulk_month import fingerprint
from .ifind_auction_job import Client
from .lake import quote, utc_now
from .market_factor_store import update_pointer, write_object
from .market_month import file_reference
from .minute_quality import immutable_parquet
from .opening_auction import KIND, VOLUME, base_catalog, releases
from .published_experiments import PublicationReader
from .research_dataset import is_shsz_ashare


FIRST, LAST = "2021-12-01", "2026-11-30"
DS, BASIC, HF = "date_sequence", "basic_data_service", "high_frequency"
POLICY_NAMES = {DS:"dateSequence", BASIC:"basicData", HF:"highFrequency"}


def folder(settings):
    return review_folder(settings) / "free_20211201_20261130"


def query(channel, day, codes):
    if (day < FIRST or day > LAST or not codes or len(set(codes)) != len(codes)
            or not all(is_shsz_ashare(code) for code in codes)):
        raise ValueError("invalid_free_review_scope")
    result = {"codes": ",".join(codes)}
    if channel == BASIC:
        return result | {"indipara": [{"indicator": VOLUME, "indiparams": [day]}]}
    if channel == DS:
        return result | dict(indipara=[{"indicator": VOLUME, "indiparams": []}], startdate=day, enddate=day,
                             functionpara={"Interval": "D", "Days": "Tradedays", "Fill": "Blank"})
    if channel == HF:
        stamp = day + " 09:30:00"
        return result | dict(indicators="volume", starttime=stamp, endtime=stamp,
                             functionpara={"Interval": "1", "CPS": "no", "Fill": "Original"})
    raise ValueError("unknown_free_review_channel")


def decode(raw, day, codes):
    channel = raw["endpoint"]
    if (raw["provider"] != "ifind_data_api" or raw["query"] != query(channel, day, codes)
            or raw["response"].get("errorcode") != 0):
        raise ValueError("wrong_free_auction_receipt")
    tables = raw["response"]["tables"]
    if not isinstance(tables, list):
        raise ValueError("invalid_free_auction_response")
    wanted, seen, rows = set(codes), set(), {}
    field = "volume" if channel == HF else VOLUME
    for item in tables:
        code = item["thscode"]
        if code not in wanted or code in seen:
            raise ValueError("unexpected_or_duplicate_security")
        seen.add(code)
        table = item["table"]
        if not isinstance(table, dict):
            raise ValueError("invalid_free_volume_table")
        if field not in table or table[field] is None:
            rows[code] = ("missing_field", None)
            continue
        series = table[field]
        if not isinstance(series, list) or len(series) > 1:
            raise ValueError("invalid_share_series")
        if channel != BASIC:
            times = item.get("time") or []
            stamp = datetime.fromisoformat(day + (" 09:30:00" if channel == HF else " 00:00:00"))
            if len(times) != len(series) or (times and datetime.fromisoformat(times[0]) != stamp):
                raise ValueError("invalid_share_timestamp")
        elif item.get("time") and (len(item["time"])!=1 or datetime.fromisoformat(item["time"][0]).date().isoformat()!=day):
            raise ValueError("wrong_free_basic_date")
        if not series or series[0] is None:
            rows[code] = ("blank", None)
            continue
        try:
            value = Decimal(str(series[0]))
        except InvalidOperation:
            value = Decimal("NaN")
        if not value.is_finite() or value != value.to_integral_value() or value < 0 or value >= 2**63:
            rows[code] = ("invalid", None)
        else:
            rows[code] = ("zero" if value == 0 else "positive", int(value))
    return {c: rows.get(c, ("missing_code", None)) for c in codes}


def freeze(settings):
    root = folder(settings)
    root.mkdir(parents=True, exist_ok=True)
    reader = PublicationReader(settings)
    if (root/"plan.json").is_file():
        ref = load_pointer(root/"plan.json")
        return ref, reader.json(ref)
    named_root = review_folder(settings)
    parent_ref = reader.json(load_pointer(named_root/"acceptance_latest.json"))["acceptance"]
    parent = reader.json(parent_ref)
    active = releases(settings)
    if any(active[d]["ref"] != ref for d,ref in parent["manifests"].items()):
        raise ValueError("auction_version_moved_before_free_review")
    low_ref = load_pointer(named_root/"target.json")
    original = reader.file(reader.json(low_ref)["data"])
    with base_catalog(settings) as db:
        db.execute("set threads=3")
        sql = f"""select t.day,t.code,t.screen_shares,a.status from read_parquet({quote(original)}) t
            join auction_base_daily a on t.day::date=a.trade_date and t.code=a.stock_code
            where t.day between '{FIRST}' and '{LAST}' and t.screen_shares between 1 and 10000
              and a.status in ('screen_only_unconfirmed','screen_amount_unverified','screen_volume_conflict')
              and a.auction_volume_shares is null and a.auction_amount_cny is null
              and try_cast(a.screen_volume_as_reported as decimal(22,4))=t.screen_shares
            order by t.day,t.code"""
        path = immutable_parquet(db,sql,root/"targets.parquet")
        n, distinct, days = db.execute("select count(*),count(distinct (day,code)),count(distinct day) from read_parquet(?)",[str(path)]).fetchone()
    if n != distinct or n == 0:
        raise ValueError("free_review_roster_not_unique")
    item=dict(parent=parent_ref, original_low_plan=low_ref, data=file_reference(settings,path),
              target=n, days=days, first=FIRST, last=LAST)
    ref = write_object(settings,root/"plans",item)
    update_pointer(root/"plan.json",ref)
    return ref,item


def capture(settings, client, channel, day, codes):
    body = query(channel, day, codes)
    signature = fingerprint(dict(channel=channel, body=body))
    pointer = folder(settings)/"receipts"/day/(signature+".json")
    pointer.parent.mkdir(parents=True, exist_ok=True)
    reader = PublicationReader(settings)
    archive = settings.raw/"ifind_volume_review"/KIND/channel/day
    if not pointer.exists():
        for previous in archive.glob("*.json"):
            record = json.loads(previous.read_bytes())
            if record.get("query") == body:
                old = file_reference(settings, previous)
                if old["sha256"] != previous.stem:
                    raise ValueError("altered_free_review_receipt")
                update_pointer(pointer, old)
                break
    if pointer.is_file():
        ref = load_pointer(pointer)
        raw = reader.json(ref)
    else:
        reply = client.request(channel, body)
        raw = dict(provider="ifind_data_api",endpoint=channel,query=body,received_at=utc_now(),
                   response={k:reply[k] for k in ("errorcode","errmsg","tables","datatype","dataVol","perf") if k in reply})
        ref = write_object(settings,archive,raw)
        update_pointer(pointer,ref)
    rows = decode(raw,day,codes)
    return ref,rows,int(raw["response"]["dataVol"])


def verified_pilot(settings, ref, plan):
    root=folder(settings)
    reader=PublicationReader(settings)
    pointer=root/"pilot.json"
    if pointer.is_file():
        result=reader.json(load_pointer(pointer))
        if result["plan"]!=ref:
            raise ValueError("free_volume_pilot_bound_to_different_plan")
        return result
    with duckdb.connect() as db:
        sample=db.execute("""select day,code from read_parquet(?) qualify day=min(day) over()
                             order by code limit 8""",[str(reader.file(plan["data"]))]).fetchall()
    day=sample[0][0]
    client=Client()
    client.http.trust_env=False
    try:
        # Authenticate through the normal client before using iFinD's official metadata service.
        before=client.request("get_data_volume",{})["tables"]
        policy=client.get_metadata("get_limit_policy",{})
        rules={rule["data_type"]:rule["max"] for rule in policy["data_volume_limit"]["rules"]}
        limits={ch:rules[key] for ch,key in POLICY_NAMES.items()}
        checks={ch:client.get_metadata("get_indicator_params",{"indicator":VOLUME,"func_name":name})
                for ch,name in ((DS,"日期序列"),(BASIC,"基础函数"))}
        if policy["user_type_cn"]!="免费版" or any(str(v.get("code"))!="1" for v in checks.values()):
            raise ValueError("unexpected_free_account_or_volume_permissions")
        batches=[]
        for ch,rows in ((DS,sample[:4]),(BASIC,sample[4:])):
            codes=[code for _,code in rows]
            raw,values,billed=capture(settings,client,ch,day,codes)
            counts=dict(Counter(k for k,v in values.values()))
            if not counts.get("zero",0)+counts.get("positive",0):
                raise ValueError("no_numeric_free_volume_in_pilot")
            batches.append(dict(raw=raw,channel=ch,day=day,codes=codes,billed=billed,counts=counts))
        result=dict(plan=ref,checked=utc_now(),limits=limits,policy=policy,templates=checks,batches=batches,
                    start_usage=before,end_usage=client.request("get_data_volume",{})["tables"])
        update_pointer(pointer,write_object(settings,root/"pilots",result))
        return result
    finally:
        client.http.close()
