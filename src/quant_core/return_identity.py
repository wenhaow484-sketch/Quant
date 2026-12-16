"""收益窗口的有证据身份连接，保留旧单例的严格证据门。"""
import pandas as pd

from .research_dataset import KEY


def load_identity_evidence(settings,references):
    """重新验证官方原件和逐月价态，不信任调用方传来的通过标记。"""
    if not references:return None
    from .identity_alias import read_resolution,OLD,ALIAS,SECURITY_ID,EFFECTIVE,TRANSITION_POLICY
    from .identity_events import POLICY, load_interval_event, validate_intervals
    from .infra.artifacts import read_json_reference
    periods={};transition=None;official=None;intervals=[]
    for reference in references:
        if read_json_reference(settings,reference).get('kind')==POLICY:
            intervals.extend(load_interval_event(settings,reference))
            continue
        value=read_resolution(settings,reference)
        if value['period'] in periods:raise ValueError('收益身份同月重复证据')
        if official is not None and official!=value['official_evidence']:raise ValueError('收益身份官方来源冲突')
        official=value['official_evidence'];periods[value['period']]=reference['sha256']
        if value['kind']==TRANSITION_POLICY:transition=reference['sha256']
    result={'references':list(references)}
    if periods:
        result.update(old_code=OLD,new_code=ALIAS,security_id=SECURITY_ID,effective_date=EFFECTIVE,
                      period_evidence=periods,transition_evidence=transition)
    if intervals:
        validate_intervals(intervals)
        if periods and any(i['stock_code'] in (OLD,ALIAS) or i['security_id']==SECURITY_ID for i in intervals):
            raise ValueError('通用身份事件不能覆盖已冻结单例')
        result['intervals']=intervals
    return result


def identity_tables(tables,evidence):
    """保留当日业务代码，只在窗口内部按已验证身份索引；不合并或删除候选行。"""
    if not evidence:return tables
    universe=tables['universe'].copy();key=pd.MultiIndex.from_frame(universe[KEY])
    if key.has_duplicates:raise ValueError('身份输入候选键重复')
    universe['_return_id']=universe.stock_code.astype(str)
    universe['_return_identity_evidence']=None
    if 'old_code' in evidence:
        old,new=evidence['old_code'],evidence['new_code'];effective=pd.Timestamp(evidence['effective_date'])
        known=universe.stock_code.isin((old,new))
        before=known&universe.trade_date.lt(effective)
        claims=universe.get('security_id',universe.stock_code).eq(evidence['security_id'])
        refs=universe.trade_date.dt.strftime('%Y-%m').map(evidence['period_evidence'])
        ids=universe.get('identity_resolution_id',pd.Series(None,index=universe.index,dtype=object))
        proved=before&universe.stock_code.eq(old)&claims&refs.notna()&ids.eq(refs)
        # 生效后的新代码只有在切换月的独立连续性验收通过后才接到旧身份。
        after=known&universe.stock_code.eq(new)&universe.trade_date.ge(effective)
        if evidence.get('transition_evidence'):
            proved|=after
            universe.loc[after,'_return_identity_evidence']=evidence['transition_evidence']
        universe.loc[proved,'_return_id']=evidence['security_id']
        universe.loc[proved&before,'_return_identity_evidence']=refs.loc[proved&before]
        if (claims&known&~proved&~universe.identity_warning.fillna(True)).any():
            raise ValueError('稳定身份声明缺少本月价态或官方切换证据')
    if 'intervals' in evidence:
        from .identity_events import apply_intervals
        apply_intervals(universe,evidence['intervals'])
    if universe.duplicated(['_return_id','trade_date']).any():raise ValueError('同一收益身份重复证券日')
    index=universe.set_index(KEY)
    result={}
    for name,frame in tables.items():
        value=frame.copy();keys=pd.MultiIndex.from_frame(value[KEY])
        value['_return_id']=keys.map(index['_return_id'])
        value['_return_identity_evidence']=keys.map(index['_return_identity_evidence'])
        if value['_return_id'].isna().any():raise ValueError('收益输入价格或状态不属于候选池')
        result[name]=value
    return result


def identity_bridge_ids(universe,periods,symbols):
    """某稳定身份在该边界使用过的每个实际交易代码都必须有独立核验。"""
    part=universe.loc[universe.trade_date.dt.strftime('%Y-%m').isin(periods)]
    required=part.groupby('_return_id').stock_code.agg(set)
    return set(required.loc[required.map(lambda codes:codes.issubset(symbols))].index)


def identity_dates(values,evidence):
    if not evidence:return values or {}
    from .identity_events import within_interval
    result={}
    for code,date in (values or {}).items():
        day=pd.Timestamp(date)
        candidates={i['security_id'] for i in evidence.get('intervals',()) if i['stock_code']==code
                    and within_interval(day,i)}
        if code in (evidence.get('old_code'),evidence.get('new_code')):
            candidates.add(evidence['security_id'])
        if len(candidates)>1:raise ValueError('生命周期日期存在多重身份')
        identity=next(iter(candidates),code)
        if identity in result and pd.Timestamp(result[identity])!=pd.Timestamp(date):raise ValueError('同一收益身份生命周期日期冲突')
        result[identity]=date
    return result
