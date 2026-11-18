"""Check published daily bands against the dated ordinary-board regimes, retaining exceptions."""
import numpy as np
import pandas as pd


POLICY = 'early-dated-price-band-observation-v1'
EVIDENCE = {
    'main_board': 'https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20150912_3988628.shtml',
    'sh_risk': 'https://www.sse.com.cn/lawandrules/sselawsrules/repeal/rules/c/c_20210531_5478103.shtml',
    'sz_common': 'https://docs.static.szse.cn/www/aboutus/trends/news/W020180328462965472234.pdf',
    'sz_early': 'https://www.szse.cn/disclosure/notice/t20060515_499577.html',
    'sz_2011': 'https://www.szse.cn/www/disclosure/notice/general/t20110118_500654.html',
    'sz_2012': 'https://docs.static.szse.cn/www/disclosure/notice/general/W020180328432730577292.pdf',
    'star': 'https://star.sse.com.cn/star/media/news/c/c_20190719_4866789.shtml',
    'gem': 'https://www.szse.cn/aboutus/trends/conference/t20200821_580925.html',
    'gem_risk': 'https://www.szse.cn/disclosure/notice/general/t20200710_579459.html',
    'sh_close_auction': 'https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20180806_4607055.shtml',
}


def audit_bands(prices,states):
    keys = ['trade_date','stock_code']
    data = prices.merge(states[keys+['is_st','is_suspended']],on=keys,how='left',validate='one_to_one')
    day,code = data.trade_date,data.stock_code
    known = data.is_st.notna() & data.is_suspended.eq(False).fillna(False)
    growth = code.str.startswith(('300','301')) & code.str.endswith('.SZ')
    star = code.str.startswith('688') & code.str.endswith('.SH')
    changed = growth & day.ge('2020-08-24')
    regime = pd.Series('main_or_pre_reform_gem',index=data.index)
    sh = code.str.endswith('.SH')
    regime.loc[sh & day.lt('2018-08-20')] = 'sh_pre_20180820_closing_mechanism'
    regime.loc[sh & day.ge('2018-08-20')] = 'sh_from_20180820_closing_auction'
    regime.loc[changed] = 'gem_from_20200824'
    regime.loc[star] = 'star_from_20190722'
    # Grandfathered delisting stocks remained at 10% during their actual cleanup;
    # keep those names separate rather than assume an unverified individual exit date.
    special = changed & code.isin(['300216.SZ','300156.SZ','300090.SZ'])
    regime.loc[special] = 'gem_transition_delisting_exception'
    rate = pd.Series(np.where(data.is_st.fillna(False),.05,.10),index=data.index)
    rate.loc[changed | star] = .20
    early_sh = sh & day.lt('2013-01-01')
    regime.loc[early_sh] = 'sh_before_verified_2013_revision'
    comparable = known & ~special & ~early_sh & ~(star & day.lt('2019-07-22')) & data.pre_close.gt(0)
    quoted = data.limit_up.gt(0) & data.limit_down.gt(0)
    matches = (data.limit_up-data.pre_close*(1+rate)).abs().le(.0050001)
    matches &= (data.limit_down-data.pre_close*(1-rate)).abs().le(.0050001)
    state = pd.Series('state_or_exception_unresolved',index=data.index)
    state.loc[data.is_suspended.eq(True).fillna(False)] = 'suspended'
    state.loc[comparable & ~quoted] = 'missing_or_zero_band'
    state.loc[comparable & quoted] = 'outside_standard_formula'
    state.loc[comparable & quoted & matches] = 'matches_standard_formula'
    summary = pd.DataFrame({'regime':regime,'state':state}).value_counts().sort_index()
    return dict(policy=POLICY, rows=len(data), counts=[dict(regime=r,state=s,rows=int(n)) for (r,s),n in summary.items()],
                exchange_sources=EVIDENCE,trade_execution_admitted=False,
                open_auction_fills_verified=False,all_individual_exemptions_verified=False)
