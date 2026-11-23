"""Signed daily-bar hypotheses registered before opening either validation period."""
from .market_formula import compile_formula


SOURCES = {
    'salience': 'https://doi.org/10.1016/j.ribaf.2026.103623',
    'overnight': 'https://doi.org/10.1016/j.jempfin.2026.101784',
    'risk': 'https://doi.org/10.1016/j.econmod.2025.107370',
    'liquidity': 'https://www.sciencedirect.com/science/article/pii/S0927538X25002768',
    'volume': 'https://doi.org/10.1016/j.pacfin.2025.102906',
    'attention': 'https://www.sciencedirect.com/science/article/pii/S1057521924007075',
}


def hypotheses():
    r = '(close_post/lag(close_post,1)-1)'
    overnight = 'log(open_post/lag(close_post,1))'
    day = 'log(close/open)'
    spread = '((high-low)/open)'
    upper = '((2*high-open-close-abs(close-open))/(2*open))'
    lower = '((open+close-2*low-abs(close-open))/(2*open))'
    v = 'volume_shares'
    a = 'amount_cny'
    premium = '(close*volume_shares/amount_cny-1)'
    # Each entry is one economic hypothesis. All directions and windows are fixed.
    specs = [
        ('traded_money','低成交金额','liquidity',f'-log(rolling_mean({a},20))','成交金额较小的证券可能有流动性补偿。'),
        ('share_volume','低成交股数','liquidity',f'-log(rolling_mean({v},20))','交易股数衡量成交的实物规模。'),
        ('nominal_price','低名义股价','attention','-log(close)','每手资金门槛及价格偏好可能影响选股。'),
        ('price_impact','单位成交额价格冲击','liquidity',f'log(rolling_mean(abs({r})*100000000/{a},20))','同额成交带来的较大价格变动是非流动性代理。'),
        ('range_impact','单位成交额振幅','liquidity',f'log(rolling_mean({spread}*100000000/{a},20))','用日内价格走动衡量每元成交的价格冲击。'),
        ('day_reversal','日内涨幅反转','overnight',f'-rolling_mean({day},20)','日内买压可能在后续交易日回吐。'),
        ('night_gap_risk','隔夜跳空强度','overnight',f'-rolling_mean(abs({overnight}),20)','隔夜跳空风险可能伴随投机性高估。'),
        ('overnight_downside','隔夜下跌幅度','overnight',f'-rolling_mean(abs({overnight})-{overnight},20)','隔夜下跌幅度反映开盘抛压。'),
        ('day_night_gap','隔夜相对日内收益','overnight',f'rolling_mean({overnight}-{day},20)','开盘和收盘投资者的相对买卖压力可能延续。'),
        ('range_level','低日内振幅','risk',f'-rolling_mean({spread},20)','以日内高低价测量持续的波动风险。'),
        ('range_dispersion','日内振幅稳定性','risk',f'-rolling_std({spread},20)','振幅突发扩张的股票可能存在彩票偏好。'),
        ('close_vwap','收盘较当日均价溢价','salience',f'-rolling_mean({premium},20)','收盘高于实际成交均价可能反映暂时性买压。'),
        ('vwap_overhang','成交量加权成本偏离','attention',f'-log(close_post*rolling_mean({v},20)/rolling_mean(close_post*{v},20))','以复权收盘与成交量近似存量持仓成本。'),
        ('volume_return','放量日收益反转','attention',f'-rolling_mean({r}*{a},20)/rolling_mean({a},20)','资金集中交易日的涨幅可能随后反转。'),
        ('close_location','收盘区间位置','salience','-rolling_mean((2*close-high-low)/(high-low),20)','经常收在日内高位可能反映短时买压。'),
        ('upper_shadow','上影线卖压','salience',f'-rolling_mean({upper},20)','冲高后回落暴露日内追涨和卖压。'),
        ('lower_shadow','下影线波动','risk',f'-rolling_mean({lower},20)','连续下探形成的尾部振幅可能伴随更低收益。'),
        ('shadow_asymmetry','上下影线不平衡','salience',f'rolling_mean({lower}-{upper},20)','日内向上或向下试价的相对幅度反映供求。'),
        ('amount_surge','近期成交额突增','attention',f'-log(rolling_mean({a},5)/lag(rolling_mean({a},60),5))','近期相对既往的成交突增可能对应过度关注。'),
        ('volume_roughness','相邻日成交变化','volume',f'-rolling_mean(abs(log({v}/lag({v},1))),20)','频繁的成交量跳变刻画交易关注的不连续。'),
        ('lottery_shape','波动调整后最大涨幅','salience',f'-rolling_max({r},20)/rolling_std({r},20)','在相同波动幅度下考察极端正收益的吸引力。'),
        ('loss_tail','极端下跌幅度','risk',f'rolling_min({r},20)','下行尾部风险较小的证券可能具有低风险溢价。'),
        ('direction_efficiency','涨跌方向效率','salience',f'-rolling_mean({r},20)/rolling_mean(abs({r}),20)','在相同路径长度下，单边上涨可能更易反转。'),
        ('distance_low','离近期低点距离','salience','-log(close_post/rolling_min(close_post,60))','相对近期低点涨得多的证券可能出现锚定反转。'),
        ('distance_high','离近期高点距离','salience','-log(close_post/rolling_max(close_post,60))','检验远离前高后的均值回归。'),
        ('traded_price_corr','价量同步','volume',f'-(rolling_mean(close_post*{v},20)-rolling_mean(close_post,20)*rolling_mean({v},20))/(rolling_std(close_post,20)*rolling_std({v},20))','价格越高成交越集中，可能对应追涨。'),
        ('relative_strength','截面强势持续度','salience',f'-rolling_mean(rank({r}),20)','相对同日股票反复居前的证券可能过度上涨。'),
        ('volatility_surge','短期波动放大','risk',f'-rolling_mean(abs({r}),5)/rolling_mean(abs({r}),60)','短期风险相对自身历史突然放大可能反映过热。'),
        ('day_risk','日内收益风险','risk',f'-rolling_std({day},20)','日内投资者承担的波动与隔夜风险来源不同。'),
        ('night_day_risk','隔夜风险占比','overnight',f'-rolling_std({overnight},20)/rolling_std({day},20)','连续隔夜重新定价衡量不可交易时段风险。'),
        ('overnight_lottery','最高隔夜涨幅','overnight',f'-rolling_max({overnight},20)','隔夜向上跳空的极端事件可能吸引投机。'),
        ('intraday_lottery','最高日内涨幅','salience',f'-rolling_max({day},20)','单日显著的开收盘价差可能推升投机需求。'),
        ('large_loss_days','负收益日强度','risk',f'-rolling_mean(abs({r})-{r},20)','较少承受向下价格跳动的证券可能具有风险溢价。'),
        ('activity_spike','成交量峰值集中度','volume',f'-rolling_max({v},20)/rolling_mean({v},20)','把关注度集中于单日的交易和持续的交易区分开。'),
        ('quiet_liquidity','最清淡日的成交额','liquidity',f'-log(rolling_min({a},20))','交投清淡日揭示基础流动性需求。'),
        ('volume_cost','放量日交易均价偏离','attention',f'-rolling_mean({premium}*{v},20)/rolling_mean({v},20)','成交集中的日子出现收盘溢价，可能反映短时需求。'),
        ('amplitude_turnover','振幅放量同步','volume',f'-rolling_mean({spread}*{v},20)/(rolling_mean({spread},20)*rolling_mean({v},20))','价格走动与成交同步爆发可能对应集中关注。'),
        ('trend_acceleration','短期相对长趋势加速','attention','-log((close_post/lag(close_post,5))/(lag(close_post,5)/lag(close_post,25)))','比较最近一周和此前一个月的价格加速度。'),
        ('high_volume_share','上涨日成交占比代理','volume',f'-rolling_mean(({r}/abs({r}))*{v},20)/rolling_mean({v},20)','上涨方向吸引过多成交可能发生反转；零收益视作缺失。'),
        ('range_close_ratio','收盘优势与振幅','risk',f'-rolling_mean({day},20)/rolling_mean({spread},20)','用总振幅标度收盘买压。'),
        ('slow_reversal','较远月份价格反转','salience','-log(lag(close_post,20)/lag(close_post,120))','跳过最近一个月，检验更早涨幅的反转。'),
        ('turnover_trend','成交额趋势','attention',f'-log(rolling_mean({a},20)/lag(rolling_mean({a},20),20))','月间成交需求持续增加可能降低未来收益。'),
        ('return_autocov','收益序列正反馈','risk',f'-rolling_mean({r}*lag({r},1),20)','相邻日同向波动可能对应短时正反馈交易。'),
        ('overnight_rank','隔夜弱势频率','overnight',f'rolling_mean(rank({overnight}),20)','比较每天相对市场的开盘表现以控制市场共同跳空。'),
        ('body_size','日内实体振幅','risk',f'-rolling_mean(abs({day}),20)','开收到收盘之间的实际移动刻画日内风险。'),
        ('vwap_discount','成交均价相对开盘','overnight',f'-rolling_mean(log({a}/({v}*open)),20)','资金在开盘后追高的平均幅度可能反转。'),
        ('price_path_drawdown','回撤路径深度','risk','-rolling_mean(log(close_post/rolling_max(close_post,20)),20)','在近期高点下方持续停留的股票可能出现修复。'),
    ]
    items = {f'mine_{key}':dict(name=name, family=key, expression=expr, source=SOURCES[source], rationale=why)
             for key,name,source,expr,why in specs}
    for item in items.values():
        compile_formula(item['expression'])
    return items
