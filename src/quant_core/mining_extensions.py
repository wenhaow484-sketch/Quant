"""Additional signed hypotheses, opened in order if the first research batch falls short."""
from .mining_hypotheses import SOURCES
from .market_formula import compile_formula


def extension(batch):
    r='(close_post/lag(close_post,1)-1)'
    day='log(close/open)'
    night='log(open_post/lag(close_post,1))'
    size='log(amount_cny/lag(amount_cny,1))'
    spread='((high-low)/open)'
    premium='(close*volume_shares/amount_cny-1)'
    if batch==2:
        rows=[
            ('attention_dispersion','成交金额相对排名变动','volume', '-rolling_std(rank(amount_cny),20)'),
            ('overnight_persistence','隔夜重新定价一致性','overnight',f'rolling_mean({night},20)/rolling_mean(abs({night}),20)'),
            ('day_night_cov','日内与隔夜同向冲击','overnight',f'-rolling_mean({night}*{day},20)'),
            ('impact_asymmetry','上行与下行冲击差','liquidity',f'-rolling_mean({r}/amount_cny,20)/rolling_mean(abs({r})/amount_cny,20)'),
            ('prior_volume_reversal','前日放量后的收益','attention',f'-rolling_mean({r}*lag(rank(amount_cny),1),20)'),
            ('close_premium_noise','收盘均价偏离的波动','risk',f'-rolling_std({premium},20)'),
            ('range_compression','日内振幅收缩','risk',f'-rolling_mean({spread},5)/lag(rolling_mean({spread},20),5)'),
            ('path_twist','开收盘路径反复程度','risk',f'-rolling_mean(abs({day}-lag({day},1)),20)'),
            ('overnight_liquidity','隔夜跳空每元价格冲击','liquidity',f'log(rolling_mean(abs({night})*100000000/amount_cny,20))'),
            ('high_to_next_open','前日高点到开盘修复','overnight','rolling_mean(log(open_post/lag(close_post,1))+lag(log(close/high),1),20)'),
            ('volume_growth_shock','放量与量缩的不对称','attention',f'-rolling_mean({size}*abs({size}),20)'),
            ('range_to_body','实体占日内区间比例','salience','-rolling_mean(abs(close-open)/(high-low),20)'),
            ('premium_persistence','收盘溢价的持续程度','salience',f'-rolling_mean({premium},20)/rolling_mean(abs({premium}),20)'),
            ('liquidity_uncertainty','价格冲击不确定性','liquidity',f'-rolling_std(log((abs({r})+0.0001)*100000000/amount_cny),20)'),
            ('open_drawdown','低位开盘压力','overnight','-rolling_mean(log(open/low),20)'),
            ('session_high','日内冲高压力','salience','-rolling_mean(log(high/open),20)'),
        ]
    elif batch==3:
        # Cross-sectional ranks are calculated using only the signal day's eligible stocks.
        # Each candidate asks about a different event, with a fixed, signed conditioning variable.
        rows=[]
        for code,label,signal,driver,source in [
            ('money','资金关注日涨幅',r,'amount_cny','attention'),('risk','宽幅日涨幅',r,spread,'risk'),
            ('gap','跳空日盘中涨幅',day,f'abs({night})','overnight'),
            ('pressure','收盘买压日隔夜涨幅',night,premium,'overnight'),
            ('shock','交投突变日收盘溢价',premium,f'abs({size})','volume'),
            ('impact','流动性不足日涨幅',r,f'(abs({r})/amount_cny)','liquidity'),
            ('overnight','活跃日隔夜涨幅',night,'volume_shares','overnight'),
            ('pullback','振幅扩张日收盘溢价',premium,spread,'salience'),
        ]:
            sign='' if code in ('pressure','overnight') else '-'
            rows.append(('conditional_'+code,label,source,f'{sign}rolling_mean(({signal})*rank({driver}),20)'))
    else:
        return {}
    result={}
    for key,name,source,expr in rows:
        compile_formula(expr)
        result['mine_'+key]=dict(name=name,family=key,expression=expr,source=SOURCES[source],
            rationale=f'检验{name}能否解释同日候选未来开盘收益差异，方向在本批次检验前固定。')
    return result
