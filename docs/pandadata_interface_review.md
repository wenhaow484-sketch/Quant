# PandaData 历史股票池与后复权接口复核

核验日期：2026-10-25；本机 SDK：`panda_data 1.0.4`。本次仅接口调查与有限样本，不开展全市场历史下载，不改既有 Core 快照，不发布正式研究数据。

## 证据来源及边界

1. [官方 API 入口](https://www.pandaaiquant.com/docs/api?api=data_overview)：匿名 HTTPS 取得页面壳，未取得登录后的字段内容；不把页面壳视为完整文档。
2. [官方数据服务](https://www.pandaaiquant.com/docs/data)：公开说明 A 股范围为上交所、深交所，字段文档需登录；没有北交所完整覆盖保证。
3. [官方历史行情指南](https://www.pandaaiquant.com/docs/strategy/market-data)：区分 Bar 与 SDK DataFrame，不能借用 Bar 单位证明历史接口单位。
4. 官方数据服务链接的 [API Skill 参考](https://github.com/quantskills/skill-pandadata-api/blob/main/references/api-docs.md)：旧版本材料，未列新增停牌/ST 接口；仅作辅助，不能代替本机 SDK。只记录核验结论，不复制参考文档正文或供应商行情。
5. 实际安装包的函数、校验器及请求构造代码；真实返回字段与覆盖以哈希校验后的本地缓存及本次 Raw 为准。SDK 有方法不等于服务端有权限、完整数据或时点正确性。

## 调查阶段能力对照

下列全部方法在 SDK 1.0.4 顶层导出。日期均为 `YYYYMMDD`；`**kwargs` 并非扩展参数许可，SDK 会拒绝多余参数。

| 接口 | 实际 Python 参数（默认值省略） | 用途/文档字段 | 历史及待验证事项 |
| --- | --- | --- | --- |
| `get_trade_list` | `date: str/list[str]`, `exchange` | 指定日期在售名单；`symbol,date` | 必须给非空日期；SH/HK/US，SH 实际含沪深；是否等于可交易、是否全量待实测 |
| `get_suspended_list` | `symbol=None, *, start_date, end_date, is_suspended=None` | 逐日停牌状态，非区间事件；实测 `symbol,date,is_suspended` | 起止必填，可按布尔状态过滤；省略代码是市场范围请求，需单独限定日期 |
| `get_stock_daily_post` | `symbol, start_date, end_date, fields, indicator, st=True` | 后复权日线；实测含 OHLC、`volume,amount,num_trades,pre_close,limit_up,limit_down,name,trade_status,symbol,date` | 起止必填且跨度不超过 5 年；量与普通接口不同，昨收未随 OHLC 复权，不可整表沿用普通口径 |
| `get_stock_daily` | 同上 | 普通日线；实际缓存含 `amount` | 退市样本历史仍返回，缺行/零量/原生状态不可直接等同停牌 |
| `get_stock_status_change` | `symbol, start_date, end_date, fields` | 特殊处理事件；`symbol,date,change_date,description,name,type`，实际另有 `info_date` | 不是全量逐日 ST 表，前史和公告可得时点不能由事件名称推定 |
| `get_st_list` | `symbol=None, *, start_date, end_date, is_st=None` | 逐日 ST 状态，与停牌独立；实测 `symbol,date,is_st` | 起止必填；过滤后缺行不能补 false；摘牌日仍返回 false，不证明在市 |
| `get_stock_detail` | `symbol, fields, status, date` | 证券基本信息，包括上市/摘牌等观察字段 | 接受历史 date，但缓存返回后来名称及未来摘牌日，不是可靠 PIT 主表 |
| `get_trade_cal` | `start_date, end_date, exchange='SH', is_trading_day, fields` | `nature_date,is_trade,pretrade_date,next_trade_date,exchange` | SH/HK/US；不能由 SH 日历宣称已验证沪深北全部历史规则 |

补充候选：`get_adj_factor(symbol,start_date,end_date,fields)` 用于检验调整关系及公告时点；`get_stock_daily_pre` 前复权也存在，但本轮围绕后复权不重复下载；当前证券列表/`get_stock_detail_active` 不能修复历史幸存者偏差。包顶层 `get_stock_detail_all` 实际别名指向 `get_stock_detail`，不能凭名称认定可提供完整历史证券主表。

## 有界实测计划

样本代码 `000001.SZ`、`002411.SZ`、历史北交所代码 `835185.BJ`。新增业务请求最多 13 次，失败不自动重试；仅此任务显式 HTTP 授权，不修改默认 HTTPS、不关闭证书校验、不持久化认证。

| 请求 | 范围 | 次数 |
| --- | --- | --- |
| `get_suspended_list`，省略 symbol、`is_suspended=True` | 20220701、20230504、20230619、20230711、20230712 各单日 | 5 |
| `get_suspended_list`，两只沪深样本，不筛布尔 | 20230504—20230620 | 1 |
| `get_st_list`，两只沪深样本，不筛布尔 | 20220629—20220705、20230710—20230712 | 2 |
| `get_stock_daily_post`，000001.SZ | 20230612—20230616、20230612—20230620 | 2 |
| `get_stock_daily_post`，002411.SZ | 20230710—20230712 | 1 |
| `get_adj_factor`，000001.SZ | 20230101—20231231（事件数据，不是全年行情） | 1 |
| `get_stock_daily`，835185.BJ | 20230710—20230712 | 1 |

已有 Raw/旧审计 JSON 只读核验哈希后复用；复用覆盖窗口的年度缓存不意味着本次重新下载全年。新接口批次保存在现有 Raw 目录格式，使用独立 `state/interface_audit.duckdb` 登记，防止主流程把审计数据误纳入 Core。审计不更新主 catalog 或研究准入。

## 初步设计判断

股票池并集是候选规则。需证实两端同一时点、状态覆盖、历史退市、长期停牌、整理期、首日/摘牌边界和北交所分母；重复可去重，重叠须单独报告，缺席保持未知。ST 独立连接，不等同不可交易。

后复权仅在调整公式、字段一致性和可得时间得到证实后用于收益类研究。不能假设返回的昨收和 OHLC 同一口径，也不能直接认定总回报。原始交易回测仍需要不复权成交价、涨跌停、公司行为和现金流。

## 准确调用形式与返回字段

SDK 函数签名中的默认空值不等于业务上允许不填。普通和后复权日线必须填日期；逐日状态必须填起止；名单必须填 date。其余可空日期仍应在研究请求中显式限定。

```python
get_trade_list(date="", exchange="SH", **kwargs)
get_suspended_list(symbol=None, *, start_date="", end_date="", is_suspended=None, **kwargs)
get_stock_daily_post(symbol="", start_date="", end_date="", fields=None, indicator="", st=True, **kwargs)
get_stock_daily(symbol="", start_date="", end_date="", fields=None, indicator="", st=True, **kwargs)
get_stock_status_change(symbol=None, start_date=None, end_date=None, fields=None, **kwargs)
get_st_list(symbol=None, *, start_date="", end_date="", is_st=None, **kwargs)
get_stock_detail(symbol="", fields=None, status=None, date=None, **kwargs)
get_trade_cal(start_date=None, end_date=None, exchange="SH", is_trading_day=None, fields=None, **kwargs)
get_adj_factor(symbol=None, start_date=None, end_date=None, fields=None, **kwargs)
```

- `symbol` 接受字符串或字符串列表；本机代码验证器接受 SH/SZ/BJ，但不证明服务端覆盖。`fields` 接受字符串或列表，仅限有该参数的方法；状态/名单方法不接受它。
- `is_suspended/is_st` 只接受布尔或 None；None 不筛选，True 只取真，False 只取假。SDK 发给服务端的键分别是 `isSuspended/isSt`。
- `is_trading_day` 为 0/1 或 None；`exchange` 校验只接受 SH/HK/US，不能直接传 SZ/BJ。SH 实际含沪深股票，不把请求标签当作证券交易所后缀。
- `indicator=""` 不主动筛指数池，`st=True` 不主动排 ST；本次不使用其他 indicator 或 `st=False`。`status` 只作为原生筛选参数，不把数值擅自映射在市。

实际返回字段（本次新 Raw 与已核验缓存）：

| 方法 | 完整已观察列 |
| --- | --- |
| trade_list | `date,symbol` |
| suspended_list | `symbol,date,is_suspended`（bool） |
| st_list | `symbol,date,is_st`（bool） |
| daily | `symbol,date,close,high,limit_down,limit_up,low,name,open,pre_close,trade_status,volume,amount` |
| daily_post | `symbol,date,open,high,low,close,volume,amount,num_trades,pre_close,limit_up,limit_down,name,trade_status` |
| status_change | `symbol,date,change_date,description,info_date,name,type`；`info_date` 的金融含义未知 |
| detail | `symbol,abbrev_symbol,board_type,de_listed_date,issue_price,listed_date,market_tplus,min_order_amount,name,office_address,province,purchasedate,sector_code,sector_code_name,special_type,status,trading_code,trading_hours` |
| trade_cal | `next_trade_date,pretrade_date,exchange,is_trade,nature_date` |
| adj_factor | `symbol,ex_date,announcement_date,ex_cum_factor,ex_end_date,ex_factor` |

这些是观察到的列，不保证其他品种/时间永不增减。Raw 保留新列；Core 未定义的列不能凭名字补金融含义。

## 实测证据与历史股票池结论

新采集 run `322c82358cd249c280ad9aad549f72a7`：13 个业务请求、13 个 Raw 批次、236 行，其中 BJ 日线 0 行。复用旧审计的 10 个文件：5 个名单、两只证券的 2023 日线、一个历史 detail、一个事件集及一个日历。旧 manifest 和每个文件均校验 SHA256；其记录日期为 2026-10-24，不能把复用当成本次新请求或当年的实时档案。

| 日期 | 在售名单 T | 停牌名单 S（true） | T∩S | T∪S | 必康样本 |
| --- | ---: | ---: | ---: | ---: | --- |
| 2022-07-01 | 4713 | 9 | 0 | 4722 | 在 T，ST 开始但非停牌 |
| 2023-05-04 | 4904 | 70 | 0 | 4974 | 不在 T，在 S；并集补回 |
| 2023-06-19 | 4982 | 29 | 0 | 5011 | 整理期开始，在 T、不在 S |
| 2023-07-11 | 5003 | 15 | 0 | 5018 | 最后交易日仍在 T |
| 2023-07-12 | 5005 | 14 | 0 | 5019 | 摘牌日两边均不含 |

五个并集只观察到 SH/SZ，无 BJ。北交所旧代码 `835185.BJ` 的三日日线为空；[北交所新旧代码表](https://www.bse.cn/service/code_mapping.html) 确认贝特瑞 835185→920185，并注明原精选层平移证券的日期口径。本次没有把新代码改写进历史，也没有验证服务是否要求新代码回查。空表可能涉及覆盖、映射、权限或 SDK 空响应，不能单凭它定位原因。

两只显式股票 20230504—20230620 的停牌表各 34 行：必康前 32 个交易日为 true，20230619/20 为 false；平安均 false。本次覆盖约一个半月，不足以证明跨年长期停牌、暂停上市、极端历史时期和全退市证券完整性。

ST 独立表在 20220701 开始把必康记 true，之前两个样本交易日为 false；20230710/11 true，20230712 false。**摘牌日仍返回 ST=false，不能把 false 当作正常上市或可交易证据**，必须先约束历史在市范围。观察到的实施日、整理期与摘牌边界分别与[深交所终止上市公告](https://www.szse.cn/disclosure/notice/t20230609_601077.html)、[公司摘牌公告](https://static.cninfo.com.cn/finalpage/2023-07-12/1217273034.PDF) 相符。

结论：并集明显优于单独在售名单，已验证它可以补回此例停牌证券；**仍是 candidate，不能宣称完整历史在市 A 股全集**。五日无重叠不是所有历史无重叠的证明；以后若重叠须保留两侧来源并报冲突，不静默偏向“可交易”。名单也不能证明涨跌停、日内停牌、流动性或委托可成交。

完整性待补：交易所历史上市/摘牌清单与证券代码变更、日度停复牌公告/历史行情、历年统计分母和另一独立获授权供应商。须单独覆盖沪深北、上市首日、摘牌日、无整理期退市、长期停牌及更早交易制度；统计总数一致仍需逐代码集合对账。现有已退市公司公告入口可从[深交所历史信息](https://www.szse.cn/www/marketServices/message/period/delisted/) 接续；不以今天证券列表倒推。

## 后复权及 XGBoost 结论

平安样本围绕 20230614 除权除息日，实测 7 行；两次请求前 5 行所有列完全相同。除权日期与[公司权益分派公告](https://static.cninfo.com.cn/finalpage/2023-06-07/1217003232.PDF)、[公司 2023 年报](https://static.cninfo.com.cn/finalpage/2024-03-15/1219306493.PDF) 相符。后复权的必康最后两日日线也仍保留，但不能外推所有退市股票或所有历史年份。

| 字段 | 与普通日线逐键比较 | 研究含义 |
| --- | --- | --- |
| OHLC、limit_up/down | 随日期乘累积比例；除息日前后比例改变 | 后复权涨跌停不是实际委托价格，不能整行当成交 Bar |
| pre_close | 7/7 与普通接口相同，未随 OHLC 调整 | `post.close / post.pre_close - 1` 混口径，不可直接用作收益 |
| volume | 7/7 与普通接口不同；本窗口比值近似恒定 | 单位和调整机制未解释，不能并入普通成交量或据此做流动性筛选 |
| amount | 7/7 与普通接口相同 | 只证明此样本数值相同，尚未独立证明单位 |
| num_trades | 普通接口未返回，后复权返回非空数值 | 没有确认定义/计数口径，保留 Raw，不填进 Core |

`get_adj_factor` 返回一条 2023 事件。样本中，除息日及以后 `P_post ≈ P_plain × ex_cum_factor`，此前 `P_post ≈ P_plain × ex_cum_factor / ex_factor`；OHLC 与涨跌停六列的最大绝对误差约为五位小数的舍入量级（约 0.00005）。这支持“累积乘数 + 单次步进比例”的**本事件局部解释**；旧参考把两列标为前/后复权，与实测作用不能直接对应。送转、配股、多次事件、初始锚点、精度、修订及股息再投资假设尚未证明，不能发布普遍公式或称其为已验证总回报。

复权因子另有两项时点问题：

- 查询截止 20231231 仍带 `ex_end_date=20240613`，它是后来才能确定的区间信息；必须保留原值用于审计，但不能作历史特征、股票池条件或当时已知的区间结束。
- `announcement_date=20230613` 与本事件股权登记日一致；公司实际于 20230607 发布实施公告。字段不能直接当实际披露时间或映射 `available_at`，需要公告交叉核验。

历史 detail 请求也含未来摘牌日期和后来名称，证明确有时点污染。名单/逐日状态日期正确只证明这些样本响应的业务日期，不证明其没有后续修订。日历含 next_trade_date 是日历前瞻字段，不能混成实际交易结果；提前获知的计划日历与事后修订须区分。

对于 XGBoost：**可作为继续验证的价格候选源，当前不能直接投入正式训练/回测**。若价格因子通过验证，动量可按截至 t 的后复权 close 与过去 close 的比值构造；未来收益只作为标签，注明预测时点、持有期、无法成交/退市处理，不能把标签是否存在用于筛验证股票池。避免把绝对后复权价、上述 volume、未核实 num_trades、未来区间结束或后来名称直接作为特征。

单次查询末日延长而前缀不变只排除本窗口的一类端点归一化差异，无法证明 2023 年实时会见到同一版本。必须保存下载批次/时间、修订版本；使用经验证且在 t 已生效并已公开的公司行为，禁止用未来事件反推当时可得信息，窗口与预处理限训练时间范围。训练边界剔除尚未实现的标签，按时间滚动验证。

直接读后复权行情在技术上不要求先下载因子；但要解释公式、控制时点、审计修订或由普通行情重建，仍需因子和公司行为证据。真实交易回测需独立不复权成交价、当时涨跌停、量额、可成交约束，以及分红/股本与现金账本，不能用后复权价替代真实买卖价格。

## Raw / Core 的最小变更决策

- 保持现有不可变 Raw Parquet、月度 Core 分区、快照机制。新增审计保留原字段、原值、参数、批次、时间、SDK 及源码哈希；认证不落盘。
- `provider.py` 的安全认证实现不必重写，原两只股票/四接口采样保持原边界。新增 `PandaDataProbeProvider` 复用它，严格绑定上述 13 项请求；未列日期、全历史范围或额外股票均拒绝。
- Raw 参数白名单补名单、停牌、ST、后复权、复权因子；审计仅登记在独立 audit catalog。主流程前置拒绝未支持的 Core 方法，不能混写两种日线口径。
- `candidate_union` 与 `compare_daily_quotes` 是离线核验工具，显式报告重叠/未知和字段差异，不发布历史股票池或自动换算价格。
- 下一步 Core 设计见[数据字典](data_dictionary.md)：逐日状态、名单观察、复权事件先作为隔离候选。没有金融验收，本轮不加物理 Core 表、不改现有键、不升主契约 `core-v1`。
- 将来优先存一份经过验证的不复权 OHLCV/成交额 + 可追溯因子/公司行为，以显式版本的视图或 Mart 派生调整价格。Raw 的不同接口返回仍各自不可变；不能为节省空间删已保存证据。重叠窗口两份小样本是端点一致性验证所需，不推广为全市场双份 OHLCV。若不能重建供应商后复权，只在有明确用途时单独建带 `price_variant` 键的价格表，不复制已证明相同的量额列。

## 测试、完整性与复现

```powershell
python scripts/probe_interfaces.py
python scripts/probe_interfaces.py --write
python scripts/run_tests.py
```

第一条只打印计划；第二条默认 HTTPS，仅当前任务另行明确授权才可临时附加 `--allow-http-this-run`。禁止把本次许可持久化。命中 13 个 Raw 后第二条完全复用，不登录或联网；不提供自动 refresh。

主键按 `(symbol,date)` 或因子的 `(symbol,ex_date)` 核验，本次 236 行无重复、无空业务键，非空日状态/行情均无越界日期或额外样本代码。五次名单用同日集合并集，分别报告两侧、交集、并集与交易所后缀；价格用 `symbol/date` 一对一连接，逐列比较数值及比例，前缀按同键排序后比较全部列。详细 Raw manifest/Parquet 哈希、类型与缓存来源仅在本地运行证据中保存，真实行情不写入 Git 文档或测试夹具。

`python scripts/run_tests.py` 实际通过 67 项离线测试（13.869 秒）：含原有 58 项及本次 9 项新增边界/集合/口径/安全会话测试。覆盖审计和主 catalog 隔离、未支持方法禁止入 Core、固定计划越界拒绝、缓存重跑不认证、重复/错日名单拒绝、ST/在市未知保持、混合昨收与量额差异及非有限值检测。它们不是历史金融完整性的证明。

真实缓存重跑 run `2f890882462d4b13a1e306a9772717d9`：`downloaded=0,reused=13`，未加入 HTTP 开关，未进入 Provider、未认证/联网，Raw 批次数仍为 13。真实质量检查和缓存复用均不改变 `research_ready=false`。

操作前登记数据目录 299 个既有文件及本地配置哈希；真实采集及重跑后原文件均未改变、未删除，主 catalog、旧空测试库、既有 Core 与原始报告保持原哈希。新增 26 个 Raw 文件、一个独立审计 catalog、两份运行报告及本地汇总证据；没有清理原始数据，没有改持久网关，没有创建 SDK `user.json`。Git 修改仅限本任务的代码、测试及文档，未提交、未推送，等待验收。

验收仍须解决：沪深北历史分母和代码映射；跨年停牌与全部退市样本；状态表覆盖与修订；复权完整公式及量单位；因子实际披露时间与未来区间；可靠 HTTPS。任何一项不能由离线测试通过替代。
