"""Selected-day stock checks against the pinned trading and suspension lists."""
from datetime import date

import duckdb
import numpy as np
import pandas as pd

from . import closing_update, data_api, minute_catalog
from .forward_inputs import get_pool, state_requests
from .market_factor_sources import selected_views
from .market_factor_store import current_market
from .published_experiments import PublicationReader


def _unavailable(note, *, applicable=True):
    return dict(status="unverified" if applicable else "not_applicable", expected=None,
                accepted=None, suspended=None, pending=None, raw_missing=None, details=[],
                unexpected=None, source="", note=note)


def _keyed(frame):
    """Never collapse duplicate identities by choosing an arbitrary row."""
    if frame.empty and "stock_code" not in frame:
        frame = pd.DataFrame(columns=["stock_code"])
    codes = frame["stock_code"]
    if codes.isna().any() or codes.eq("").any() or codes.duplicated().any():
        raise ValueError("证券代码为空或同一交易日存在重复证券")
    return frame.set_index("stock_code")


def _historical(reader, month, day, need_quotes):
    base = month["source"]["base_core"]
    quality = reader.json(base["quality"])
    if (quality["period"] != day[:7] or base["period"] != day[:7]
            or not quality["structural_pass"] or not quality["execution_complete"]
            or quality["confirmed_pool_omitted_security_days"]):
        raise ValueError("历史月度名单或执行验收未通过")
    tables = ["universe", "daily_prices"] if need_quotes else ["universe"]
    with duckdb.connect(config=data_api.READ_DUCKDB_CONFIG) as con:
        selected_views(reader, con, base, tables)
        roster = con.execute("""select stock_code,in_trade_list,in_suspended_list,
            source_is_suspended as is_suspended,source_suspension_evidence_id as suspension_evidence_id,
            trade_evidence_id,identity_warning,trade_market_response,suspended_market_response
            from universe where trade_date=?""", [day]).df()
        quotes = (con.execute("""select stock_code,raw_batch_id,trade_status_native,
            open,high,low,close,volume_shares,amount_cny,units_verified
            from daily_prices where trade_date=?""", [day]).df() if need_quotes else None)
    raw_missing = {code for code, key in quality["missing_keys"]["plain"] if key == day.replace("-", "")}
    source = f"历史月度 Core · {base['publication_id']} · 独立交易与停牌名单"
    return roster, quotes, raw_missing, source


def _closing(settings, reader, release, day, need_quotes):
    item = release["days"][day]
    evidence = reader.json(item["source"])
    quoted = evidence["quotes"]
    if quoted.get("trade_date") != day or quoted.get("scope") != "shsz_trade_or_suspended":
        raise ValueError("盘后来源日期或股票范围不符")
    wanted = day.replace("-", "")
    records = []
    raw_files = set()
    for record in quoted["raw_receipts"]:
        method = record["method"]
        if method not in ("get_trade_list", "get_suspended_list", "get_st_list", "get_stock_daily"):
            continue
        if method == "get_stock_daily" and not need_quotes:
            continue
        meta = reader.json(dict(path=record["manifest_path"], sha256=record["manifest_sha256"]))
        if meta["method"] != method or meta["batch_id"] != record["batch_id"]:
            raise ValueError("原始回执身份不符")
        params = meta["params"]
        if method == "get_trade_list":
            if wanted in params["date"]:
                records.append((method, params, record))
        elif params["start_date"] <= wanted <= params["end_date"]:
            if method == "get_stock_daily":
                raw_files.add(str(reader.file(dict(path=meta["parquet_path"], sha256=meta["parquet_sha256"]))))
            else:
                records.append((method, params, record))
    trade = [params for method, params, _ in records if method == "get_trade_list"]
    if len(trade) != 1:
        raise ValueError("目标日期缺少唯一的交易名单回执")
    dates = pd.DatetimeIndex(pd.to_datetime(trade[0]["date"], format="%Y%m%d"))
    ordered = []
    for method, params in state_requests(dates):
        refs = [record for k, p, record in records if k == method and p == params]
        if len(refs) != 1:
            raise ValueError("缺少匹配日期与范围的状态回执")
        ordered.append(refs[0])
    pool = get_pool(reader, dates, ordered)
    roster = pool.loc[pool.trade_date.eq(pd.Timestamp(day))]
    source = f"每日更新 · {item['source']['sha256'][:12]} · 独立交易与停牌回执"
    if not need_quotes:
        return roster, None, None, source
    quotes = data_api.read_closing_day(settings, day)
    if quotes.attrs["release_sha256"] != release["release"]["sha256"]:
        raise ValueError("日线发布版本已切换，请重新核验")
    if not raw_files:
        raise ValueError("缺少不复权日线原始回执，无法确认原始缺行")
    with duckdb.connect(config=data_api.READ_DUCKDB_CONFIG) as con:
        present = con.execute("""select distinct symbol from read_parquet(?,hive_partitioning=false)
            where replace(cast(date as varchar),'-','')=?""", [sorted(raw_files), wanted]).fetchall()
    raw_missing = set(roster.stock_code) - {code for (code,) in present}
    return roster, quotes.rename(columns={"plain_batch": "raw_batch_id"}), raw_missing, source


def _daily_fields(frame, halted):
    prices = frame[["open", "high", "low", "close"]].apply(pd.to_numeric, errors="coerce")
    finite_prices = (prices.gt(0) & np.isfinite(prices)).all(axis=1)
    valid_prices = (finite_prices & prices.high.ge(prices.max(axis=1))
                    & prices.low.le(prices.min(axis=1)))
    volume = pd.to_numeric(frame.volume_shares, errors="coerce")
    amount = pd.to_numeric(frame.amount_cny, errors="coerce")
    amounts_valid = (np.isfinite(volume) & np.isfinite(amount) & volume.ge(0) & amount.ge(0)
                     & volume.eq(0).eq(amount.eq(0)) & frame.units_verified.eq(True))
    native = pd.to_numeric(frame.trade_status_native, errors="coerce")
    has_source = frame.raw_batch_id.fillna("").ne("")
    normal = has_source & native.eq(0) & valid_prices & amounts_valid
    suspended = has_source & native.eq(1) & volume.eq(0) & amount.eq(0)
    reason = pd.Series("日线价格、成交量额、单位或来源状态未通过核验", index=frame.index)
    reason.loc[halted] = "停牌名单已确认，日线原始依据、停牌标志或零量额不符"
    return normal, suspended, reason


def closing_finance_check(roster, rows, day, summary):
    """Reconcile this release's financial decisions with its independent daily roster."""
    roster = _keyed(roster)
    rows = _keyed(rows)
    frame = rows.reindex(roster.index)
    required = {"trade_date", "identity_warning", "finance_checked", "finance_check_reason",
                "market_cap_cny", "market_cap_reason", "ep", "ep_state", "bp", "bp_state"}
    if not required.issubset(rows):
        return dict(status="unverified", expected=len(roster), checked=None, pending=None,
                    unexpected=len(rows.index.difference(roster.index)), examples=[], reason="缺少逐股财务核验字段")
    same_day = pd.to_datetime(frame.trade_date, errors="coerce").eq(pd.Timestamp(day))
    checked = (same_day & roster.identity_warning.eq(False) & frame.identity_warning.eq(False)
               & frame.finance_checked.eq(True)
               & frame.finance_check_reason.eq("version_keys_and_disclosures_checked"))
    cap = pd.to_numeric(frame.market_cap_cny, errors="coerce")
    cap_ok = frame.market_cap_reason.eq("ok") & np.isfinite(cap) & cap.gt(0)
    cap_absent = frame.market_cap_reason.eq("absent_after_two_later_checks") & frame.market_cap_cny.isna()
    checked &= (cap_ok | cap_absent)
    # An unavailable ratio is a resolved outcome only with its recorded reason.
    for key, verified, unavailable in (
        ("ep", ("verified_parent_ttm", "verified_parent_ttm_csmar_annual_date"),
         ("disclosure_clock_or_age", "component_missing_or_revised")),
        ("bp", ("verified_ordinary_book", "same_edition_csmar_ordinary_book"),
         ("disclosure_clock_or_age", "ordinary_book_version_unverified")),
    ):
        state = frame[key + "_state"]
        value = pd.to_numeric(frame[key], errors="coerce")
        present = state.isin(verified) & cap_ok & np.isfinite(value)
        explained = frame[key].isna() & (state.isin(unavailable) | (cap_absent & state.isin(verified)))
        checked &= (present | explained)
    checked = checked.fillna(False)
    pending_codes = frame.index[~checked]
    extra_codes = rows.index.difference(roster.index)
    summary_ok = (len(roster) > 0 and summary.get("securities") == len(roster)
                  and summary.get("finance_checked") == len(roster) and summary.get("retry_pending") is False)
    complete = summary_ok and not len(pending_codes) and not len(extra_codes)
    return dict(status="complete" if complete else "incomplete", expected=len(roster), checked=int(checked.sum()),
                pending=len(pending_codes), unexpected=len(extra_codes),
                examples=pending_codes.union(extra_codes).sort_values()[:10].tolist(),
                reason="" if summary_ok else "发布摘要未全部核准或仍有待重试项")


def _auction_fields(frame):
    quantity = pd.to_numeric(frame.auction_volume_shares, errors="coerce")
    amount = pd.to_numeric(frame.auction_amount_cny, errors="coerce")
    price = pd.to_numeric(frame.auction_price, errors="coerce")
    verified = frame.verification_status.eq("verified")
    zero = verified & frame.status.eq("no_trade") & quantity.eq(0) & amount.eq(0)
    traded = (verified & frame.status.eq("traded") & np.isfinite(price) & price.gt(0)
              & np.isfinite(quantity) & quantity.gt(0) & np.isfinite(amount) & amount.gt(0))
    allowed_empty = (frame.status.eq("suspended_missing_auction")
                     & frame.auction_volume_shares.isna() & frame.auction_amount_cny.isna()
                     & frame.verification_status.eq("unavailable"))
    reason = "竞价核准状态或量额与名单不符：" + frame.status.fillna("缺少记录").astype(str)
    return traded | zero, zero | allowed_empty, reason


def _minute_fields(frame):
    accepted = (frame.status.eq("accepted") & frame.n.eq(240) & frame.shares_verified.eq(True)
                & frame.cny_verified.eq(True))
    halted = frame.status.isin(["suspended_no_rows", "suspended_zero_bars"]) & frame.is_suspended.eq(True)
    reason = "普通分钟线条数、价格或量额核验未通过：" + frame.status.fillna("缺少记录").astype(str)
    return accepted & frame.is_suspended.eq(False), halted, reason


def _attach_evidence(details, roster, observed, domain, audit_reference):
    """Keep original opaque identifiers intact so an operator can locate the exact evidence."""
    field, label = {"daily": ("raw_batch_id", "日线原包批次"),
                    "opening_auction": ("raw_sha256", "竞价原包指纹"),
                    "minute_bars": ("version", "分钟验收版本")}[domain]
    receipts = roster.suspension_evidence_id.dropna().to_dict()
    trade_list = roster.trade_evidence_id.dropna().to_dict()
    market = observed[field].dropna().to_dict() if field in observed else {}
    for item in details:
        code = item["stock_code"]
        halt_id = receipts.get(code) or None
        market_id = market.get(code) or None
        facts = [f"停牌名单回执：{halt_id or '未提供'}", f"{label}：{market_id or '未提供'}"]
        if trade_list.get(code):
            facts.append(f"交易名单回执：{trade_list[code]}")
        if audit_reference:
            facts.append(f"发布核验依据：{audit_reference}")
        item.update(suspension_evidence_id=halt_id, market_evidence=market_id,
                    audit_reference=audit_reference, evidence="；".join(facts))


def reconcile_stock_day(roster, observed, domain, *, raw_missing=None, source="", audit_reference=None):
    """Partition the independent roster. Required raw rows and permitted null values differ."""
    roster = _keyed(roster)
    if roster.empty:
        return _unavailable("当天没有可核实的独立股票名单。")
    observed = _keyed(observed)
    extra = observed.index.difference(roster.index)
    frame = observed.reindex(roster.index)
    halted = roster.is_suspended.eq(True).fillna(False)
    evidence = (roster.trade_market_response.eq(True) & roster.suspended_market_response.eq(True)
                & roster.identity_warning.eq(False) & roster.is_suspended.notna()
                & roster.suspension_evidence_id.fillna("").ne("") & roster.in_suspended_list.eq(halted)
                & roster.in_trade_list.eq(~halted) & (halted | roster.trade_evidence_id.fillna("").ne(""))).fillna(False)
    absent = ~roster.index.isin(observed.index)
    if observed.empty:
        normal = suspended = pd.Series(False, index=roster.index)
        reason = pd.Series("当天尚无此域的逐股发布", index=roster.index)
    elif domain == "daily":
        normal, suspended, reason = _daily_fields(frame, halted)
    elif domain == "opening_auction":
        normal, suspended, reason = _auction_fields(frame)
    elif domain == "minute_bars":
        normal, suspended, reason = _minute_fields(frame)
    else:
        raise ValueError("未知逐股核验口径")
    ok = (normal & evidence & ~halted).fillna(False)
    excused = (suspended & evidence & halted).fillna(False)
    reason.loc[absent] = "应有名单中有该证券，缺少对应的逐股发布记录"
    reason.loc[absent & halted] = "停牌名单已确认，缺少对应的逐股发布记录"
    if raw_missing is not None:
        missing = roster.index.isin(raw_missing)
        ok &= ~missing
        excused &= ~missing
        reason.loc[missing] = "该股票日线原始记录缺行"
        reason.loc[missing & halted] = "停牌名单已确认，日线仍要求原始行，当前缺行"
    reason.loc[~evidence] += "；名单、证券身份或停牌状态证据不足"
    pending = ~(ok | excused)
    reason.loc[excused] = "独立停牌名单与本域记录一致"
    if domain == "opening_auction" and not observed.empty:
        reason.loc[excused & frame.status.eq("suspended_missing_auction")] = "名单确认停牌，竞价量额依约留空"
    if domain == "minute_bars" and not observed.empty:
        reason.loc[excused & frame.status.eq("suspended_no_rows")] = "名单确认停牌，允许无分钟行"
        reason.loc[excused & frame.status.eq("suspended_zero_bars")] = "名单确认停牌，分钟原包为零量占位"
    details = [dict(stock_code=code, status="待核" if pending[code] else "已确认停牌", reason=reason[code])
               for code in roster.index[~ok]]
    details.extend(dict(stock_code=code, status="名单外记录", reason="发布记录超出当天冻结名单") for code in extra)
    _attach_evidence(details, roster, observed, domain, audit_reference)
    notes = {"daily": "核对不复权日线 OHLC、成交量额与源状态。停牌也要求原始日线行。",
             "opening_auction": "核准零成交属于有效记录；名单确认停牌且竞价明确标记不可用时允许量额为空。",
             "minute_bars": "核对普通一分钟的 240 根、价格和量额。独立确认停牌时允许无分钟或零量占位。"}
    return dict(status="incomplete" if pending.any() or len(extra) else "complete",
                expected=len(roster), accepted=int(ok.sum()), suspended=int(excused.sum()),
                pending=int(pending.sum()), raw_missing=None if raw_missing is None else len(set(raw_missing) & set(roster.index)),
                unexpected=len(extra), source=source, note=notes[domain], details=details)


def audit_stock_day(settings, domain, day):
    """Read only one requested date, verifying against an independent evidence-backed roster."""
    day = date.fromisoformat(day).isoformat()
    if domain == "lhb":
        return _unavailable("龙虎榜只披露上榜事件，未上榜股票无需返回。逐股全市场分母不适用，榜单和席位见龙虎榜专题。", applicable=False)
    if domain not in ("daily", "opening_auction", "minute_bars"):
        raise ValueError("不支持的逐股核验数据域")
    reader = PublicationReader(settings)
    try:
        closing = closing_update.latest(settings)
        if closing and day in closing["days"]:
            roster, quotes, missing, source = _closing(settings, reader, closing, day, domain == "daily")
            audit_reference = closing["days"][day]["source"]["sha256"]
        else:
            _, market = current_market(settings)
            month = (market or {}).get("months", {}).get(day[:7])
            if not month or day not in month["calendar"]:
                return _unavailable("当天尚无可核对的独立逐股名单，无法判定哪些证券缺失。")
            roster, quotes, missing, source = _historical(reader, month, day, domain == "daily")
            audit_reference = month["source"]["base_core"]["quality"]["sha256"]
        if domain == "opening_auction":
            quotes = data_api.read_auction(settings, day_from=day, day_to=day, verified_only=False)
            audit_reference = None
            if not quotes.empty:
                versions = quotes["version"].drop_duplicates()
                if len(versions) != 1 or pd.isna(versions.iloc[0]) or not str(versions.iloc[0]).strip():
                    raise ValueError("当日竞价发布版本不唯一")
                audit_reference = str(versions.iloc[0])
                source += f"；竞价分区 {str(versions.iloc[0])[:12]}"
            missing = None
        elif domain == "minute_bars":
            audit_reference = None
            parts = minute_catalog.partitions(settings, day, day)
            if len(parts) > 1:
                raise ValueError("同一天存在多个分钟分区")
            quotes = pd.DataFrame()
            if parts:
                manifest = reader.json(parts[0]["ref"])
                coverage = data_api.read_pinned_parquet(reader.file(manifest["files"]["coverage"]))
                if manifest["trade_date"] != day or not coverage.trade_date.astype(str).eq(day).all():
                    raise ValueError("分钟验收分区日期不符")
                quotes = coverage.loc[coverage.adjustment.eq("plain")]
                audit_reference = manifest["files"]["coverage"]["sha256"]
                source += f"；普通分钟分区 {parts[0]['version'][:12]}"
            missing = None
        result = reconcile_stock_day(roster, quotes, domain, raw_missing=missing, source=source,
                                     audit_reference=audit_reference)
        if domain == "daily" and closing and day in closing["days"]:
            result["finance"] = closing_finance_check(roster, quotes, day, closing["days"][day]["summary"])
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError, duckdb.Error):
        return _unavailable("所选日期的名单、原始回执或发布数据未能通过读取和核对；逐股数量暂不可确认。")
