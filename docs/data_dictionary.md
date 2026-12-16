# 第一版数据字典与字段映射

> 当前公开列、类型、键和时点以 [自动生成的字段表](fields.md) 为准。本文保留各时期的口径、原始映射与验收依据。[统一读取示例](architecture.md)

`data_api.read_closing_month(settings, month=...)` 读取盘后整月接续表 `closing_monthly_v1`。继承盘后价格、财务值、来源及可用时间。`entry_date` 是下一交易日，`exit_date_{5,10,20}d` 是对应退出日，`return_{5,10,20}d` 是小数表示的开盘报价收益。退出日为空表示未到期，退出日存在而收益为空表示缺少可用报价或身份依据。详见[盘后归档](closing_update.md)。

同花顺指数按指数代码保存一份日行情。日期目录、指数成分、板块成分与官方涨跌家数独立登记。指数代码和股票板块代码分别保留，所查日期与实际取件时间分别记录。[字段、覆盖与回补](ths_indices.md)

`lhb_events` 是上榜事件，`lhb_seats` 是原报买卖排名、累计与空席位占位，`lhb_coverage` 保存每个接口、每个日期的接收及补查状态。席位上的 `event_match` 记录与榜单的对应依据。[龙虎榜字段与时间](lhb.md#字段与时间)

竞价的 `source_channel` 记录采用的接口。`confirmation_sha256` 可追溯用于核对股数的另一条回包。`screen_volume_as_reported`、`screen_amount_as_reported` 和 `screen_raw_sha256` 保留智能选股原始报价及回包指纹。[竞价字段及单位](opening_auction.md#数据及时间)

小成交量复核的分区增加 `named_review_outcome` 和 `named_review_raw_sha256`，可区分两条行情回包均报零、点名报零、两边股数相同、点名修订股数及冲突或精度待核。已确认的数值来自 `source_channel`，智能选股原报值单独保留。[竞价字段及单位](opening_auction.md#数据及时间)

旧 iFinD 账号后续复核的来源、回包和原始股数另存为 `free_review_channel`、`free_review_raw_sha256` 和 `free_reported_volume_shares`，复核结果在 `free_review_outcome`。明确零股折合零元，正数按当天不复权开盘价计算金额。[竞价字段及单位](opening_auction.md#数据及时间)

独立日表 `opening_auction_daily` 每个交易日、每只证券一行，记录 iFinD 开盘集合竞价股数、人民币成交额、核验后的成交价及来源。`amount_basis` 区分供应商原值、按开盘价计算和预览明确报零。[竞价字段、单位和状态](opening_auction.md#数据及时间)

正式视图用 `verification_status` 区分 `verified`、`screen_unverified` 和 `unavailable`。暂采行的 `status` 为 `screen_provisional`，`screen_publication_sha256` 指向本版暂采清单。原始状态保存在 `screen_prior_status`，原报股数和金额分别保存在 `screen_volume_as_reported`、`screen_amount_as_reported`，`screen_amount_differs` 标记原报金额与计算金额的差异。

`minute_post_derived` 提供单列来源标识「推算后复权」和逐价字段。以收盘为例，`close` 是选定值，`close_lower`、`close_upper` 是可行上下界，`close_is_unique` 表示上下界相等。开、高、低使用同一组后缀。[字段、数据来源与验收](minute_bars.md#推算后复权)

普通和后复权 1 分钟的字段、版本键、可用单位及逐证券日状态见[分钟字段映射](minute_bars.md#字段与验收)。

`ifind_amount_basis=snapshot_cumulative_within_half_yuan` 表示逐一核对 240 个分钟终点的快照累计股数和成交额，累计股数一致，整数元累计额与快照相差至多半元且收盘总额相同。按实际精度保留原始金额。[快照与分钟终点的口径](minute_bars.md#八个剩余证券日的分钟价差)

`minute_coverage` 中，`opening_check`、`first_traded_at` 和 `leading_empty_minutes` 记录采用的日开盘核对方法、首个有成交分钟及此前的空分钟数。`ifind_daily_trades` 与 `ifind_amount_basis` 分别给出 iFinD 全天成交笔数和成交额的比较精度。只有经此核对收录的普通分钟记录才有这组覆盖字段。[取值和验收条件](minute_bars.md#首个有成交分钟的独立核对)

`minute_rechecked_bars` 提供有单股回包佐证的复查分钟线。`price_source` 标示「供应商单股复查」，`quality_status` 沿用正式覆盖表标记，`has_trades` 表示该分钟的 `num_trades` 大于零。[复查范围及价格口径](minute_bars.md#历史超时请求的逐股复查)

财务补缺研究版的 `ordinary_book_cny` 是截至信号日已核对的归母普通股账面净资产，保留正负号。按归母权益减去计入权益的优先股、永续债及其他非普通权益，或以同一版合并权益明细核对。BP 分母仍用同日供应商正市值。利润率所用的 `assets_prior_end_cny`、`parent_equity_prior_end_cny` 对应上年同一季度的期末，须区分年末比较列、调整后期初和同季度期末。[字段来源、案例与读取命令](target_recovery_v1.md)

V9 沿用八个模型列及其单位。在 `component_use` 中，`part` 为金额所属期末，`carrier` 为承载金额的报告期，`pub` 为这版金额的公告日，`last_day` 为其可用于研究的最后信号日（含当天）。`received` 记载来源取得时间。合并表金额统一为人民币元。实际修复旧值时，`fixes` 记录旧金额、新金额、来源及适用区间，`feature_changes` 按证券日列出依赖它的因子怎样变化。`gap_decisions` 保存每项尚缺及已恢复的理由，`opening_reconciliations` 保留同一原页中上年末与调整后期初的两列及供应商版本。[V9 口径、原页例子及验收](ml_complete_v9.md)

V8 的 `component_use` 为证券日与组成项的实际用值记录。`part` 为该金额所属会计期末，`pub` 为承载该版金额的公开日期，`last_signal_day` 为最后可使用的信号日（含当天）。`route`、`witness` 和 `version_id` 记录核验方法、目录或原件定位、供应商版本。IPO 文件可一次承载多个报告期，`pub` 不代指所有历史期间的原始首披日。四类金额用人民币元，ROE、ROA 和 EP 用小数。[V8 读取与样例](ml_disclosure_v8.md)

V6 的 `parent_profit_ttm_cny` 是本信号日、原目标报告期已披露的归母净利润 TTM。CSMAR 原生字段为 `FS_Comins.B002000101`（合并表 A），PandaData 对应 `parent_profit`。`first_disclosure` 为主报告首披日，`evidence_tick` 为所选组成状态的起始信号日，`source` 记录所用版本依据，`recovered_numerator` 标记本次补回的金额。源行、组成期及各自公开日留在本地证据分区。[共用金额接口与定义](ml_parent_v6.md)

V5 保留八个模型字段名。合并 ROA 的净利润可由同一报告期的合并间接法现金流量表 `D000101000` 核实。归母 EP 和 ROE 使用归属于母公司所有者的利润。`pub` 是证据公开日，`last_signal_day` 是含当日的最后有效信号日，`witness` 定位原表行或公告页。`delta` 在本地保存新增值、组成金额及实际采用的依据。[字段用途与新旧覆盖](ml_profit_v5.md)

直接市值与 BP V2 的 `direct_cap` 是按原代码、交易日取得的 PandaData `get_factor.market_cap` 原值。`market_a` 是可用于 Size 的 A 股市值，`market_common` 是 BP 可用的全部普通股估值。`signed_common` 为有依据的归母普通股净资产，`book_value` 仅在披露、250 日和正权益条件满足后有值。`basis_day`、`anchor_public`、`anchor_from`、`trade_date` 与 `retrieved_at` 分别记载参照对应日期、公开日、允许使用日、价格日和真实采集时间。金额为人民币元，BP 为小数，Size 取自然对数。数值、范围、原因和来源可以同时查询。[V2 口径及限制](style_cap_v2.md)

财务与规模特征的 `raw_characteristics` 保留金额、A 股未复权报价、观察股数、经核准的股份范围、推定披露日和缺失原因。`style_exposures` 是同日量价合格人群的等权标准分。`model_features` 按冻结 Mart 顺序保留原值及 NaN。`m_a` 使用生效 A 股总本，`m_q` 为按 A 股报价的全部普通股估值。`parent_roe_ttm` 使用归母利润和两端为正的归母权益。`cash_profit` 沿用同累计期 CFO 与正合并净利润。以 `security_id, stock_code, trade_date` 联查，金额用元、股数用股。[7+1 逐项公式与用途](style_characteristics.md) · [原生字段与项目 ID](../config/style_characteristics_v1.json)

CSMAR 金融专表以 `Stkcd, EndDate, Typrep` 区分证券、报表日期和合并范围。A 为合并、B 为母公司，1 月 1 日为期初。项目先映射资产、负债、行业列报收入、含少数股东损益的净利润、直接法经营现金流净额。专表 `B001100000` 的列报收入同比使用独立 ID。四项原生 FI、同定义列、专表计算、版本阻断和逐字段公告回放可分别查询。[字段映射及来源](csmar_sector_statements.md) · [发布登记](../config/csmar_sector_release_v1.json)

CSMAR 历史指标面板以 `security_id, trade_date` 标识原候选，`feature_available_at` 是冻结信号时钟，`state_day` 连接该身份的共享状态。各指标的 `_status` 记录直接值、重建值或阻断原因，`_day` 是最后支撑披露的日期。字段证据表的 `first_used` 标记本版首次查询该版本的信号日期，真实的披露日、原始来源行与修订记录在该字段的证据明细中。[v2 字段及读取示例](csmar_indicator_history.md)

CSMAR 通用目录按 `csmar.<源表>.<源字段>` 定位到本地 DES 定义、手册页、单位、覆盖及允许用途。FS、FI、IAR 和 AEC 的日期、报表类型与来源分别解释。全部 980 个来源字段可检索，426 个 FI 数值项与标识、日期、版本列分开。[最新指标目录及版本](csmar_indicator_library.md)

CSMAR 财务使用独立字典，FS 的 A/B 报表范围和 AEC 的 A/B/C/D 列角色分别解释。公告 ID、原代码和原金额文本全部保留。衍生事件中的 `before_yuan / adjustment_yuan / after_yuan` 为定点金额，`stated_period` 保留供方所列报告期，`candidate_balance_date` 只为资产负债表期末候选，期初的实际余额日须由原文确认。链接、会计恒等式、字段名匹配和历史准入各有独立状态。[CSMAR 字段、复核与可用范围](csmar_financial.md)

年度总资产来源核查使用独立的本地旁证，不改变下面的旧字段。`balance_date` 是原表所列余额日；`role` 为原年度期末、明示重述期末、该次披露列示的期末或调整后次年期初。`basis` 指本列采用的会计基础，`day/usable_from/received_at` 分别为正式披露日、假设可用时点和本次历史取件时间。每格有原金额、原单位、换算金额、显示精度、范围、币种、PDF 哈希和表头/数值页。供应商日期、金额、版本和隔离原因另存；不能推知其原始列角色。`b_selected` 指旧期间字段实际可取，`*_used_valid` 还要求通过该证券日完整因子及 183 日检查。详见[余额来源、分母与排名定义](financial_balance_scope.md)。

独立参考层的指数、股本和A股市值见[研究参考字段表](research_reference_data.md#已审核口径)。财务 Core 的46个业务字段、供方列、单位、会计范围、验证数量和允许用途见[财务字段字典](financial_fields.md)。既有研究与模型契约以各自的冻结清单为准。

现有 Core 表保持 `core-v1`；2026-10-27 增补的沪深研究候选使用 `shsz-research-v1`，实际落在 Mart candidate，不将下面第一版的 unknown 自动升级为正式金融验收。最新研究范围和结果见[沪深专题](shsz_research_dataset.md)。

本字典是新系统的最小数据契约，配合[架构说明](architecture.md)阅读。来源为 PandaData，长期数据以 Parquet 保存，DuckDB 负责查询和小型 catalog。具体物理列以新代码和运行产生的 schema 为准；下文中的业务主键和未知语义不得因物理表示不同而改变。

所有表均为候选数据，`research_ready=false`；历史分母、状态前史和全市场准确性尚未全面核实。以下第一版Core-v1不含财务、估值、因子、标签或持仓表；后续研究样本及批量候选在本文后节单列，单位映射不回写旧表。

## 通用类型与来源字段

| 字段/概念 | 类型与含义 | 规则 |
| --- | --- | --- |
| `stock_code` | STRING，六位代码加 `.SH`/`.SZ`/`.BJ` | 不使用中文名连接或筛选；后缀识别不代表已验证该交易所覆盖率 |
| 日期 | DATE，逻辑格式 `YYYY-MM-DD` | 供应商 `YYYYMMDD` 显式解析；无效值报错，不猜测 |
| `observed_at` | 带明确时区的时间戳或ISO字符串，获取时间 | 区别于业务日期；展示采用 Asia/Shanghai，不代表当时已知 |
| `source` | STRING，当前为 `pandadata` | 将来不同来源先分别保存，不静默拼接 |
| `raw_batch_id` | STRING，原始下载批次或明确派生标记 | 直接观察行指向Raw批次；候选网格缺bar行使用 `derived_candidate_grid`，经快照输入清单追溯 |
| `request_key` | STRING，稳定业务请求哈希 | 不含账号、密码、Token或认证响应 |
| 原始值哈希 | STRING，带类型的稳定内容哈希 | 与Parquet文件字节哈希分开，避免用下载时间冒充内容变化 |
| `research_ready` | 质量报告及快照元数据BOOLEAN，初版固定为false | 不是每张Core表的物理列；不因结构测试成功自动变true |
| 未知状态 | STRING `unknown` 或可空BOOLEAN的NULL | 不等于false；不强制填正常、停牌或退市 |

主键在**选定快照内**约束；不同历史快照允许保存同一业务键的修订版本，不能将所有快照一起当作当前表读取。证券代码和日期不是Raw层的去重键，Raw保留完整响应。

下表中可空类型表示可以保存未知，不表示当前质量门允许缺失所有字段。日线代码、日期、OHLC、量额和原始交易状态均要求非空；事件代码、公告日、生效日、类别及规则可用日要求非空；日历的交易所、日期和交易日标记要求非空。所有Core表的来源、批次、获取时间和实际唯一键都要求非空，分区日期也不得为空。证券上市/摘牌日期与各历史真假状态可继续保持未知。

## Raw 响应与元数据

| 内容 | 保存要求 |
| --- | --- |
| 原字段 | 保留SDK返回的字段名、原顺序；普通列作为便于查询的投影，不先挑选Core字段 |
| `__raw_payload` | 每行都保存带类型JSON，作为原始值回放依据，不仅混合类型时保存 |
| `__raw_index` | 原DataFrame索引及其类型信息；多级/复杂索引以带类型的可逆表示编码 |
| `__raw_ordinal` | 从0开始的原始行序，保存读取后可恢复的顺序 |
| `storage_layout` | `native_columns_plus_lossless_payload`保留原列投影及三个辅助字段；`lossless_json_envelope`仅保留三个辅助字段，原字段通过manifest和payload回放 |
| 业务请求 | 接口和经过白名单筛选的代码、起止日期、字段选择等；不记录认证参数 |
| 来源链 | 来源、批次、SDK版本、下载时间、行数、原始值哈希和文件SHA256 |
| 空响应 | 成功请求的零行结果，不代表不存在历史、停牌、摘牌或接口失败 |

`Raw`是SDK DataFrame层的原始响应。SDK内部过滤、缺列、dtype转换等不在本层恢复能力范围内。`payload_sha256`覆盖原行序的payload文本，不覆盖索引与列/dtype元数据；读回验收须同时核验文件及元数据。第一版支持常见接口标量与容器，不保证分类dtype的未使用类别、排序属性或RangeIndex对象类别均完全恢复。遇到无法编码的类型、非唯一/非字符串列名及 `__raw_` 保留名冲突时显式失败，不能任意 `str()` 或丢列假装成功。敏感字段名和值按照脱敏规则处理，其值不会原样保留。

## `daily_prices`：历史日线

粒度：一个来源、一个代码、一个交易日、一种价格复权口径。第一版单来源、单口径候选快照的实际唯一键为 `(stock_code, trade_date)`；未来多来源、多复权口径同表时，业务键扩为 `(source, stock_code, trade_date, price_adjustment)`，不允许用当前简化键覆盖另一口径。

| Core字段 | 类型 | PandaData字段 | 金融含义与约束 |
| --- | --- | --- | --- |
| `stock_code` | STRING | `symbol` | 带交易所后缀的证券代码 |
| `trade_date` | DATE | `date` | 行情归属交易日，不是下载日 |
| `open` | DOUBLE/NULL | `open` | 当日开盘价；不自动复权或填前值 |
| `high` | DOUBLE/NULL | `high` | 当日最高价 |
| `low` | DOUBLE/NULL | `low` | 当日最低价 |
| `close` | DOUBLE/NULL | `close` | 当日收盘价 |
| `volume_native` | DOUBLE/NULL | `volume` | 供应商原成交量数值；单位未验证时不能称为股数 |
| `amount_native` | DOUBLE/NULL | `amount` | 供应商原成交额数值；单位未验证时不能称为人民币元 |
| `volume_unit` | STRING | 独立口径证据 | 初版 `unknown`，不得凭数值大小推断手/股 |
| `amount_unit` | STRING | 独立口径证据 | 初版 `unknown`，不得直接乘100或1000 |
| `price_adjustment` | STRING | 独立口径证据 | 初版 `unknown`，不能臆定不复权/前复权/后复权 |
| `trade_status_native` | 原枚举或STRING | `trade_status` | 完整原值至少保留于Raw；未知非零枚举不能通配停牌 |
| `is_suspended` | nullable BOOLEAN | 本阶段不建立通用枚举映射 | 当前所有行保持NULL；0/1等原值仅进入分布统计，缺行不能替代此字段 |

Raw中的 `name`、`pre_close`、`limit_up`、`limit_down` 等额外字段仍然保留。文档定义 `trade_status=0` 为不停牌，已有有限样本支持1表示停牌，但新Core仍不将其升级为跨范围停牌事实。未进入本版Core契约的字段不自动用于研究；涨跌停价格存在也不等于有成交可执行性。[供应商日线及状态字段参考](https://github.com/quantskills/skill-pandadata-api/blob/main/references/api-docs.md)

同批次同键同值可以去重；同键不同值必须报冲突。负量额、非有限数、非法日期与代码、OHLC矛盾需要报错。零量及固定价可以是停牌填充线索，但不能独立证明停牌。缺失价量不填0，价格不自动前向填充。

## `security_observations`：证券基础信息观察

粒度：来源、代码、请求的历史日期、Raw批次。第一版实际唯一键为 `(stock_code, raw_batch_id)`，批次元数据限定来源及请求日期。请求历史日仅描述接口参数，**不保证返回每个字段均属于当时**。

| 语义字段 | 类型 | PandaData字段 | 使用限制 |
| --- | --- | --- | --- |
| `stock_code` | STRING | `symbol` | 连接标识 |
| `requested_asof_date` | DATE | 请求参数 `date` | 与实际获取时间分开 |
| `provider_name` | STRING/NULL | `name` | 展示用，不参与选股，也不能自动当作历史简称 |
| `listed_date` | DATE/NULL | `listed_date` | 保留来源观察；用于历史分母前需证据核实 |
| `delisted_date` | DATE/NULL | `de_listed_date` | 与最后交易日不同；未来摘牌信息不能泄漏到早期决策 |
| `provider_status` | 原枚举/NULL | `status` | 仅原始观察，不根据名称推断 |
| `historical_fields_verified` | BOOLEAN | 独立质量结论 | 本阶段为false，不能按完整历史主表使用 |

`special_type`等额外字段仍保留于Raw，不回填历史ST。已有小样本表明，历史请求可以返回后来的名称及摘牌日期。因此该数据集不能直接替代经过验证的历史证券主表；不能按当前上市名单排除已退市股票。

## `status_events`：ST及其他状态事件

粒度：一个来源、一个证券、一条可追溯事件。第一版实际唯一键为 `event_id`，当前固定来源为pandadata，哈希由代码、公告日、生效日、原始类别、名称及描述生成。来源未纳入当前哈希，未来接入其他供应商时必须扩展。不同公告、生效日或原始动作不能合并为同一事件。

| 语义字段 | 类型 | PandaData字段/证据 | 规则 |
| --- | --- | --- | --- |
| `stock_code` | STRING | `symbol` | 证券代码 |
| `event_id` | STRING | 供应商ID或稳定内容哈希 | 不用中文名称作为ID |
| `announcement_date` | DATE/NULL | `date` | 信息发布日期，不假定盘前公开 |
| `effective_date` | DATE/NULL | `change_date` | 状态变更实施日 |
| `event_type_native` | STRING/NULL | `type` | 保留原文，不按模糊包含关系清洗成正常 |
| `event_name_native` | STRING/NULL | `name` | 供应商事件证券名称，仅作观察 |
| `event_description_native` | STRING/NULL | `description` | 保留事项描述，不以字符串包含推断完整状态 |
| `available_at` | DATE/NULL | 公告日加一个自然日的规则值 | 不是核实的实际发布时间或下一交易日；公告日缺失时NULL并触发必需值检查 |

第一版不生成事件结束日或完整ST状态时间线；原接口没有明确结束证据时，不能用下次缺失推导结束。`撤销叠加*ST`等动作只涉及部分风险原因，不能直接推导全部风险解除。开始日期之前无可靠种子时，初始状态保持unknown；事件结束、停止返回或证券退市不自动补成正常。事件发布日期和实施日期的定义来自[供应商事件参考](https://github.com/quantskills/skill-pandadata-api/blob/main/references/api-docs.md)，具体PIT解释仍需公告证据。

## `calendar`：交易日历

粒度：一个来源、一个交易所、一个自然日。第一版单来源快照内实际唯一键为 `(exchange, calendar_date)`，多来源同表时必须补 `source`。

| Core字段/语义 | 类型 | PandaData字段 | 规则 |
| --- | --- | --- | --- |
| `exchange` | STRING | 仅取明确请求参数 `exchange` | 原响应同名字段仍在Raw；如其非空值与请求矛盾则拒绝标准化，不以它扩展请求范围 |
| `calendar_date` | DATE | `nature_date` | 被观察的自然日期，可包含非交易日 |
| `is_trading_day` | nullable BOOLEAN | `is_trade` | 当前按字符串0/1映射，其他值NULL并触发必需值检查 |
| 前/后交易日 | DATE/NULL | `pretrade_date`、`next_trade_date` | 原值保留于Raw；本版可不进入Core |

SH、SZ、BJ覆盖和SDK参数支持情况须分别报告。供应商返回SH日历不能自动视作已验证的沪深北全历史日历。

## `universe`：样本历史股票池状态

粒度：来源、代码、日期、规则版本。第一版单来源、同一快照规则下实际唯一键为 `(stock_code, trade_date)`；规则版本保存在快照元数据中，暂不增加物理 `policy_version` 列。物理表名为 `universe`。输入分母仅为实际行情中出现的代码集合与日期集合的笛卡尔积；完全无行情的请求证券或所有样本都无行情的日期不会自动出现，不具备全市场或完整请求分母。

| 语义字段 | 类型 | 含义与约束 |
| --- | --- | --- |
| `stock_code`、`trade_date` | STRING、DATE | 每日样本观察键 |
| `bar_present` | BOOLEAN | 该样本日期是否存在行情；false只表示未返回bar，不解释停牌 |
| `listed_asof` | nullable BOOLEAN | 第一版全部NULL，不从证券观察或当前名单倒推 |
| `is_st` | nullable BOOLEAN | 第一版全部NULL，不从简称或未完成状态机的事件推断 |
| `is_suspended` | nullable BOOLEAN | 从候选日线带入，目前全部NULL；缺bar、零量或名单缺席均不足 |
| `tradable_for_new_entry` | nullable BOOLEAN | 当前NULL；构造器将明确注入的停牌true映射为false，但不自行证明停牌 |
| `keep_existing_position` | BOOLEAN | 本阶段始终true，防止因不在新开仓股票池而静默丢失已有持仓 |
| 缺失原因（业务语义） | 当前未建物理列 | `bar_present=false`业务上为missing_unexplained，不能读成停牌；报告统一列金融未知项 |

`get_trade_list`单独不能覆盖样本停牌；本次接口复核复用名单缓存、连接新增停牌 Raw，详见[接口审计](pandadata_interface_review.md)。该审计不改变此表的观察网格构造器，也不自动补全正式股票池。名单缺席不能直接填 `listed_asof=false` 或 `is_suspended=true`。可交易不等于某策略允许买入。ST筛选、上市时长等属于明确版本的策略规则，不能把所有ST股票直接解释成市场停牌。持仓账本独立于当日新开仓股票池；证券被排除不允许持仓自动消失。`keep_existing_position=true`不是永不卖出指令，而是本阶段不实现持仓删除、退市结算或退出交易。缺bar行的 `raw_batch_id=derived_candidate_grid`、`observed_at`取输入日线获取时间最大值，由快照输入Raw清单追溯，不能视作直接接口状态。

## 接口审计新增字段：Raw 已保存，Core 尚未发布

以下为 2026-10-25 本机 SDK 1.0.4 实测增补。**当前物理 Core 表和主契约仍是 core-v1；以下候选字段不是已部署的新表**。审计登记使用 `state/interface_audit.duckdb`，不混入主 catalog。

| Raw 接口/字段 | 候选统一语义 | 单位/转换与验证状态 |
| --- | --- | --- |
| trade_list `symbol,date` | `stock_code,trade_date,in_trade_list` | 带后缀代码、严格日期；出现记 true，缺席仅为未观察到，不解释未上市；范围是请求的市场组 |
| suspended_list `symbol,date,is_suspended` | `stock_code,trade_date,is_suspended` | 实测 bool，原 true/false 直接保留；缺行 NULL；只表明供应商该日状态，未证明全部市场覆盖 |
| st_list `symbol,date,is_st` | `stock_code,trade_date,is_st` | 实测 bool，与停牌独立；摘牌日也可能 false，不能证明正常在市；不从中文名映射 |
| daily_post `open/high/low/close` | `post_open/post_high/post_low/post_close`（审计候选） | `price_variant=pandadata_post`；与普通 OHLC 分离，本事件乘因子关系局部验证，不认定通用公式 |
| daily_post `pre_close` | `pre_close_native` | 样本与普通接口相同，未随 OHLC 复权，不能作后复权收益分母 |
| daily_post `limit_up,limit_down` | `post_limit_up_native,post_limit_down_native` | 样本随比例调整，不作真实委托限价；单位不混普通价格 |
| daily_post `volume` | `post_volume_native` | 实测与普通量不同；调整机制和单位 unknown，不并入现有 `volume_native` |
| daily_post `amount` | `post_amount_native`（审计） | 样本相同但绝对单位 unknown；未来验收后可只保留普通量额，不永久复制 |
| daily_post `num_trades` | `num_trades_native` | 非空数值，定义/单位 unknown；保留 Raw，不臆造交易笔数换算 |
| daily_post `trade_status,name` | 原生状态/展示名称 | 全部枚举、历史名称版本未验证，不从它们推导正式可交易状态 |
| adj_factor `symbol,ex_date` | `stock_code,effective_date` | 事件粒度；样本 ex_date 与公司除权除息日相符，其余事件待核验 |
| adj_factor `ex_cum_factor` | `ex_cum_factor_native` | 无量纲数值；旧文档称前复权，样本实际匹配后复权价格比例；不依标签直接转换 |
| adj_factor `ex_factor` | `ex_factor_native` | 样本匹配本次比例步进，不是当日普通价直接乘数；通用定义待核验 |
| adj_factor `announcement_date` | `announcement_date_native` | 样本等于登记日，晚于真实实施公告日；不能直接作为实际披露/可用时间 |
| adj_factor `ex_end_date` | `ex_end_date_native` | 历史请求返回未来结束日期；仅审计/事后版本观察，不作为当时已知结束边界 |

后续若验收通过，可增加如下最小候选数据集；本轮不创建其物理表：

| 候选数据集 | 粒度与快照内业务键 | 用途和约束 |
| --- | --- | --- |
| `universe_observations` | 来源、市场组、股票、日期，`(source,market_group,stock_code,trade_date)` | 保留 T/S 双侧来源标志；只 union 不推断完整性，重叠报告，listed_asof 仍需独立主表证明 |
| `daily_status_observations` | 来源、股票、日期，`(source,stock_code,trade_date)` | ST/停牌分别连接、可空；每项来源批次分别追溯；缺行不填 false，不取未来最近行补过去 |
| `adjustment_observations` | 来源、股票、事件生效日及必要的事件标识 | 第一样本候选键 `(source,stock_code,effective_date)`，若同日多事件须扩事件键，不能覆盖；记录原生因子与可用时间未知 |
| `adjusted_prices`（仅必要时） | 来源、代码、日期、复权变体 | 业务键必须含 `price_variant`；优先由可信普通价格与因子按版本派生，不永久复制 OHLCV 全表 |

上述所有数据集必须记录 `raw_batch_id/observed_at` 和规则版本；修订跨批次保留、同批次键冲突拒绝。日状态/名单仍按业务年月分区，跨股票批量文件；事件较小按年份组织即可，不改造成每股每年文件。研究交易日骨架须来自已验收市场日历，不能仅用返回日期判断是否漏行。

## `shsz-research-v1`：已实现的研究候选字段

来源为显式 Raw/旧 PandaData 缓存；每行保留所用接口的 evidence_id、获取时间，完整哈希与修订版本在快照输入中。以下不是财务/估值或公司行为 PIT 主表，所有输出 `research_ready=false`。universe、dataset 的快照内键均为 `(stock_code,trade_date)`，coverage 键为 `trade_date`；来源、市场组和规则在固定快照内单一。

| 表/字段 | 类型 | 含义、口径与未知处理 |
| --- | --- | --- |
| universe `in_trade_list,in_suspended_list` | BOOLEAN | T 与 S(true) 双侧观察标志，不由 ST 构造分母 |
| universe `listed_candidate` | BOOLEAN | 候选集合成员；不等于金融验收的在市事实 |
| universe `is_suspended,is_st` | nullable BOOLEAN | 左连接明确真假，缺席 NULL；ST 不等于停牌 |
| universe `membership_overlap` | BOOLEAN | 同日在 T 与 S(true)，保留冲突并保守阻止入场 |
| universe `entry_candidate,keep_existing_position` | BOOLEAN | 状态候选；不保证交易可成交，已有持仓不能因名单缺席消失 |
| universe `identity_warning` | BOOLEAN | 已知代码回填警报，受影响行仍保存但暂停已核验入场资格；false 不证明所有身份已完整核验 |
| universe/coverage `trade_market_response,suspended_market_response` | BOOLEAN | 当日有相应市场范围响应；只有个股事实不等于全市场响应，未宣称穷尽性 |
| universe `trade_evidence_id,suspension_evidence_id,st_evidence_id` | STRING/NULL | 各侧来源分别追溯，对应 observed_at 单列；不以某侧获取时间覆盖其他侧 |
| dataset `stock_code,trade_date,decision_date` | STRING, DATE, DATE | 收盘观察日及保守下一交易日可用时点，不在当日收盘假装成交 |
| dataset `close_post` | DOUBLE/NULL | 后复权 close；只用于比例类研究，不使用后复权 pre_close |
| dataset `open_native,close_native,limit_up_native,limit_down_native` | DOUBLE/NULL | 普通接口实际返回，供后续成交约束核验；不把后复权限价代入委托 |
| dataset `volume_native,amount_native` | DOUBLE/NULL | 普通量额原值；当前绝对单位 unknown |
| dataset `volume_shares,amount_cny,units_verified` | DOUBLE/NULL, BOOLEAN | 必须有验收证据及换算因子才生成标准值；本次为 NULL/false |
| dataset `volume_ratio_5_20,amount_ratio_5_20` | DOUBLE/NULL | 已验收普通量额的5日均值/20日均值；20日窗口完整、长均值正才生成；本次保持 NULL |
| dataset `turnover_ratio` | DOUBLE/NULL | 缺历史可得流通股数和单位证据，本次预留 NULL，不臆造分母 |
| dataset `mom_5,mom_10,mom_20` | DOUBLE/NULL | P(t)/P(t-h)-1；按市场交易日，完整正价窗口，不跳缺行、不自行填价 |
| dataset `label_5,label_20` | DOUBLE/NULL | P(t+h)/P(t)-1，仅未来估值目标，禁止进入特征/历史选股分母 |
| dataset `label_end_date_h,label_available_date_h` | DATE/NULL | 目标市场交易日及保守下一交易日可用日期；训练标签须在验证边界前已实现 |
| dataset `label_status_h` | STRING | ok_valuation/right_censored/delisted_before_horizon/missing_origin_price/missing_price_window/calendar_censored；保留困难行 |
| dataset `label_exit_suspended_h` | nullable BOOLEAN | 目标日停牌，仅用于事后标签/成交可行性诊断；不能放入预测特征 |
| dataset `label_kind,executable_label_verified` | STRING, BOOLEAN | close_to_close_valuation / false，不冒充真实开盘成交收益 |
| dataset 来源与状态 | nullable字段 | 分别保留 post/plain/suspension/st 的 evidence_id/observed_at，以及 T 来源；状态和标签独立 |

字段名中的 h 为5或20。单位验收、证券身份/日历覆盖和数据修订仍需在全市场前按适用范围确认；详见[专题](shsz_research_dataset.md)。

## `shsz-bulk-pilot-v1`：月度批量候选

新数据与原Core-v1分开，来源固定pandadata、只含沪深普通A股，字段语义提升不回写旧快照。各表快照内键 `(stock_code,trade_date)`，coverage键trade_date；获取时间不是历史可得时间。所有清单/行均 `research_ready=false`，实际范围见[批量验收](bulk_stage1.md)。

| 表/字段 | 原始字段或来源 | 单位、转换及验证状态 |
| --- | --- | --- |
| daily_prices `stock_code,trade_date` | 普通symbol,date | 后缀代码、严格解析日期，不连接名称 |
| `open,high,low,close,pre_close` | 普通同名字段 | 元/股候选；本轮独立未复权OHLC一致，pre_close保持供应商原口径，不参与后复权收益分母 |
| `limit_up,limit_down` | 普通同名字段 | 普通价格约束观察，不保证可成交；未知/无效限价不能当有效约束 |
| `volume_shares,amount_cny` | 普通volume,amount | 四个独立跨年/股票样本通过，均×1；标准单位股/人民币元；证据不足或逐行异常NULL，原值在Raw |
| `units_verified,quantity_anomaly` | 单位契约及逐行均价/零量额核验 | 有界样本接受标志与行异常标志，不证明全市场可信 |
| `trade_status_native` | 普通trade_status | 保留枚举；本轮0/1与显式停牌相符，未知枚举阻止候选发布，不用非零通配停牌 |
| `raw_batch_id,observed_at` | 选定Raw批次/获取时间 | 修订按最新观察选候选，旧Raw仍保留；完整输入哈希在清单 |
| `price_adjustment` | 接口及独立样本核验 | 普通为pandadata_daily_unadjusted_candidate，不覆盖旧Core的unknown |
| adjusted_close `close_post` | get_stock_daily_post.close | 只用于比例类动量/标签；口径pandadata_post；不另存调整量额/昨收 |
| adjusted_close来源 | symbol,date,Raw批次/获取时间 | 与普通独立来源列，不能按相同键相互覆盖 |
| status_daily `is_suspended,is_st` | 显式状态接口布尔值 | 分别保留真假/NULL及各自evidence_id/observed_at，不互相替代 |
| `outside_confirmed_lifecycle` | 经证实的摘牌边界 | 002411在2023-07-12起为true；14个响应行保留，但不视作在市或可新开仓 |
| universe/coverage | 历史T、市场S(true)、样本ST、日历 | 复用shsz-research-v1双侧来源/交集/身份警报；当日市场响应不等于完整性已证实；大多数成员ST仍NULL |
| Mart dataset | 复用收益样本构造器 | mom5/10/20、label5/20、普通量额5/20均值比及标签状态/来源；不永久复制close_post、native量价或标准量额 |

Mart的decision_date、label_end_date_h、label_available_date_h、训练隔离规则沿用前一节；turnover_ratio仍NULL。标准量额或滚动窗口异常时活跃度未知；停牌/退市困难样本不删。Mart价格来源由evidence_id及所选Core/Raw连接，完整清单版本固定。

| 批量管理表 | 键及内容 |
| --- | --- |
| campaigns | campaign主键，本轮业务请求总预算30 |
| download_tasks | `(campaign,task_id)`主键，业务参数、预期键、revision、优先级、状态、attempts、Raw批次、安全类别、重试时间、质量JSON |
| api_attempts | campaign、task_id、递增attempt，开始/结束、耗时、STARTED/SAVED/ERROR/INTERRUPTED、安全类别、响应行数；在远程调用前计预算 |
| bulk_publications | publication_id主键，Core/Mart清单路径及SHA256、质量报告路径/哈希、创建时间 |
| current_bulk | tag主键，指向完整Core/Mart候选publication；失败不切换 |

这些表位于独立state/bulk_stage1.duckdb；共用Raw格式但独立登记，不迁移主catalog。Core/Mart清单保存policy、明确月文件/哈希和输入证据。schema已通过不代表金融完整性已通过；任务COMPLETED也不代表正式研究准入。

## 原Core catalog与正式研究准入

| 管理对象 | 保存内容 | 不保存内容 |
| --- | --- | --- |
| `raw_batches` | `batch_id`主键、`request_key`、`method`、`fetched_at`、`manifest_path`、`manifest_sha256` | 凭据、失败请求状态机和完整SDK异常日志 |
| `snapshots` | `snapshot_id`主键、`fingerprint`、`created_at`、`manifest_path`、`manifest_sha256`、`quality_json` | 第二份全市场行情 |
| `current_snapshot` | `tag`主键、`snapshot_id`；目前使用 `tag=candidate` | 全部快照混合查询规则 |

业务参数、原始schema及Parquet路径/哈希位于Raw manifest。Core manifest保存 `contract_version`、`files`、`quality`、`universe_policy`、`research_ready=false`及 `inputs`；`inputs`是用于本快照的Raw批次记录清单，用于追溯派生网格。快照fingerprint根据契约版本和输入批次ID列表生成；显式刷新即使值未变也生成新批次和新快照，不承诺跨批次内容去重或分区复用。

Raw路径为 `raw/pandadata/<接口>/year=YYYY/month=MM/<batch_id>/`，其中年月来自获取UTC时间。Core路径为 `core/candidate/<snapshot_id>/<表>/year=YYYY/month=MM/part.parquet`；日线/网格按 `trade_date`、证券观察按 `requested_asof_date`、事件按 `effective_date`、日历按 `calendar_date` 分区，日期为空不能发布该分区。旧快照保留供显式查询，不自动物理删除。

catalog路径和manifest文件路径必须位于配置的数据根目录内；内置候选视图引用新仓库明确清单，不扫描旧Parquet、备份、半成品或其他快照。查询入口限制单条SELECT，以只读catalog和内存视图执行，并非任意不可信SQL的文件访问沙箱。`candidate`与`research`分开；本阶段无正式发布功能，研究入口为空。结构成功但金融证据未通过时输出 `UNVERIFIED`，不能把合成测试通过或API成功表示为全市场可信。

## 容量阶段管理与计量

原Raw/Core/Mart金融字段和版本不变。独立state/bulk_capacity_202306_v1.duckdb复用任务/attempt/Raw表；expected中的context保存冻结来源发布、清单哈希与展开规则，keys/dates可为空，容量执行器在校验时按历史池展开。其他原执行器继续使用原显式预期键，不把空列表解释成全市场完整。

| 管理表/字段 | 粒度、含义及边界 |
| --- | --- |
| capacity_campaigns | campaign主键；冻结plan_hash/plan_json/created_at，本轮budget保存在同库campaigns；重启不换计划或重新计预算 |
| capacity_checks | check_id主键；逐档拆分、重复、旧Raw、市场/显式与True子集的派生对照，不代表研究准入 |
| Raw provider.network_metrics | 该fetch的安全HTTP体字节/调用数、SDK墙钟及响应类型；不含请求体、头、账号或Token；旧Raw无该字段时保持未知 |
| api_control.duckdb / network_attempts | attempt_id主键，started_at(epoch秒)、上海day、authentication/business、request_bytes、response_bytes、reserved_bytes、finished、category；认证不算业务预算，仍占网络额度 |
| network_state | name主键，next_slot和cooldown_until为epoch秒；限流冷却跨进程保留 |
| 计量单位/未知 | bytes为实际读取的解压前HTTP体；秒为客户端墙钟。不是TCP总量或核实的计费流量。超时/中断保守保留未完成预留，日界变更不重置campaign业务预算 |

状态未筛选市场响应有超出候选分母的代码/日期行；必须保持来源范围和is_st/is_suspended独立，不用False扩生命周期，不从True列表缺席生成False。见[本轮证据](bulk_capacity_results.md)。

## 将来扩展前必须另行定义

六月月执行器在独立catalog复用任务字段，另有month_plans（计划指纹/JSON）、month_edges（parent/child/ordinal，首子请求前持久化）、month_runtime（只下调maximum_batch）、month_checks（失败父、子组合、独立核验），以及month_publications/current_month候选指针。父任务quality.resolution=children时，COMPLETED仅表示全部已验收叶子的组合；失败父Raw不作为Core输入。新campaign硬预算14，0调用缓存复用不认证；旧两个campaign预算不变。

六张六月候选Core表统一stock_code/trade_date键（coverage只有trade_date），均research_ready=false。daily_prices中的volume_native/amount_native不改Raw口径，volume_shares/amount_cny采用既有1倍有限单位证据和逐行隐含均价检查，units_verification_scope明确有限范围；adjusted_close只有close_post及来源。status_daily仅对候选键连接明确真假、原始批次/观察时间、身份及已知生命周期标记；universe保留原历史证据。coverage记录每日候选/预期/实际价格/状态键数及冲突和相对覆盖率；window_status保留NULL的mom_20/label_20及缺前史/后续历史原因，不生成可用训练特征。完整缺键、分母外观察、异常、退市证据范围及每批来源见覆盖报告，不写入Git。详见[月执行器](bulk_month_executor.md)。

v2的known_later_delisted包含旧计划和哈希绑定差异报告中的已证实摘牌集合，仅供诊断；不能作为历史入场特征。outside_known_lifecycle在候选日期早于已证实上市日或不早于摘牌日时为真，并阻止发布。状态分母外分类Parquet位于reports，category按范围外、身份变更、单一已证实生命周期、UNKNOWN的次序互斥；代码数量不保证跨分类可加，证券日数量必须可加。未确认记录不填上市日期，详见[六月实际验收](june_collection_acceptance.md)。

跨月候选Mart的dataset键为stock_code/trade_date，列组见[字段表与缺失口径](cross_month_pilot.md)。mom_5/10/20与label_5/20为无量纲简单收益，采用对应市场交易日的后复权close比值；每窗同时保存有效性/完整性布尔和主因状态。features_valid要求三项动量及当前状态可用；labels_complete要求两个标签可用，二者不能用来删去原始候选行或改历史入场规则。entry_candidate基于当时T事实、非ST/非停牌和身份隔离，keep_existing_position始终保留。

feature_available_at、earliest_decision_at及label_available_at_5/20为带时区时间；label_end_date_5/20为市场交易日。source_bundle_id绑定每月Core publication/manifest/质量版本与calendar_version；原点Raw批次列便于溯源，其他窗口Raw由这些Core清单追溯。feature_time_verified、executable_label_verified、research_ready均False；label_kind=post_close_to_close_valuation。新增Mart不改旧Core字段值，也不使用未经验证的后复权volume/pre_close。

universe刷新状态时，is_st/is_suspended与对应evidence_id/observed_at一起取自本轮复用的市场月Raw；历史池原状态及其来源保存在source_is_st/source_is_suspended和source_*_evidence_id/source_*_observed_at，不把新状态值错误关联旧批次。T/S成员键和原池清单仍冻结，状态刷新不重建股票池。

- 财务与估值：报告期、首次公告日、实际可用时间、修订版本及原始单位，避免当前值回填历史。
- 复权与公司行为：原始价格、复权因子、因子可用时间、现金和股份权益处理。
- 全市场历史池：沪深上市/摘牌历史、停复牌、ST及退市整理事件、覆盖分母及来源许可；北交所不在当前范围。
- Mart新增特征/训练集：沿用有限样本的窗口、数据截止时间、训练边界、标签实现日期和交易约束，扩展前另列金融口径。

以上均未在本轮实现。供应商文档和已保存样本只用于明确字段及有限证据，不能替代全市场覆盖和口径核验。

## 跨月核验增补元数据

2026-10-31新增以下管理字段，均不作为模型特征，也不修改原始价格或候选证券日。完整实测见[五月/七月验收](may_july_collection_acceptance.md)。

| 字段/位置 | 含义与约束 |
| --- | --- |
| Core质量报告.lifecycle_addendum | 本月官方生命周期增补的path/sha256；同时绑定campaign、parent_price_plan_hash，不可覆盖原绑定；无增补为NULL或旧报告未提供 |
| 任务quality.findings中的official_post_delisting_placeholder_quarantined | WARN计数；只适用于冻结池外、官方摘牌日及以后、零量零额的普通占位行；池内/未知/非零冲突仍ERROR |
| Mart selection/质量报告.adjustment_bridge_reference | 两边界独立核验集合的不可变path/sha256，必须绑定同一Core版本、日历及全部目标代码，缺失时不能发布多月Mart |
| Mart质量报告.cross_vintage_adjustment_verification | 多月通过为PASS；旧单六月候选可保留UNVERIFIED_NO_INDEPENDENT_OVERLAP_BRIDGE，不能据此声称跨月通过 |
| Mart质量报告.bridge_target_symbols | 本次研究月全部冻结候选代码，用于验证桥接覆盖，不参与历史入场筛选 |
| 桥接任务quality.bridge | 同键覆盖、逐证券probe/Core比率、统一乘数检验及完整市场窗口跨月5/10/20日收益差；不修改Raw，不将无适用窗口的证券伪报为收益验证通过 |
| 桥接Raw.provider.bridge_plan_hash/parent_month_plan_hash | 独立核验冻结计划及所属价格计划指纹；bulk_task_id和month_campaign沿用现有追溯/预算机制 |

2026年6月的官方摘牌日修订只新增版本追溯元数据，不改变价格字段或旧文件：新计划`source.original_source`保留原候选来源；`source.lifecycle_revision`和计划`lifecycle_revision`为不可变修订报告的path/sha256；`source.expected_rule=historical_T_union_S_true_with_official_delisting_constraint_v1`说明新分母有官方日期约束。修订报告列出官方原文哈希、原/新证券日、逐键差异及旧行保留检查；`parent_price_plan`和`parent_bootstrap`连接旧版本。首次Core选择记录`superseded_unpublished_bootstrap`，追加调度事件保留旧暂停原因，不将旧失败任务改写成功。这些均为来源管理字段，禁止进入模型特征。具体差异与验收见[连续采集记录](december_mart_and_continuous_history.md)。

## 交易尝试标签V2与历史调度元数据

V2粒度仍为历史stock_code＋trade_date，旧特征、entry_candidate与label_20全部保留。下列新字段只存在独立V2候选；公式和验收见[专题](history_scheduler_and_labels_v2.md)。

| 字段 | 来源/单位/NULL及验证边界 |
| --- | --- |
| entry_trade_date_v2 / holding_end_date_v2 / planned_exit_date_v2 | 完整市场日历T+1/T+20/T+21；日历边界外为NaT，不移动至股票自身下一根行情 |
| open_to_open_quote_return_v2 | 普通日线open的退出/入场−1，无量纲；两端无正价格为NULL；未经权益/成本调整 |
| planned_open_return_candidate_v2 | 原T历史资格及两端保守报价规则通过时的报价收益；不是已核实可成交回报 |
| delayed_open_return_candidate_v2 | 在有限延迟观察内首个可用报价候选，前序未知则NULL，不跳过未知认定可退出 |
| entry_attempt_state_v2 / planned_exit_state_v2 | 可用报价、日停牌、逆向限价障碍、已知摘牌、身份冲突、证据未知；不回填特征 |
| candidate_exit_date_v2 / candidate_exit_delay_market_days_v2 / exit_resolution_v2 | 市场日延迟候选及计划/延迟/未知/删失主因；无可信候选为NULL |
| event_suspended_any_20_v2 / event_resumed_20_v2 | 持仓20市场日中明确停牌或连续已知True→False；缺状态保留NULL |
| event_st_any_20_v2 / event_new_st_20_v2 | 明确ST或连续已知False→True；缺席不补正常，原T日is_st不变 |
| event_exit_obstacle_20_v2 / event_plan_exit_obstacle_v2 | 列举的日线状态/保守限价政策范围内的障碍；不声称覆盖所有诉讼/监管/个人委托原因 |
| event_delisted_before_exit_v2 | 官方已知摘牌日落在目标前为True；未列入现有证据集合不赋False |
| actual_exit_return_v2 / terminal_valuation_return_v2 | 净现金及已验证终值/总投入−1；可信成交/完整权益与费用证据不足时NULL，二者区分已兑现和估值 |
| final_recovery_state_v2 / settlement_evidence_id_v2 | 未知或已核验退出/终值类型及证据ID；凭证须另行留Raw，函数不能认证凭证真假 |
| signal_calculated_at_v2 / entry_order_window_start_v2 / entry_auction_deadline_v2 | T日15:01及T+1的09:15/09:25假设，Asia/Shanghai；不能据此证明真实供应商到达或委托成交 |
| planned_label_available_at_v2 / delayed_label_available_at_v2 | 相应退出候选日15:01后成熟；使用全日证据，不能当作09:31已知 |
| event_label_available_at_v2 / final_return_available_at_v2 | 20日窗口收盘后或可信结算known_at；时间切分按各目标成熟时间purge |
| actual_fills_verified_v2 / opening_auction_fill_verified_v2 / opening_price_timestamp_verified_v2 | 分别核实实际成交、集合竞价及open时点；声明普通成交不自动核实集合竞价 |
| corporate_action_cashflows_verified_v2 / label_v2_source_bundle | 现金/权益完整核验标记及Core、V1版本、政策、日历和结算输入指纹；不参与特征 |
| collection_calls / collection_budget_binding | 全局请求预留身份与月campaign持久绑定；失败、崩溃保守计数，重启不归零，非金融字段 |

本轮既有真实数据没有可信成交/结算输入，actual_exit_return_v2和terminal_valuation_return_v2均NULL。合成现金流测试只验证公式与边界，不将模拟结果写成真实收益。

旧month_lifecycle_addendum_v1中的已核验事实可能没有逐条evidence_id，并使用法定披露来源文字说明作为source_verified。跨月复用时read_lifecycle_facts只适配已观察并测试的旧形态：派生evidence_id绑定原文件SHA256和事实序号，evidence_reference保存原path/sha256；不更改原文件、生命周期日期、source_verified含义或既有ID，不代替凭证真伪核验。False、字符串False、unverified或缺标记不能借该转换取得证据身份。真实复用及拒绝测试见[代表月份验收](representative_pilots_acceptance.md)。

## 单例身份派生字段

仅带已核验identity_resolution来源的新universe、daily_prices、adjusted_close、status_daily增加下列可选列；旧快照不迁移。主键仍为(stock_code,trade_date)，同时检查(security_id,trade_date)唯一。原始symbol及两个代码的响应保持在Raw，不能把派生合并解释为删除原始记录。

| 字段 | 类型与来源 | 含义及边界 |
| --- | --- | --- |
| security_id | STRING；原stock_code或单例官方身份 | 300114.SZ/302132.SZ的已验证单例（生效前及切换月）身份为SZSE:300114；其他证券仍用stock_code，不声称完成跨代码身份核验 |
| identity_source_symbols | STRING；原始代码集合以竖线连接 | 生效前v1单例为300114.SZ和302132.SZ；切换月v2按原池当日代码集合记录，切换后仅302132.SZ；其他为原stock_code。供审计，不能作特征 |
| identity_resolution_id | STRING/NULL；不可变证据文件SHA256 | 只在已验证身份行非空；绑定原始池、官方PDF、当月四份独立价格和两类状态证据，非未来收益或当时可得因子 |

stock_code保留当时有效代码，不用2025年生效后的代码回写2021/2024年的业务标识。生效前v1保留；新增切换月v2保留2025年2月前8日300114.SZ、后10日302132.SZ，同一security_id每日唯一，原26个代码日中的8个未来别名键仅从派生池吸收，Raw及原池不改。独立普通量价、后复权open/close、完整状态、官方日期及切换前收/尺度连续性缺一不可，其他证券继续报错。具体规则见[数据契约](data_contract.md)，旧范围见[恢复验收](identity_alias_recovery.md)。

## 后复权open增量Core与统一收益Mart

旧Core、V1、V2不迁移。`core/candidate/post_open_YYYYMM`仅保存增量字段表post_open，selection显式引用base_core。临时DuckDB视图`post_open_core.adjusted_prices`将其与该基础版本的close_post一对一连接；普通open、量额、涨跌停价格仍来自基础daily_prices，不从后复权行情替换。

| 字段 | 来源/类型 | 语义与边界 |
| --- | --- | --- |
| stock_code,trade_date | 基础universe | 完整保留该快照候选键，不按字段或标签完整性删行 |
| open_post | get_stock_daily_post.open，DOUBLE/NULL | Raw原值，不推算；须有限正数、同键close版本相符、日内复权区间核验通过且身份未隔离 |
| open_post_verified | BOOLEAN | 上述有界价格检查通过；不代表PIT、市场全集、实际成交或research_ready |
| open_post_status | STRING | verified_same_bar_and_close_vintage、missing_open_raw、historical_identity_conflict或post_open_conflict |
| open_post_raw_batch_id | STRING/NULL | 明确原始批次；同值重叠选稳定批次并在quality保留所有输入，不自动选最新修订 |
| close_post | 显式基础Core连接 | 旧后复权close原版本，补字段的新close只用于版本对照，冲突阻断发布 |

`mart/candidate/open_returns_YYYYMM`与旧Mart分开，每行仍为(stock_code,trade_date)，下面h为配置周期，不存在各周期独立模块。

| 字段 | 含义 |
| --- | --- |
| mom_5,mom_10,mom_20 / features_valid | 明确选择的动量版本及有效性；旧v1或有证据身份连接v2，金融公式不变，只选三列为模型特征 |
| entry_candidate / historical_entry_candidate / entry_status | T日历史T证据、ST/停牌/身份状态，不连接未来标签资格 |
| label_open_post_entry_date | T+1市场交易日 |
| label_open_post_h | open_post(T+h+1)/open_post(T+1)-1，DOUBLE/NULL |
| label_open_post_valid_h / label_open_post_status_h | 该周期有效性及一个主原因；完整日历、成员、身份/状态和跨月证据分别核验 |
| label_open_post_exit_date_h / label_open_post_available_at_h | T+h+1和保守的该日15:01成熟时点；不以个股下一根价格替代 |
| label_open_post_time_verified / executable_label_verified | 本轮均false；历史到达时间与真实可成交性不冒充已验证 |
| feature_version_id / return_source_bundle_id | 特征manifest SHA和Core增量版本、日历、horizons、政策的来源束 |
| is_st,is_suspended,identity_warning | T日审计/过滤列；不是新实验必要模型特征 |
| security_id / return_identity_evidence_id | 身份收益v2可选审计列；当日有效业务代码仍在stock_code，稳定身份及证据SHA仅用于已核验窗口连接，不能作为特征 |

主缺失原因包括calendar_right_boundary、missing_selected_month_context、delisted_by_planned_exit、historical_identity_conflict、entry_suspended、planned_exit_suspended、unknown_window_status、historical_membership_gap、missing_or_invalid_open_post、unverified_open_post、unverified_open_post_bridge。每周期quality同时保存缺失率和研究日ST/停牌、未来停牌、已证实退出前摘牌的分组分母与有效数量；这些未来分组不进入特征。真实字段/精度与样本验收见[专题](post_open_returns.md)。

身份收益v2中，security_id通常为当日stock_code；仅有官方及当月价态证据的300114.SZ/302132.SZ按SZSE:300114计算连续窗口，return_identity_evidence_id为所用月度/切换证据的SHA。完整引用保存在quality.return_identity_evidence.references，特征与标签必须一致；不将旧快照中未经核验的同名字段当成身份凭证。

市场状态差异Parquet在键集合不同时增加state_key_match（both/left_only/right_only）；is_suspended/is_st保持nullable boolean，单侧缺席保留NULL。quality.state_key_difference记录各侧缺键和未知数量；此规则仅用于冻结候选池外的诊断，候选状态仍要求完整且明确真假。

## 回测契约对照产物

新产物位于独立`models/backtest_contract_v1/run-*/`，不是Raw/Core/Mart修订，全部`research_ready=false`。共同维度为group（A/B/C）、strategy、phase、scenario；金额为人民币元，收益/比例为小数。日期均为同一上海市场日历日，模拟记录没有真实交易所委托时戳。

| 产物/字段 | 来源、含义及边界 |
| --- | --- |
| configuration.json | 完整类型化策略契约、固定分组与全部相位；不支持组合拒绝，不补隐藏默认值 |
| frozen_inputs.json | 不可变验收、每月质量报告、原始日历引用及日历摘要；不要求当前推荐台账仍指向它 |
| selections / score,rank,tie_key | 原精度冻结分数，完整池排序后取前N；哈希键只决定精确同分，未来标签不参与 |
| tie_audit / distinct_scores,top_tie_size,boundary_tie_size,boundary_tie_crosses | 每策略/信号日的精确同分统计；boundary_slots是跨边界组受次级规则决定的名额数 |
| tie_audit / near_distinct_boundary_count | 距第N分数绝对差≤1e-8但不精确相等的数量；仅诊断 |
| tie_boundary_members / uniform_expected_weight | 边界同分组内的名额数÷组大小，只作代码/板块偏向参照，不是实际仓位权重 |
| order_intents / order_units,buy_cap,cash_at_order_time,free_slots_at_order_time | 开盘撮合前固定的买入股数、最高买价、原有现金和空位；不使用当天开盘以后量价 |
| order_intents / exit_fraction,entry_units_reference | 卖出意图为退出100%经济头寸；原入场股数仅留证，未验证公司行为后的实际可卖股数 |
| orders / units,gross,fee,slippage | 沿用原经济模型；买入units为股数，卖出units为经济名义金额÷普通开盘价的诊断代理。失败订单gross=NULL、费用为0 |
| volume_diagnostics / day_volume,amount_cny,order_to_day_volume | 所选冻结Core全日股/元量额；比值使用订单或经济等效股数，非竞价参与率。缺量或无效数量时比例NULL |
| volume_diagnostics / day_volume_issue,bar_present | 区分missing_bar、missing、nonfinite、nonpositive；无行情不能当作已证明零量或停牌 |
| volume_diagnostics / exceeds_legacy_threshold,would_legacy_volume_reject,volume_decisive_given_other_checks | 超过原阈值、原量规则会拒绝、其他检查通过时量是否实际决定拒绝；三个口径不混用，重试次数不等于独立仓位数 |
| volume_diagnostics / positive_open_with_nontrading_daily_state | 正开盘报价与日级停牌/非0交易状态并存，留证而不推断真实可成交；状态实际到达时间未知 |
| holdings,nav,trade_attribution,daily_reconciliation | 依新组配置独立生成，旧账本原样保留；估值仍是后复权经济敞口，不另加分红；未知回收不是零 |
| phase_metrics / total_return,max_drawdown,costs,turnover,mean_invested_weight,mean_positions,empty_days | 完整441日各相位指标；收益分母为原初始资金，换手沿用前日净值，资金利用率为日均1−cash/equity |
| order_differences,first_divergences | A→B、B→C的订单增删/字段变化和每相位首次账本分歧；后续资金路径使收益差不具独立可加的因子贡献含义 |

详见[校正报告](backtest_contract_correction.md)；旧实验的错误区间说明和8条卖单信号元数据不回写。

## 量价特征与通用实验产物

本节仅适用于`price-volume-market-clock-v1`和独立`price_volume_experiment_v1`；原基线仍只读三动量。数值计算保持原精度，百分号与小数位仅用于报告展示。

| 字段/产物 | 来源、单位、转换及验证边界 |
| --- | --- |
| security_id,trade_date / stock_code | 月特征唯一身份日键及当日代码，原冻结Mart提供，代码切换依原身份证据 |
| realized_vol_20 | 冻结Core后复权close_post；20个连续市场日简单收益的ddof=1标准差×√252，需21价；原值为小数波动率，展示可乘100% |
| amount_ratio_5_20 | 普通行情amount_cny，单位已验人民币元；ln(mean(T−4…T)/mean(T−24…T−5))，需25日正有效量额；原值为自然对数比，不能直接加百分号称增长率 |
| realized_vol_20_status,amount_ratio_5_20_status | valid、insufficient_history、nonconsecutive_market_days、suspended_window、unknown_or_nontrading_state、unverified_amount_units、invalid_amount_window、invalid_price_or_return_window、nonfinite_calculation；按完整性→连续性→状态→数值顺序记录主原因 |
| feature_available_at | T日15:01 Asia/Shanghai的保守可得假设，历史到达时间仍未验证 |
| 月特征清单 dependencies | 公式及版本、计算源码SHA、原Mart/Core/身份/跨月证据引用、日历SHA、实际前史窗口、缺失上下文；唯一依赖摘要决定复用位置 |
| 月特征清单 rows,nonnull,missing_reasons,partition | 原候选行数、各列覆盖、主缺失原因数、输出path/SHA；只发布完整验收分区 |
| predictions_YYYY-MM.parquet | 完整验证/诊断候选的stock_code、security_id、trade_date、stage、未舍入score；来源和模型版本由父实验清单绑定，不附加未来筛选 |
| daily_metrics / labels_observed | 在阶段末前已成熟且有效的标签数；非全部真实可成交数量；缺失/未成熟另见label_missing |
| prediction_summaries / tails | Top4/10/20/50的可观测报价分位数、最差5%均值、最差值与缺失分母；证券日重叠，不作为独立交易样本 |
| sample_hashes / training_matrix_sha256 | 同行序基础候选/监督键摘要、当前模型按列名的float32训练值及标签摘要；扩展模型键相同而矩阵摘要可以不同 |
| phase_metrics,phase_year_metrics,portfolio_deltas | 每相位完整区间与分年组合指标、同相位模型差值；21相位相关，分年收益以该年首日前账户权益为分母 |
| paired_uncertainty.json | 同日期横截面指标差，21/42日连续区块抽样，各4000次；重叠标签与开发期选择限制仍存在 |
| experiment.json,comparison.json | schema、配置/哈希、父来源、特征审计、模型、日期/样本、契约、Git/代码摘要、依赖、资源、输出哈希、验收及限制；最后发布，失败目录没有成功标记 |

新增特征、模型、全池预测及详细账本仅留本地数据根，Git仅保存源码、合成测试、配置和汇总报告。

## 财务历史探索 v1

探索修复 v2 额外保留旧门控原因 `v1_guard`、当日证据根因 `new_root`、已定位的期末原页金额 `established_close`、新规则判断 `repair_guard` 和最终有效状态 `field_guard`。金额仍在 `native_value`；有正式 v3 事实时，另读 `strict_value` 及证明。开发核验表中的期初数、页码和日期只作取证，不覆盖原始金额，也不成为模型输入。开发和留出包均保存原权重、未知原因和原件哈希。[发布与字段查询](financial_repair_v2.md)

| 字段或引用 | 单位、粒度与用途 |
|---|---|
| `field_events.security_id,report_period,day,field` | 字段事件唯一键。按日期精度在北京时间次日零点起查询，`day` 按来源区分供应商日期和原件日期 |
| `native_value,supplier_versions,supplier_flags,retrieved_at` | 标准字段映射下的供方金额、当日原版本集合、供方当期标记和该集合最早实际获取时间。各行的具体获取时间和内容哈希由版本 ID 回到冻结来源 |
| `supported,balance_ok,same_day_conflict,field_guard` | 普通财报模板通过独立校准、资产恒等式、同日金额冲突及截至当日已知的字段阻断 |
| `strict_action,strict_status,strict_value,strict_proof` | v3 的公告事实和证据。保存来源类型、首次可用时间及复列确认，支持官方独立金额 |
| `factor_events.*_sources` | 必需组成项的“金额等级、报告期、字段、来源事件日”。证券身份来自该行。供应商原行和独立公告证明使用不同来源 |
| `supplier_profit,supplier_cash` | 合并净利润 TTM / 平均总资产、经营现金流 TTM / 平均总资产。十进制比率。使用供应商通道及已知问题保护 |
| `tiered_profit,tiered_cash,*_tier,*_status` | 择取通过准入的最高证据来源。因子按最弱组成项分级。不可算为 NULL 并保留具体原因 |
| `delay4_*,strict_*` | 将供应商日期推迟四个自然日的敏感性，以及在同一信号上单独读取的严格 v3 值 |
| `event_day,delayed_event_day,strict_usable_from,report_period,report_age_days` | 定位三个通道的来源事件和基础通道的报告期、期末至信号的日龄。推迟时钟与严格通道另有报告期字段 |
| `snapshot_industry,sampling_stratum` | 截止快照及冻结历史风险分组，仅供抽样和覆盖描述。历史行业生效日期未核实 |
| `package_id,arm,frame_n,draw_n,probability,weight` | 公司报告期或公司窗口的概率样本身份、方向、原层总体和抽样数、入样概率及权重。单个字段不可作为独立公司包计数 |

[字段限制、版本查询、逐月覆盖与双向核验](financial_exploration.md)

## 机器学习财务与估值 V4

`vendor_market_cap_cny` 保存供应商当日市值原数。`vendor_log_market_cap` 取正市值的自然对数。`ordinary_book_to_vendor_market_cap` 和 `parent_earnings_yield_ttm` 用同一正市值作分母，分别表示带符号普通股 BP 和归母 EP。`*_back_period`、`*_lag_days` 和 `*_age_days` 分别是回退报告期、距目标期的天数和距信号的天数。`*_with_fallback` 仅在独立的可选数据中发布。[全部字段、单位与历史回查](ml_finance_v4.md)

## 八项覆盖 V3

`direct_cap` 是供应商日市值原字段，`verified_a`、`verified_common` 分别是研究核准的 A 股普通股市值和发行人普通股估值，单位元。`verified_book` 保留普通股权益符号，`bp_positive` 延续正权益口径，`bp` 是新带符号比率。`ordinary_ttm` 为逐组成期核准的普通股利润，`parent_ttm_known` 为单独的归母口径。`loss_basis`、`cfo_basis` 是当期累计合并净利润和经营现金净额，`loss_flag` 随利润缺原值而为空，`def_cash_profit` 保存仅调整分母符号的结果。`old_*` 保存对应冻结基线。证券、报告期、状态起点与 `tick` 联结组成项账本，可查公开日、仓库来源定位和终止区间。[公式、覆盖分母和使用命令](style_coverage_v3.md)

## V7 共享财务金额

`quant_core.ml_finance_data.load_financial_inputs_month` 按月返回原证券日顺序。下列金额单位为人民币元。原始缺失保留空值，可计算的零和负值按各特征定义保留。

| 字段 | 金额与日期 |
| --- | --- |
| `parent_profit_ttm_cny` | 按当时披露和更正版本确定的整体归母近 12 个月利润，与 V7 的 EP、归母 ROE 共用。 |
| `consolidated_profit_ttm_cny`、`consolidated_profit_ytd_cny`、`operating_cashflow_ytd_cny` | 分别为合并近 12 个月净利润、主报告当年累计合并净利润、同期累计经营现金流。 |
| `revenue_ytd_cny`、`prior_revenue_ytd_cny` | 普通合并营业收入的本期、上年同季度累计。 |
| `assets_end_cny`、`assets_prior_end_cny`、`liabilities_end_cny` | 本期末总资产、上年同期期末总资产、本期末总负债。 |
| `parent_equity_end_cny`、`parent_equity_prior_end_cny`、`ordinary_book_cny` | 两个期末的整体归母权益，以及单独验证的主报告普通股账面权益。 |
| `source_market_cap_cny`、`vendor_positive_market_cap_cny` | V6 原供应商市值（含零），以及 V7 可作分母或取对数的同日正市值。混合股份公司沿用供应商口径。 |
| `report_period`、`first_disclosure`、`report_age_days`、`source_state_day`、`kind` | 主报告期、首披日、距期末自然日数、基线财务状态版本日期和报表模板。各新增组成项的独立公开日、金额、来源和有效终止日由月分区的 `component_use` 连接冻结的 `proofs` 查询。 |

通用流量和端点只在当时可用的普通合并报表范围输出。独立验收的金融行业特征可能有值，通用底稿相应字段仍会为空。模型用特征由 `load_month(month, version="v7")` 读取，受限科目和回退期按[数据契约](data_contract.md#新财务特征的取数与补证)处理。
