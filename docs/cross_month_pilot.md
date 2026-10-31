# 通用历史月执行器与六月跨月Mart试点

本文保留原开发准备阶段。后续真实五月/七月采集、全量跨月复权核验和有效20日列的验收见[实际执行记录](may_july_collection_acceptance.md)。

2026-10-31，基线51b8fb6。本轮开发、离线故障测试及既有缓存验收，新增HTTP/业务调用均0，SDK、账号、请求计量库和原六月Core不变；没有训练XGBoost，没有执行五月或七月真实下载。

## 实现范围与兼容方式

旧六月计划、台账、Parquet和june_core查询保留，旧指纹不改。通用入口通过year/month生成market_YYYYMM_vN campaign；价格阶段复用原MonthSession、TaskStore、质量检查、500/250等拆批、统一请求控制和月度内容寻址发布。通用Core使用独立目录/catalog和month_core视图，不迁移旧库，也不把多个版本混扫。

流程分两阶段：

1. 读取相应年份已有日历；没有合格缓存时先生成该年日历请求，真实运行获得完整自然日证据后才展开当月任务。T按已验证的最多3个日期/请求，S和ST按整月市场范围查询并保留明确真假。以历史T∪S(true)生成逐日候选分母，保存来源及哈希。
2. 分母冻结后生成普通/后复权价格任务、独立核验与缓存引用。预算、日历、分母或来源不能在同campaign静默改变。新增月份独立增量，同月修订使用明确的新版本计划；不提供自动选择“最新行情”或物理删除旧快照。

普通OHLC、volume、amount仍来自普通日线，后复权只保留close_post。新月状态差异调用同一互斥分类程序，复用已有官方事实；False或True都不单独证明上市。UNKNOWN保留。发现已证实的历史池遗漏会在发现阶段阻止价格流程/完整性发布；已知上市前、摘牌后候选键也阻止Core发布。服务端真实市场全集仍不作穷尽声明。

原始调用字段没有改变，Raw请求身份/格式版本不升级，避免仅重算派生层就重复采集；新Core规则用shsz-market-month-candidate-v1，新Mart用shsz-cross-month-research-v1，六月旧规则保持可回放。日历、缓存、行情结构或金融质量不符时保留证据并停止，不为成功而填值或删证券。

## 五月、七月计划及预算

2023年度365自然日日历已有缓存。五月20个市场交易日，七月21个；六月首日往前20日为05-04，末日往后20日为07-28。因此完整五月和七月足够覆盖六月的5/10/20日动量和5/20日标签所需市场日历，不需额外四月/八月交易日；IPO、停牌、退市或缺价证券仍可能没有有效窗口。

| 项目 | 2023-05 | 2023-07 |
| --- | ---: | ---: |
| 已验证交易日数量 | 20 | 21 |
| 价格初始批次上限 | 1,000 | 952 |
| 每批证券日包络 | ≤20,000 | ≤19,992 |
| 日历新增请求 | 0 | 0 |
| 已有T日期缓存 | 05-04 | 07-11、07-12 |
| 剩余T请求，最多3日期/次 | 7 | 7 |
| 市场整月S/ST请求 | 2 | 2 |
| 已有普通/后复权价格 | 各7代码、140行 | 各7代码、133行 |
| 新价格主体请求估算 | 普通6＋后复权6 | 普通6＋后复权6 |
| 独立核验请求 | 2 | 2 |
| **正常新增业务请求估算** | **23** | **23** |
| **计划总预算** | **100** | **100** |
| 故障、重试、拆批余量估算 | 77 | 77 |

价格数量以六月5,028代码的规模作假设，绝不是五月/七月已发现股票池。五月已有1日T，七月已有2日T，其余交易日名单及整月市场状态尚未采集；本轮不生成虚假的全月代码全集或证券日分母。两个计划均为DISCOVERY_PENDING，完整发现后才生成带具体股票清单/预期键的冻结价格计划。旧7代码价格也须逐键符合新月分母，才允许复用。

五月按4,800—5,400代码敏感性估算为21—23次；七月此区间为23次。若历史池显著超出假设，重新报告成本，不原地改变campaign预算。独立核验按主体各批取锚点，并额外覆盖部分ST、停牌、月内边界和已知退市代码；这不以事后退市结果筛选研究样本。

| 估算项 | 五月 | 七月 | 依据 |
| --- | ---: | ---: | --- |
| HTTP体流量 | 6,826,882字节，约6.51MiB | 7,153,276字节，约6.82MiB | 价格/状态按六月实际字节率外推，T另作假设 |
| 新Raw Parquet | 9,742,262字节 | 10,229,376字节 | 已测价格/状态形状，T按12字节/键假设 |
| 新Core Parquet | 4,391,627字节 | 4,611,208字节 | 六月Core每证券日大小外推 |
| 台账/元数据预留 | 8MiB | 8MiB | 保守假设，非量测 |
| **磁盘合计估算** | **22,522,497字节，约21.48MiB** | **23,229,192字节，约22.15MiB** | 不含旧缓存及六月Mart |

两月正常合计约46次业务请求、13.33MiB HTTP体、43.63MiB磁盘；计划总额度200次是待授权上限，不是已经消耗或当前联网许可。T响应没有原始统一HTTP量测，按32字节/证券日；请求体保守按13,000字节/次。真实压缩形状、代码数、生命周期变化和服务端行为可改变这些数字，失败及认证另计。HTTP体不等于供应商计费量；完整元数据见forecast JSON的basis。

所有调用串行，沿用120次/分钟、每日4GB HTTP体及100MB外部余量、单响应64MiB和持久冷却，低于账户300次/分钟和5GB/日。业务总预算与单次运行上限分开：本入口单次0—64，默认0。请求前持久计数，崩溃、失败、重启不退款，每任务仍最多两次尝试；容量类异常才拆分，金融质量异常不盲目重试。没有为跨月扩大已验证的2万证券日包络。

本地冻结发现计划：

- 五月：reports/market_month_plan_bc5a952c8f2033dabb6e5aeecac881addb203b0832b7087eda74307d7043db42.json。
- 七月：reports/market_month_plan_61d3219c244ffdef5a595784aae46b5e6474f227b158111a4f9cd13467fdec6a.json。

两者均已完成max_new_calls=0运行，业务累计0/100；只复用日历/既有T事实并保存新台账，不登录、不新增Raw，不生成尚未具备分母的五月/七月Core。

## Mart目标结构与金融口径

每行仍为六月历史候选stock_code＋trade_date，所有困难样本保留；五月/七月只作为窗口上下文，不能按未来是否有价格重选六月样本。

| 字段组 | 内容 |
| --- | --- |
| 主键 | stock_code、trade_date |
| 历史特征 | mom_5、mom_10、mom_20；逐窗feature_valid和momentum_status；features_valid |
| 未来标签 | label_5、label_20；逐窗label_complete/status/end_date/available_at；labels_complete |
| 历史状态 | is_st、is_suspended、identity_warning、historical_entry_candidate、entry_candidate、entry_status、keep_existing_position |
| 可用时点 | feature_available_at、earliest_decision_at、feature_time_verified=false |
| 来源 | 原点普通/后复权Raw批次、source_bundle_id、calendar_version；质量报告绑定全部Core publication/manifest/质量哈希及完整日历 |
| 边界 | label_kind、executable_label_verified=false、policy_version、research_ready=false |

收益使用同一代码的后复权close：mom_h(t)=close(t)/close(t−h)−1，label_h(t)=close(t+h)/close(t)−1。t±h按完整市场日历定位，要求h+1个有效价格及历史成员/停牌证据，不用“第h根非缺失股票bar”。不前向填价，不跨代码变更拼接，不用未经验证的后复权volume或pre_close。

本版采用保守窗口政策：窗口中出现停牌，收益列NULL并记录主因；上市前史不足、身份异常、未知状态、缺价、未选入上下文月或日历边界也保留NULL。已证实在标签终点前摘牌记delisted_before_horizon，只影响标签诊断，不改变当时特征/入场。它是估值研究标签，不是可成交收益，尚未处理真实买卖价、成本、滑点、涨跌停和退出回收价值。

入场候选只用研究日历史T事实、当日非ST/非停牌与身份警报，另列特征有效性；不使用标签完整性或后来退市结果筛选。ST/停牌/退市样本保留，keep_existing_position不因缺行或名单消失清除。模型允许列为mom_5/10/20、is_st、is_suspended；标签、事后退市信息、删失原因、来源ID和名称不属于特征白名单。

时间规则为Asia/Shanghai收盘后15:01计算可用、最早下个市场交易日09:30决策。15:01是保守研究规则，不是已核实的供应商历史到达时间；feature_time_verified=false。禁止用这些收盘因子同日收盘前成交。标签按目标日收盘后可用，training_mask要求标签已实现在验证边界之前；实际训练仍须按时间划分、purge重叠窗口、只用训练数据拟合预处理和调参。

## 本轮真实候选验收

只显式选择既有六月Core版本，保留100,160行、5,028代码：

| 列 | 非空行 |
| --- | ---: |
| mom_5 | 74,420 |
| mom_10 | 49,445 |
| mom_20 | 0 |
| label_5 | 74,420 |
| label_20 | 0 |

入场状态候选96,825行；三项特征同时有效0、两项标签同时完整0，因此ready_for_training=false。20日空值分别保留缺月、停牌、IPO、退市或身份原因，不保证补完月份后每行都能计算。未知历史窗口不等于六月原点状态未知；原Core两类状态仍完整。

Mart独立位于mart/candidate/cross_month_202306、state/cross_month_202306.duckdb，1个Parquet、1,600,247字节，所有research_ready=false。发布ID为4201328b722bff0570949820bc22bffcec6ddb9d2b97a465a1db866f4d6fa69c；再次发布复用同一ID和唯一分区，0新Parquet，SQL实查与上表一致。

原595个数据文件、六月旧Raw/Core/计划/台账、共用网络计量、配置及SDK逐哈希均不变；本轮新增Raw0、HTTP0。验收记录为reports/cross_month_preparation_acceptance_6bf2fd652dbaa71c1c92a76611bd765e715fb765a8da3c3024463e61d9a3f0dc.json。显式选择文件为reports/cross_month_selection_989db426240edeb09c4197bd71c290e26131ec377a1a637e4882c3c65bddd100.json，后续五月/七月验收后添加其确切Core版本，重建新Mart版本；旧Mart留存。

离线回归保留原189项，新增覆盖完整/缺失日历、不同年份及闰月、配置批次、发现/价格共用预算、重启、不重置、完整缓存只需独立核验、异常拆批及停止、真名单不填False、已证实池遗漏门、窗口和时间泄漏、停牌/退市/IPO/缺bar/日历边界、显式版本/哈希、Parquet幂等和DuckDB回滚。测试均为隔离合成数据，不能代替五月/七月真实响应验收。

最终全量223项（原189＋新增34）全部通过，156.301秒，全程阻断socket联网。公开CLI的计划dry-run、运行dry-run、旧六月查询和新Mart查询也通过；旧六月仍返回100,160行/5,028代码。敏感信息、私人路径、文档链接与Git差异检查通过，详细本地复核保存在reports/cross_month_local_validation_<内容哈希>.json。

| 实现文件 | 职责 |
| --- | --- |
| [market_period.py](../src/quant_core/market_period.py)、[market_cache.py](../src/quant_core/market_cache.py) | 年月/日历范围与已核验缓存引用 |
| [market_month.py](../src/quant_core/market_month.py)、[monthly_forecast.py](../src/quant_core/monthly_forecast.py) | 两阶段发现/冻结/执行、持久预算与量测/假设分开的成本估算 |
| [cross_month.py](../src/quant_core/cross_month.py)、[cross_storage.py](../src/quant_core/cross_storage.py) | 窗口、时点、删失与显式快照输入/独立Mart发布 |
| [monthly_download.py](../scripts/monthly_download.py)、[cross_month CLI](../scripts/cross_month.py) | 薄命令行入口，默认dry-run |
| [bulk_month.py](../src/quant_core/bulk_month.py)、[runner](../src/quant_core/bulk_month_runner.py)、[dataset](../src/quant_core/bulk_month_dataset.py)、[storage](../src/quant_core/bulk_month_storage.py)、[universe_review](../src/quant_core/bulk_universe_review.py) | 复用既有模块并增加通用月份分支，保留六月兼容行为 |
| [月执行测试](../tests/test_market_month.py)、[窗口测试](../tests/test_cross_month.py)、[预算测试](../tests/test_monthly_forecast.py) | 新增34项合成回归 |

README、architecture、data_contract、data_dictionary和open_issues同步。本地验收结束时尚未提交或推送，基线为51b8fb6；当时10个已跟踪文件修改和12个新增源码/测试/文档均属于本任务，未识别到其他任务未交付修改。后续按用户另行发出的Git交付指令单独审核、提交与同步；实际提交和工作区状态以Git为准，数据采集授权仍保持未开放。

## 命令与后续条件

所有位置由本地配置解析，示例变量须指向具体已保存文件，不把个人路径写进通用默认：

```powershell
conda activate pandadata
$junePlan='<data_root>/warehouse_v1/reports/june_month_plan_cf9c96866fd4d614288b7c738607a4726275f0c3a9a5246f7fcb294db49b998e.json'
$junePublication='6f88a99ac646dfd9d6997251717edd1692be7b02ff26d0bf1ce00ef8f28edefc'
python scripts/monthly_download.py plan --year 2023 --month 5 --legacy-run 20261024_205031_603873 --source-catalog state/bulk_stage1.duckdb --reference-plan $junePlan --reference-publication $junePublication --business-budget 100
# 加--write才保存计划；run默认dry-run，显式--write且上限0只复用缓存。
python scripts/monthly_download.py run --plan '<明确的发现计划文件>' --write --max-new-calls 0
# 将来发现完成后才有带具体股票列表的price-plan；结构/金融门通过才发布。
python scripts/monthly_download.py build --price-plan '<明确的价格计划文件>'
python scripts/monthly_download.py query --price-plan '<明确的价格计划文件>' --publication-id '<已发布ID>' --sql 'SELECT * FROM month_core.coverage'
python scripts/cross_month.py build --selection '<明确的选择JSON>'
python scripts/cross_month.py query --period 2023-06 --publication-id 4201328b722bff0570949820bc22bffcec6ddb9d2b97a465a1db866f4d6fa69c --sql 'SELECT count(*) n,count(mom_20) mom20,count(label_20) label20 FROM cross_mart.dataset'
```

下一轮真实采集仍需明确五月/七月范围、各月预算和传输授权，执行时使用authorize-new-requests及正的单次上限；本轮不沿用六月HTTP许可。方案可进一步用于2021—2026逐月受控计划，尚不等于全历史金融验收：须逐月发现和质量通过、处理新身份/生命周期证据与真实遗漏、覆盖跨年交易窗口、明确同月修订选版、核实后复权跨批/跨版本一致性和历史可得时间、账户计费及安全传输、再完成时间切分与交易可实现性。未重新审计六月10,054条UNKNOWN，不把它们推断为上市股票。
