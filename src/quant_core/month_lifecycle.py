"""冻结月计划之外的增补官方生命周期证据；只新增、哈希绑定，不重写计划。"""
import json

import pandas as pd

from .infra.artifacts import read_json_reference


def validate_addendum(settings,plan,reference):
    value=read_json_reference(settings,reference)
    if (value.get('kind')!='month_lifecycle_addendum_v1' or value.get('campaign')!=plan['campaign'] or
        value.get('parent_price_plan_hash')!=plan['fingerprint'] or not value.get('facts_used')):
        raise ValueError('增补生命周期证据没有绑定本月冻结价格计划')
    for fact in value['facts_used']:
        if (fact.get('kind') not in ('listed','delisted') or not fact.get('stock_code') or
            not fact.get('source_url','').startswith('https://') or not fact.get('evidence_note')):
            raise ValueError('生命周期事实缺少日期、官方来源或说明')
        pd.Timestamp(fact['date'])
    return value


def lifecycle_addendum(settings,plan,con,reference=None):
    exists=con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name='month_lifecycle_addenda'").fetchone()[0]
    previous=con.execute('SELECT reference_json FROM month_lifecycle_addenda WHERE campaign=?',[plan['campaign']]).fetchone() if exists else None
    if previous:
        saved=json.loads(previous[0])
        if reference is not None and reference!=saved:raise ValueError('不能覆盖已冻结生命周期增补；需新版本')
        reference=saved
    value=validate_addendum(settings,plan,reference) if reference else None
    if reference is not None and not previous:
        con.execute('CREATE TABLE IF NOT EXISTS month_lifecycle_addenda(campaign VARCHAR PRIMARY KEY,reference_json VARCHAR)')
        con.execute('INSERT INTO month_lifecycle_addenda VALUES (?,?)',[plan['campaign'],json.dumps(reference,sort_keys=True)])
    return value,reference


def quarantined_delisting_keys(frame,pool,facts):
    """仅隔离候选池外、已证实摘牌后且零成交的供应商占位行。池内冲突仍阻断。"""
    dates=pd.to_datetime(frame.date.astype(str),format='mixed')
    actual=pd.MultiIndex.from_arrays([frame.symbol,dates])
    expected=pd.MultiIndex.from_frame(pool[['stock_code','trade_date']])
    outside=pd.Series(~actual.isin(expected),index=frame.index)
    retired=pd.Series(False,index=frame.index)
    for fact in facts:
        if fact['kind']=='delisted':retired|=frame.symbol.eq(fact['stock_code'])&dates.ge(pd.Timestamp(fact['date']))
    return (outside&retired&pd.to_numeric(frame.volume,errors='coerce').eq(0)&
            pd.to_numeric(frame.amount,errors='coerce').eq(0)).to_numpy()
