# 公开数据字段

由 `python scripts/project_index.py --write` 生成。字段说明和工作台共用一份定义。

必填指逻辑契约。历史文件通过对应读取器转换，含未来信息的收益标签仅用于评价。

| 逻辑表 | 域 | 主键 | 字段数 | 时点口径 |
| --- | --- | --- | --- | --- |
| `daily` | `closing_update` | `trade_date, stock_code` | 20 | 只读基础日线。需独立检查 feature_time_verified |
| `research_daily` | `closing_update` | `trade_date, stock_code` | 23 | 先在全市场横截面计算流动性，再按证券筛选 |
| `minute_coverage` | `minute_bars` | `trade_date, stock_code, adjustment` | 44 | 按原始分钟批次和冻结日线核对 |
| `closing_monthly_v1` | `closing_update` | `trade_date, stock_code` | 71 | 按披露和更正时间取值，未来收益只在退出交易日收盘后生成 |
| `ths_index_directory` | `ths_indices` | `trade_date, index_code, group` | 9 | trade_date 是目录所查日期，scope 记录目录或截图的证据范围 |
| `ths_index_quotes` | `ths_indices` | `trade_date, index_code` | 10 | 交易日收盘后，另存原始取件时间 |
| `ths_index_members` | `ths_indices` | `trade_date, index_code, membership_kind, stock_code` | 9 | observed_at 为真实取件时间，evidence_kind 区分收盘快照和历史回查 |
| `ths_index_breadth` | `ths_indices` | `trade_date, index_code` | 9 | 按交易日取官方指标，取件时间另存 |
| `ths_index_quote_amounts` | `ths_indices` | `trade_date, index_code` | 6 | 每个日期留存补查时间与官方日期序列回执 |
| `opening_auction_base` | `opening_auction` | `trade_date, stock_code` | 13 | trade_date 09:25 竞价结束；历史回补仅作研究对照，received_at 不等于历史可得时间 |
| `opening_auction_daily` | `opening_auction` | `trade_date, stock_code` | 29 | 正式查询视图；必须过滤 verification_status='verified' 才能排除智能选股待核暂采值 |
| `lhb_events` | `lhb` | `trade_date, raw_receipt_sha256, source_row` | 19 | 盘后交易所公布；available_at 有逐日证据前不直接用于盘中/同日回测 |
| `lhb_seats` | `lhb` | `trade_date, raw_receipt_sha256, source_row` | 18 | 盘后交易所公布；同名营业部保留各名次，含空席位占位标记 row_kind |
| `lhb_coverage` | `lhb` | `trade_date, method` | 17 | 按采集/复核实况登记 |
| `minute_bars` | `minute_bars` | `trade_date, security_id, bar_time, adjustment` | 16 | 北京时间 1 分钟 K 线；普通与后复权分表保存 |
| `financial_pit` | `finance` | `trade_date, security_id` | 13 | 信号日可用的历史财务特征，price_volume_valid 是量价子样本标记 |
| `closing_daily` | `closing_update` | `trade_date, stock_code` | 63 | 盘后收盘后发布，可用于下一交易日开盘前决策 |

## daily

统一历史与增量日线，不含未来标签。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `trade_date` | TIMESTAMP | 必填 | 交易日 | — |
| `identity_warning` | BOOLEAN | 可空 | 证券身份提示 | — |
| `entry_candidate` | BOOLEAN | 可空 | 原发布的候选标记，未必剔除 ST | — |
| `is_st` | BOOLEAN | 可空 | ST 状态 | — |
| `is_suspended` | BOOLEAN | 可空 | 停牌状态 | — |
| `trade_status_native` | VARCHAR | 可空 | 交易状态 | — |
| `units_verified` | BOOLEAN | 可空 | 单位已核实 | — |
| `open` | DOUBLE | 可空 | 开盘价（元） | — |
| `high` | DOUBLE | 可空 | 最高价（元） | — |
| `low` | DOUBLE | 可空 | 最低价（元） | — |
| `close` | DOUBLE | 可空 | 收盘价（元） | — |
| `volume_shares` | DOUBLE | 可空 | 成交量（股） | — |
| `amount_cny` | DOUBLE | 可空 | 成交额（元） | — |
| `close_post` | DOUBLE | 可空 | 后复权收盘价 | — |
| `open_post` | DOUBLE | 可空 | 后复权开盘价 | — |
| `security_id` | VARCHAR | 可空 | 证券身份 | — |
| `feature_available_at` | TIMESTAMPTZ | 可空 | 特征可用时刻或保守发布时间 | — |
| `feature_time_verified` | BOOLEAN | 可空 | 特征时点已核实 | — |
| `source_dataset` | VARCHAR | 必填 | 实际读取的来源数据集 | — |

## research_daily

研究股票池保留全部证券，eligible 单独标识准入。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `trade_date` | TIMESTAMP | 必填 | 交易日 | — |
| `identity_warning` | BOOLEAN | 可空 | 证券身份提示 | — |
| `entry_candidate` | BOOLEAN | 可空 | 原发布的候选标记，未必剔除 ST | — |
| `is_st` | BOOLEAN | 可空 | ST 状态 | — |
| `is_suspended` | BOOLEAN | 可空 | 停牌状态 | — |
| `trade_status_native` | VARCHAR | 可空 | 交易状态 | — |
| `units_verified` | BOOLEAN | 可空 | 单位已核实 | — |
| `open` | DOUBLE | 可空 | 开盘价（元） | — |
| `high` | DOUBLE | 可空 | 最高价（元） | — |
| `low` | DOUBLE | 可空 | 最低价（元） | — |
| `close` | DOUBLE | 可空 | 收盘价（元） | — |
| `volume_shares` | DOUBLE | 可空 | 成交量（股） | — |
| `amount_cny` | DOUBLE | 可空 | 成交额（元） | — |
| `close_post` | DOUBLE | 可空 | 后复权收盘价 | — |
| `open_post` | DOUBLE | 可空 | 后复权开盘价 | — |
| `security_id` | VARCHAR | 可空 | 证券身份 | — |
| `feature_available_at` | TIMESTAMPTZ | 可空 | 特征可用时刻或保守发布时间 | — |
| `feature_time_verified` | BOOLEAN | 可空 | 特征时点已核实 | — |
| `source_dataset` | VARCHAR | 必填 | 实际读取的来源数据集 | — |
| `listed_sessions` | INTEGER | 可空 | 已核实的上市交易日数下界 | — |
| `avg_amount_20d_cny` | DOUBLE | 可空 | 连续 20 个有效交易日平均成交额（元） | — |
| `eligible` | BOOLEAN | 必填 | 通过研究股票池约束 | — |

## minute_coverage

分钟交易时段、价格、单位与回执核对。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | DATE | 必填 | 交易日 | — |
| `security_id` | VARCHAR | 可空 | 证券身份 | — |
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `adjustment` | VARCHAR | 必填 | 复权方式 | — |
| `frequency` | VARCHAR | 可空 | 行情周期 | — |
| `status` | VARCHAR | 必填 | 记录状态 | — |
| `version` | VARCHAR | 必填 | 发布版本 | — |
| `is_suspended` | BOOLEAN | 可空 | 停牌状态 | — |
| `identity_warning` | BOOLEAN | 可空 | 证券身份提示 | — |
| `units_verified` | BOOLEAN | 可空 | 单位已核实 | — |
| `direct_ok` | BOOLEAN | 可空 | 直接来源检查通过 | — |
| `request_failed` | BOOLEAN | 可空 | 请求失败标记 | — |
| `invalid_schema` | BOOLEAN | 可空 | 字段结构异常 | — |
| `batch_ok` | BOOLEAN | 可空 | 批次校验通过 | — |
| `session_ok` | BOOLEAN | 可空 | 交易时段校验通过 | — |
| `value_ok` | BOOLEAN | 可空 | 数值校验通过 | — |
| `source_unordered` | BOOLEAN | 可空 | 来源时间乱序 | — |
| `integral_volume` | BOOLEAN | 可空 | 成交量为整数 | — |
| `shares_verified` | BOOLEAN | 可空 | 成交股数已核实 | — |
| `cny_verified` | BOOLEAN | 可空 | 人民币成交额已核实 | — |
| `day_shares` | DOUBLE | 可空 | 日线成交量（股） | — |
| `day_cny` | DOUBLE | 可空 | 日线成交额（元） | — |
| `frozen_open_post` | DOUBLE | 可空 | 冻结后复权开盘价 | — |
| `frozen_close_post` | DOUBLE | 可空 | 冻结后复权收盘价 | — |
| `ref_open` | DOUBLE | 可空 | 核对基准开盘价 | — |
| `ref_high` | DOUBLE | 可空 | 核对基准最高价 | — |
| `ref_low` | DOUBLE | 可空 | 核对基准最低价 | — |
| `ref_close` | DOUBLE | 可空 | 核对基准收盘价 | — |
| `m_open` | DOUBLE | 可空 | 分钟聚合开盘价 | — |
| `m_high` | DOUBLE | 可空 | 分钟聚合最高价 | — |
| `m_low` | DOUBLE | 可空 | 分钟聚合最低价 | — |
| `m_close` | DOUBLE | 可空 | 分钟聚合收盘价 | — |
| `sum_vol` | DOUBLE | 可空 | 原报数量合计 | — |
| `sum_amt` | DOUBLE | 可空 | 原报金额合计 | — |
| `sum_trades` | DOUBLE | 可空 | 成交笔数合计 | — |
| `price_error` | DOUBLE | 可空 | 日线价格差异 | — |
| `open_to_frozen_post` | DOUBLE | 可空 | 与冻结后复权开盘价差异 | — |
| `close_to_frozen_post` | DOUBLE | 可空 | 与冻结后复权收盘价差异 | — |
| `volume_error` | DOUBLE | 可空 | 成交量核验差异 | — |
| `amount_error` | DOUBLE | 可空 | 成交额核验差异 | — |
| `n` | BIGINT | 可空 | 分钟记录数 | — |
| `n_times` | BIGINT | 可空 | 不同分钟时点数 | — |
| `first_time` | TIMESTAMP | 可空 | 首条时间 | — |
| `last_time` | TIMESTAMP | 可空 | 末条时间 | — |

## closing_monthly_v1

盘后日线、估值、财报依据及 T+1 开盘起算的收益研究标签。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | TIMESTAMP | 必填 | 交易日 | — |
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `open` | DOUBLE | 可空 | 开盘价（元） | — |
| `high` | DOUBLE | 可空 | 最高价（元） | — |
| `low` | DOUBLE | 可空 | 最低价（元） | — |
| `close` | DOUBLE | 可空 | 收盘价（元） | — |
| `pre_close` | DOUBLE | 可空 | 昨收价（元） | — |
| `open_post` | DOUBLE | 可空 | 后复权开盘价 | — |
| `close_post` | DOUBLE | 可空 | 后复权收盘价 | — |
| `limit_up` | DOUBLE | 可空 | 涨停价（元） | — |
| `limit_down` | DOUBLE | 可空 | 跌停价（元） | — |
| `volume_shares` | DOUBLE | 可空 | 成交量（股） | — |
| `amount_cny` | DOUBLE | 可空 | 成交额（元） | — |
| `trade_status_native` | VARCHAR | 可空 | 交易状态 | — |
| `is_st` | BOOLEAN | 可空 | ST 状态 | — |
| `is_suspended` | BOOLEAN | 可空 | 停牌状态 | — |
| `identity_warning` | BOOLEAN | 可空 | 证券身份提示 | — |
| `units_verified` | BOOLEAN | 可空 | 单位已核实 | — |
| `market_cap_cny` | DOUBLE | 可空 | 供应商日市值（元） | — |
| `ep` | DOUBLE | 可空 | 归母盈利收益率 EP | — |
| `bp` | DOUBLE | 可空 | 账面市值比 BP | — |
| `finance_status` | VARCHAR | 可空 | 财务状态 | — |
| `st_evidence_id` | VARCHAR | 可空 | ST 依据编号 | — |
| `suspension_evidence_id` | VARCHAR | 可空 | 停牌依据编号 | — |
| `market_group` | VARCHAR | 可空 | 供方市场分组 | — |
| `ep_state` | VARCHAR | 可空 | 盈利收益率可用状态 | — |
| `finance_check_reason` | VARCHAR | 可空 | 财务检查原因 | — |
| `market_cap_reason` | VARCHAR | 可空 | 市值缺失或核验原因 | — |
| `cap_batch` | VARCHAR | 可空 | 市值来源批次 | — |
| `post_batch` | VARCHAR | 可空 | 后复权行情批次 | — |
| `trade_evidence_id` | VARCHAR | 可空 | 交易依据编号 | — |
| `policy_version` | VARCHAR | 可空 | 规则版本 | — |
| `plain_received_at` | VARCHAR | 可空 | 普通行情接收时刻文本 | — |
| `plain_batch` | VARCHAR | 可空 | 原始价格行情批次 | — |
| `post_received_at` | VARCHAR | 可空 | 后复权行情接收时刻文本 | — |
| `bp_state` | VARCHAR | 可空 | 账面市值比可用状态 | — |
| `quantity_anomaly` | BOOLEAN | 可空 | 数量异常标记 | — |
| `suspended_market_response` | BOOLEAN | 可空 | 停牌来源返回标记 | — |
| `market_completeness_verified` | BOOLEAN | 可空 | 市场完整性核验结果 | — |
| `finance_checked` | BOOLEAN | 可空 | 财务依据已核对 | — |
| `report_adjustment_observed` | BOOLEAN | 可空 | 是否观察到报表修订 | — |
| `in_suspended_list` | BOOLEAN | 可空 | 在停牌名单中 | — |
| `keep_existing_position` | BOOLEAN | 可空 | 旧仓延续标记 | — |
| `trade_market_response` | BOOLEAN | 可空 | 交易名单来源返回标记 | — |
| `entry_candidate` | BOOLEAN | 可空 | 原发布的候选标记，未必剔除 ST | — |
| `in_trade_list` | BOOLEAN | 可空 | 在交易名单中 | — |
| `membership_overlap` | BOOLEAN | 可空 | 交易名单与停牌名单重叠 | — |
| `listed_candidate` | BOOLEAN | 可空 | 上市候选标记 | — |
| `cap_received_at` | TIMESTAMPTZ | 可空 | 市值接收时刻 | — |
| `trade_observed_at` | TIMESTAMPTZ | 可空 | 交易状态观察时刻 | — |
| `finance_checked_at` | TIMESTAMPTZ | 可空 | 财务核对时刻 | — |
| `suspension_observed_at` | TIMESTAMPTZ | 可空 | 停牌状态观察时刻 | — |
| `st_observed_at` | TIMESTAMPTZ | 可空 | ST 状态观察时刻 | — |
| `filings_received_at` | TIMESTAMPTZ | 可空 | 财报接收时刻 | — |
| `disclosures_received_at` | TIMESTAMPTZ | 可空 | 公告接收时刻 | — |
| `disclosure_date` | TIMESTAMP | 可空 | 披露日期 | — |
| `ep_annual_csmar_date` | TIMESTAMP | 可空 | 盈利收益率的年报参照日期 | — |
| `report_version_date` | TIMESTAMP | 可空 | 报表版本日期 | — |
| `report_period` | TIMESTAMP | 可空 | 财务报告期 | — |
| `ordinary_book_cny` | DOUBLE | 可空 | 普通股账面权益（元） | — |
| `parent_profit_ttm_cny` | DOUBLE | 可空 | 归母净利润（滚动十二个月，元） | — |
| `volume_native` | DOUBLE | 可空 | 供方原报数量，单位未经换算 | — |
| `amount_native` | DOUBLE | 可空 | 供方原报金额，单位未经换算 | — |
| `security_id` | VARCHAR | 必填 | 证券身份 | — |
| `entry_date` | TIMESTAMP | 可空 | 信号日之后的首个开盘日 | — |
| `exit_date_5d` | TIMESTAMP | 可空 | 入场后第 5 个交易日退出日期 | — |
| `exit_date_10d` | TIMESTAMP | 可空 | 入场后第 10 个交易日退出日期 | — |
| `exit_date_20d` | TIMESTAMP | 可空 | 入场后第 20 个交易日退出日期 | — |
| `return_5d` | DOUBLE | 可空 | 入场后 5 个交易日开盘到开盘收益标签（未来信息） | — |
| `return_10d` | DOUBLE | 可空 | 入场后 10 个交易日开盘到开盘收益标签（未来信息） | — |
| `return_20d` | DOUBLE | 可空 | 入场后 20 个交易日开盘到开盘收益标签（未来信息） | — |

## ths_index_directory

同花顺目录快照，可保留同一指数的多个标签。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | VARCHAR | 可空 | 交易日 | — |
| `index_code` | VARCHAR | 可空 | 指数代码 | — |
| `name` | VARCHAR | 可空 | 指数名称 | — |
| `group` | VARCHAR | 可空 | 指数分组 | — |
| `block_code` | VARCHAR | 可空 | 供方板块代码 | — |
| `start_date` | VARCHAR | 可空 | 起始日期 | — |
| `end_date` | VARCHAR | 可空 | 结束日期 | — |
| `scope` | VARCHAR | 可空 | 数据适用范围 | — |
| `priority` | INTEGER | 可空 | 名单优先级 | — |

## ths_index_quotes

iFinD 指数原始日行情，涨幅为读取时计算的百分点。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | VARCHAR | 可空 | 交易日 | — |
| `index_code` | VARCHAR | 可空 | 指数代码 | — |
| `pre_close` | DOUBLE | 可空 | 昨收价（元） | — |
| `open` | DOUBLE | 可空 | 开盘价（元） | — |
| `high` | DOUBLE | 可空 | 最高价（元） | — |
| `low` | DOUBLE | 可空 | 最低价（元） | — |
| `close` | DOUBLE | 可空 | 收盘价（元） | — |
| `volume` | DOUBLE | 可空 | 供方成交量（原报） | — |
| `amount` | DOUBLE | 可空 | 供方成交额（原报） | — |
| `all_fields` | BOOLEAN | 可空 | 所有报价字段齐备 | — |

## ths_index_members

指数和板块成分独立发布，保留供方名单与沪深普通 A 股标记。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | VARCHAR | 可空 | 交易日 | — |
| `index_code` | VARCHAR | 可空 | 指数代码 | — |
| `membership_kind` | VARCHAR | 可空 | 成分所属口径 | — |
| `stock_code` | VARCHAR | 可空 | 股票代码 | — |
| `stock_name` | VARCHAR | 可空 | 股票名称 | — |
| `observed_at` | VARCHAR | 可空 | 实际观察时刻 | — |
| `evidence_kind` | VARCHAR | 可空 | 取件依据或历史回查方式 | — |
| `receipt_id` | VARCHAR | 可空 | 来源回执编号 | — |
| `domestic_a` | BOOLEAN | 可空 | 是否沪深普通 A 股 | — |

## ths_index_breadth

供方指数统计范围内的上涨、下跌、涨停家数。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | VARCHAR | 可空 | 交易日 | — |
| `index_code` | VARCHAR | 可空 | 指数代码 | — |
| `status` | VARCHAR | 可空 | 记录状态 | — |
| `scope` | VARCHAR | 可空 | 数据适用范围 | — |
| `observed_at` | VARCHAR | 可空 | 实际观察时刻 | — |
| `receipt_id` | VARCHAR | 可空 | 来源回执编号 | — |
| `up_count` | INTEGER | 可空 | 上涨家数 | — |
| `down_count` | INTEGER | 可空 | 下跌家数 | — |
| `limit_up_count` | INTEGER | 可空 | 涨停家数 | — |

## ths_index_quote_amounts

原历史行情缺成交额时的独立官方取值。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | VARCHAR | 可空 | 交易日 | — |
| `index_code` | VARCHAR | 可空 | 指数代码 | — |
| `amount` | DOUBLE | 可空 | 供方成交额（原报） | — |
| `status` | VARCHAR | 可空 | 记录状态 | — |
| `receipt_id` | VARCHAR | 可空 | 来源回执编号 | — |
| `observed_at` | VARCHAR | 可空 | 实际观察时刻 | — |

## opening_auction_base

经独立行情源核验的基础开盘集合竞价表（auction_base_daily 底层物理列）。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | DATE | 必填 | 交易日 | — |
| `security_id` | VARCHAR | 必填 | 证券身份 | — |
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `auction_price` | DECIMAL(18,4) | 可空 | 竞价成交价（元/股） | — |
| `auction_volume_shares` | BIGINT | 可空 | 竞价成交量（股） | — |
| `auction_amount_cny` | DECIMAL(24,2) | 可空 | 竞价成交额（元） | — |
| `price_basis` | VARCHAR | 可空 | 价格口径 | — |
| `status` | VARCHAR | 必填 | 记录状态 | traded / no_trade / missing_security / missing_value / invalid_pair / identity_unverified / daily_turnover_conflict / daily_price_conflict / price_unverified / screen_only_unconfirmed / screen_provisional / suspended_missing_auction |
| `source` | VARCHAR | 必填 | 数据来源 | — |
| `received_at` | TIMESTAMPTZ | 可空 | 回包接收时间 | — |
| `provider_available_at` | TIMESTAMPTZ | 可空 | 供应商可用时刻 | — |
| `raw_sha256` | VARCHAR | 可空 | 原始回包指纹 | — |
| `version` | VARCHAR | 必填 | 发布版本 | — |

## opening_auction_daily

正式开盘集合竞价视图（含 verification_status 区分核准值与智能选股暂采值）。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | DATE | 必填 | 交易日 | — |
| `security_id` | VARCHAR | 必填 | 证券身份 | — |
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `auction_price` | DECIMAL(18,4) | 可空 | 竞价成交价（元/股） | — |
| `auction_volume_shares` | BIGINT | 可空 | 竞价成交量（股） | — |
| `auction_amount_cny` | DECIMAL(24,2) | 可空 | 竞价成交额（元） | — |
| `price_basis` | VARCHAR | 可空 | 价格口径 | — |
| `status` | VARCHAR | 必填 | 记录状态 | traded / no_trade / missing_security / missing_value / invalid_pair / identity_unverified / daily_turnover_conflict / daily_price_conflict / price_unverified / screen_only_unconfirmed / screen_provisional / suspended_missing_auction |
| `source` | VARCHAR | 必填 | 数据来源 | — |
| `received_at` | TIMESTAMPTZ | 可空 | 回包接收时间 | — |
| `provider_available_at` | TIMESTAMPTZ | 可空 | 供应商可用时刻 | — |
| `raw_sha256` | VARCHAR | 可空 | 原始回包指纹 | — |
| `version` | VARCHAR | 必填 | 发布版本 | — |
| `amount_basis` | VARCHAR | 可空 | 金额来源或计算口径 | — |
| `source_channel` | VARCHAR | 可空 | 来源渠道 | — |
| `confirmation_sha256` | VARCHAR | 可空 | 二次确认回执 SHA-256 | — |
| `screen_volume_as_reported` | VARCHAR | 可空 | 智能选股原报数量文本 | — |
| `screen_amount_as_reported` | VARCHAR | 可空 | 智能选股原报金额文本 | — |
| `screen_raw_sha256` | VARCHAR | 可空 | 智能选股回执 SHA-256 | — |
| `named_review_outcome` | VARCHAR | 可空 | 点名核对结果 | — |
| `named_review_raw_sha256` | VARCHAR | 可空 | 点名核对原件 SHA-256 | — |
| `free_review_outcome` | VARCHAR | 可空 | 补核结果 | — |
| `free_review_raw_sha256` | VARCHAR | 可空 | 补核原件 SHA-256 | — |
| `free_review_channel` | VARCHAR | 可空 | 补核渠道 | — |
| `free_reported_volume_shares` | BIGINT | 可空 | 补核来源原报量（股） | — |
| `verification_status` | VARCHAR | 必填 | 核验状态 | verified / screen_unverified / unavailable |
| `screen_publication_sha256` | VARCHAR | 可空 | 智能选股补充版本 SHA-256 | — |
| `screen_prior_status` | VARCHAR | 可空 | 智能选股补充前的状态 | — |
| `screen_amount_differs` | BOOLEAN | 可空 | 智能选股金额是否有差异 | — |

## lhb_events

沪深 A 股龙虎榜上榜事件表。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | DATE | 必填 | 交易日 | — |
| `security_id` | VARCHAR | 可空 | 证券身份 | — |
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `type` | VARCHAR | 可空 | 榜单类型 | — |
| `reason` | VARCHAR | 可空 | 上榜原因 | — |
| `event_id` | VARCHAR | 可空 | 上榜事件编号 | — |
| `quality` | VARCHAR | 可空 | 核验状态 | — |
| `source_row` | INTEGER | 必填 | 源回执中的行序号 | — |
| `raw_receipt_sha256` | VARCHAR | 必填 | 原件回执 SHA-256 | — |
| `received_at` | TIMESTAMPTZ | 可空 | 回包接收时间 | — |
| `available_at` | TIMESTAMPTZ | 可空 | 信息可得时刻 | — |
| `start_date` | DATE | 可空 | 起始日期 | — |
| `end_date` | DATE | 可空 | 结束日期 | — |
| `amount` | DOUBLE | 可空 | 供方成交额（原报） | — |
| `volume` | DOUBLE | 可空 | 供方成交量（原报） | — |
| `amplitude` | DOUBLE | 可空 | 振幅（原报） | — |
| `change_rate` | DOUBLE | 可空 | 涨跌幅（原报） | — |
| `deviation` | DOUBLE | 可空 | 偏离值（原报） | — |
| `turnover` | DOUBLE | 可空 | 换手率（原报） | — |

## lhb_seats

沪深 A 股龙虎榜营业部买卖席位明细表。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | DATE | 必填 | 交易日 | — |
| `security_id` | VARCHAR | 可空 | 证券身份 | — |
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `type` | VARCHAR | 可空 | 榜单类型 | — |
| `reason` | VARCHAR | 可空 | 上榜原因 | — |
| `event_id` | VARCHAR | 可空 | 上榜事件编号 | — |
| `quality` | VARCHAR | 可空 | 核验状态 | — |
| `source_row` | INTEGER | 必填 | 源回执中的行序号 | — |
| `raw_receipt_sha256` | VARCHAR | 必填 | 原件回执 SHA-256 | — |
| `received_at` | TIMESTAMPTZ | 可空 | 回包接收时间 | — |
| `available_at` | TIMESTAMPTZ | 可空 | 信息可得时刻 | — |
| `side` | VARCHAR | 可空 | 方向 | buy / sell / cum |
| `rank` | INTEGER | 可空 | 排名 | — |
| `agency` | VARCHAR | 可空 | 营业部 | — |
| `b_value` | DOUBLE | 可空 | 买入金额（原报） | — |
| `s_value` | DOUBLE | 可空 | 卖出金额（原报） | — |
| `event_match` | VARCHAR | 可空 | 与榜单对应 | matched / ambiguous / no_matching_event / unresolved_identity_or_key |
| `row_kind` | VARCHAR | 必填 | 来源行类别，包含空席位 | ranked_seat / cumulative / source_placeholder / unclassified |

## lhb_coverage

龙虎榜逐交易日、逐接口接收与核验覆盖表。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | DATE | 必填 | 交易日 | — |
| `method` | VARCHAR | 必填 | 数据接口 | — |
| `state` | VARCHAR | 必填 | 回包状态 | received / empty_unverified / seat_fields_unavailable / contains_placeholders / confirmed_empty |
| `raw_rows` | INTEGER | 可空 | 原始记录行数 | — |
| `target_rows` | INTEGER | 可空 | 范围内行数 | — |
| `outside_scope` | INTEGER | 可空 | 范围外记录 | — |
| `missing_identity` | INTEGER | 可空 | 缺少身份映射的记录 | — |
| `flagged_rows` | INTEGER | 可空 | 带异常标记的行数 | — |
| `unmatched_rows` | INTEGER | 可空 | 对应不到榜单 | — |
| `ambiguous_rows` | INTEGER | 可空 | 对应待核 | — |
| `placeholder_rows` | INTEGER | 可空 | 空席位行 | — |
| `raw_receipt_sha256` | VARCHAR | 可空 | 原件回执 SHA-256 | — |
| `wire_bytes` | BIGINT | 可空 | 接收字节数 | — |
| `primary_rows` | INTEGER | 可空 | 主来源行数 | — |
| `supplement_rows` | INTEGER | 可空 | 补查返回行数 | — |
| `supplement_conflicts` | INTEGER | 可空 | 补查冲突行数 | — |
| `rechecked` | BOOLEAN | 可空 | 是否复核 | — |

## minute_bars

沪深普通 A 股 1 分钟行情表核心字段。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | DATE | 必填 | 交易日 | — |
| `bar_time` | TIMESTAMP | 必填 | 分钟时间（北京时间） | — |
| `security_id` | VARCHAR | 必填 | 证券身份 | — |
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `adjustment` | VARCHAR | 可空 | 复权方式 | — |
| `frequency` | VARCHAR | 可空 | 行情周期 | — |
| `volume_native` | DOUBLE | 可空 | 供方原报数量，单位未经换算 | — |
| `amount_native` | DOUBLE | 可空 | 供方原报金额，单位未经换算 | — |
| `open` | DOUBLE | 可空 | 开盘价（元） | — |
| `high` | DOUBLE | 可空 | 最高价（元） | — |
| `low` | DOUBLE | 可空 | 最低价（元） | — |
| `close` | DOUBLE | 可空 | 收盘价（元） | — |
| `volume_shares` | DOUBLE | 可空 | 成交量（股） | — |
| `amount_cny` | DOUBLE | 可空 | 成交额（元） | — |
| `num_trades` | BIGINT | 可空 | 成交笔数 | — |
| `version` | VARCHAR | 必填 | 发布版本 | — |

## financial_pit

V9 加补缺链得到的模型面板，V10 为同口径查询副本。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `security_id` | VARCHAR | 必填 | 证券身份 | — |
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `trade_date` | TIMESTAMP | 必填 | 交易日 | — |
| `price_volume_valid` | BOOLEAN | 必填 | 量价样本有效标记 | — |
| `loss_flag` | BOOLEAN | 可空 | 亏损标记 | — |
| `vendor_log_market_cap` | DOUBLE | 可空 | 供方市值对数 | — |
| `ordinary_book_to_vendor_market_cap` | DOUBLE | 可空 | 普通股账面权益与供方市值之比 | — |
| `parent_earnings_yield_ttm` | DOUBLE | 可空 | 归母盈利收益率（滚动十二个月） | — |
| `parent_roe_ttm` | DOUBLE | 可空 | 归母净资产收益率（滚动十二个月） | — |
| `revenue_yoy` | DOUBLE | 可空 | 营收同比增速 | — |
| `liabilities_to_assets` | DOUBLE | 可空 | 资产负债率 | — |
| `operating_cashflow_to_abs_profit_ytd` | DOUBLE | 可空 | 年初至今经营现金流与利润绝对值之比 | — |
| `consolidated_roa_ttm` | DOUBLE | 可空 | 合并口径滚动资产收益率 | — |

## closing_daily

盘后增量发布的日线行情、状态与估值表核心字段。

| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |
|---|---|---|---|---|
| `trade_date` | TIMESTAMP | 必填 | 交易日 | — |
| `stock_code` | VARCHAR | 必填 | 股票代码 | — |
| `open` | DOUBLE | 可空 | 开盘价（元） | — |
| `high` | DOUBLE | 可空 | 最高价（元） | — |
| `low` | DOUBLE | 可空 | 最低价（元） | — |
| `close` | DOUBLE | 可空 | 收盘价（元） | — |
| `pre_close` | DOUBLE | 可空 | 昨收价（元） | — |
| `open_post` | DOUBLE | 可空 | 后复权开盘价 | — |
| `close_post` | DOUBLE | 可空 | 后复权收盘价 | — |
| `limit_up` | DOUBLE | 可空 | 涨停价（元） | — |
| `limit_down` | DOUBLE | 可空 | 跌停价（元） | — |
| `volume_shares` | DOUBLE | 可空 | 成交量（股） | — |
| `amount_cny` | DOUBLE | 可空 | 成交额（元） | — |
| `trade_status_native` | VARCHAR | 可空 | 交易状态 | — |
| `is_st` | BOOLEAN | 可空 | ST 状态 | — |
| `is_suspended` | BOOLEAN | 可空 | 停牌状态 | — |
| `identity_warning` | BOOLEAN | 可空 | 证券身份提示 | — |
| `units_verified` | BOOLEAN | 可空 | 单位已核实 | — |
| `market_cap_cny` | DOUBLE | 可空 | 供应商日市值（元） | — |
| `ep` | DOUBLE | 可空 | 归母盈利收益率 EP | — |
| `bp` | DOUBLE | 可空 | 账面市值比 BP | — |
| `finance_status` | VARCHAR | 可空 | 财务状态 | — |
| `st_evidence_id` | VARCHAR | 可空 | ST 依据编号 | — |
| `suspension_evidence_id` | VARCHAR | 可空 | 停牌依据编号 | — |
| `market_group` | VARCHAR | 可空 | 供方市场分组 | — |
| `ep_state` | VARCHAR | 可空 | 盈利收益率可用状态 | — |
| `finance_check_reason` | VARCHAR | 可空 | 财务检查原因 | — |
| `market_cap_reason` | VARCHAR | 可空 | 市值缺失或核验原因 | — |
| `cap_batch` | VARCHAR | 可空 | 市值来源批次 | — |
| `post_batch` | VARCHAR | 可空 | 后复权行情批次 | — |
| `trade_evidence_id` | VARCHAR | 可空 | 交易依据编号 | — |
| `policy_version` | VARCHAR | 可空 | 规则版本 | — |
| `plain_received_at` | VARCHAR | 可空 | 普通行情接收时刻文本 | — |
| `plain_batch` | VARCHAR | 可空 | 原始价格行情批次 | — |
| `post_received_at` | VARCHAR | 可空 | 后复权行情接收时刻文本 | — |
| `bp_state` | VARCHAR | 可空 | 账面市值比可用状态 | — |
| `quantity_anomaly` | BOOLEAN | 可空 | 数量异常标记 | — |
| `suspended_market_response` | BOOLEAN | 可空 | 停牌来源返回标记 | — |
| `market_completeness_verified` | BOOLEAN | 可空 | 市场完整性核验结果 | — |
| `finance_checked` | BOOLEAN | 可空 | 财务依据已核对 | — |
| `report_adjustment_observed` | BOOLEAN | 可空 | 是否观察到报表修订 | — |
| `in_suspended_list` | BOOLEAN | 可空 | 在停牌名单中 | — |
| `keep_existing_position` | BOOLEAN | 可空 | 旧仓延续标记 | — |
| `trade_market_response` | BOOLEAN | 可空 | 交易名单来源返回标记 | — |
| `entry_candidate` | BOOLEAN | 可空 | 原发布的候选标记，未必剔除 ST | — |
| `in_trade_list` | BOOLEAN | 可空 | 在交易名单中 | — |
| `membership_overlap` | BOOLEAN | 可空 | 交易名单与停牌名单重叠 | — |
| `listed_candidate` | BOOLEAN | 可空 | 上市候选标记 | — |
| `cap_received_at` | TIMESTAMPTZ | 可空 | 市值接收时刻 | — |
| `trade_observed_at` | TIMESTAMPTZ | 可空 | 交易状态观察时刻 | — |
| `finance_checked_at` | TIMESTAMPTZ | 可空 | 财务核对时刻 | — |
| `suspension_observed_at` | TIMESTAMPTZ | 可空 | 停牌状态观察时刻 | — |
| `st_observed_at` | TIMESTAMPTZ | 可空 | ST 状态观察时刻 | — |
| `filings_received_at` | TIMESTAMPTZ | 可空 | 财报接收时刻 | — |
| `disclosures_received_at` | TIMESTAMPTZ | 可空 | 公告接收时刻 | — |
| `disclosure_date` | TIMESTAMP | 可空 | 披露日期 | — |
| `ep_annual_csmar_date` | TIMESTAMP | 可空 | 盈利收益率的年报参照日期 | — |
| `report_version_date` | TIMESTAMP | 可空 | 报表版本日期 | — |
| `report_period` | TIMESTAMP | 可空 | 财务报告期 | — |
| `ordinary_book_cny` | DOUBLE | 可空 | 普通股账面权益（元） | — |
| `parent_profit_ttm_cny` | DOUBLE | 可空 | 归母净利润（滚动十二个月，元） | — |
| `volume_native` | DOUBLE | 可空 | 供方原报数量，单位未经换算 | — |
| `amount_native` | DOUBLE | 可空 | 供方原报金额，单位未经换算 | — |
