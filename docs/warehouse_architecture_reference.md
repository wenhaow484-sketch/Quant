> 本页保存历史方案与实现依据。现行实现见 [系统架构](architecture.md)。

# 历次数据仓库、研究与验收实现详解

逐股归因从两个已冻结账户的持仓、订单、净值和报价分区生成独立发布清单。五因子生产器先保存真实回执，再用已核验的披露版本计算 BP 和归母 EP。模拟账户登记和未来评分分别排他写入，工作台只读结果。[逐股查询](security_attribution.md) · [前瞻采集和登记](forward_selection.md)

`style_characteristics_v1` 通过既有 CSMAR 科目版本接口及 PandaData 原价／股本参照构建财务事件分片，再生成每月原值、日截面暴露和模型输入。财务面板与训练 Mart 各自保留原行序；读取按明确的证券日键与发布 SHA 连接。公告原件、请求回执、诊断、账户复核和全量质量门通过独立清单查询，工作台只读。[三层发布与命令](style_characteristics.md)

财报采集复用 `reference_data.collect`、受控供应商、请求台账、写锁及主 Raw catalog。独立的 `financial_reports_v1` Core 按报告期窗口保存标准列和行级来源，`financial_factors_v1` Mart 按稳定身份与信息可用事件保存因子。DuckDB 只读显式发布分区，信号查询左连冻结证券日。公告核对、标准化、历史查询和报价诊断见[财报仓库](financial_warehouse.md)。

本阶段重新建立 PandaData → Raw Parquet → Core Parquet → DuckDB 查询与质量报告的最小链路。旧 QMT/PTrade 代码不作为运行依赖；旧测试库和指定旧 QMT Parquet 已在备份、恢复验证及依赖核查后按授权清理，其他原始记录及历史审计保留在本地，见[清理报告](cleanup_report.md)。第一版使用独立 `warehouse_v1/catalog.duckdb`，不读取兼容位置的空 `db/quant.duckdb`，也不递归扫描旧 Parquet 目录；后续审计/批量catalog在同一warehouse的state下隔离。本阶段不进行全市场行情下载。

本文保留第一版契约及后续扩展记录。实际范围以各阶段验收报告为准，不能从设计推断已完成采集。当前已具备冻结价格预测和日线报价模拟回测；财务、估值、公司行为的正式Core和真实成交仍未验收。最新量价实验模块见文末，历史阶段的“尚未实现”仅描述当时状态。

2026-10-27 批量第一阶段在保留第一版入口的基础上，新增七股普通价格、后复权close、逐日状态及六月历史候选池的月度Core/Mart。以下旧Core-v1章节仍描述原五表；新范围和实测见[批量记录](bulk_stage1.md)，不能把原Core的未知字段自动视作已经升级。

## 目录与职责

CSMAR 手工导出复用配置数据根下的 `raw/csmar`。各 CSV 分片按来源内容和解码版本写入独立宽表 Parquet，DuckDB 在有界查询中连接所需列。字段目录及真实核验收据引用这些分片，按时点读取另绑定用途、决策时钟和依赖版本。注册表可读取冻结指标的定义，模型入口继续使用自己的特征集合。[财务指标库的数据流和发布引用](csmar_indicator_library.md)

配置统一由 `quant_core.config.load_settings()` 读取。`data_root` 的本机实际值只保存在被忽略的本地配置或环境变量中；代码和可提交文档使用下列逻辑路径。

```text
项目目录/
  src/quant_core/
    config.py       配置、根目录与路径边界
    provider.py     PandaData认证与有限接口调用
    interface_probe.py 固定接口审计计划、候选集合及口径比较
    research_sample.py 五项固定采集请求与缓存恢复
    research_cache.py 只读缓存、显式旧PandaData证据和离线样本编排
    research_dataset.py 沪深集合、交易日收益、时间边界和Top4估值辅助
    research_storage.py 候选月分区复用、不可变清单与显式DuckDB查询
    bulk_tasks.py   历史分母月任务、持久预算和OS锁
    bulk_provider.py / bulk_runner.py 有限采集、任务恢复和Raw复用
    bulk_quality.py / bulk_dataset.py 请求质量门、标准化和整月计划
    bulk_storage.py Core/Mart候选原子发布及查询
    codec.py        原始DataFrame保存、读取、稳定值哈希
    normalize.py    字段映射与未知口径表达
    lake.py         Parquet快照和DuckDB catalog
    quality.py      结构及金融语义检查
    pipeline.py     请求计划、恢复和流程编排
  scripts/          薄CLI入口
  ui/               本地工作台页面、只读查询与个人研究状态
  config/           无凭据模板；local.toml不纳管
  tests/            临时数据与合成/Mock测试
  docs/             架构、字典、运行与验收说明
  archive/          被忽略的旧代码和本机记录

data_root/
  warehouse_v1/
    raw/            不可变的PandaData响应及来源元数据
    core/           不可变的标准化候选快照
    mart/candidate/ 有限动量、估值标签和研究样本；无训练模型
    state/          单写入进程锁
    reports/        本地运行记录及质量统计
    catalog.duckdb  请求、快照及当前指针；不重复存储行情
```

接口复核复用现有 Raw 编码和存储，只新增独立 `warehouse_v1/state/interface_audit.duckdb` 登记审计批次，共用写入锁；不建第二套行情仓库，不改主 catalog、候选快照或 `research.*`。主采样只处理既有四接口，拒绝新增 Raw 方法误入 Core。详情及未来状态/因子候选见[复核记录](pandadata_interface_review.md)及[字典](data_dictionary.md)。

旧数据保持原位，通过**新系统只读取新 manifest 显式列出的文件**实现隔离。备份是否可恢复、可删除对象清单和旧文件去向须以本地安全整理报告为准；代码归档不等于数据库备份。运行输出和备份均不进入 Git。

## 本地交互式研究工作台

`ui/` 的五个页面共用顶部导航。研究实验页显式提交经校验的配置，本地独立 Python 进程读取冻结输入并发布模型、预测和账户。个人工作区 SQLite 在 `lab_studies` 保存实验，`lab_memberships` 记录每条运行的唯一归属，`lab_views` 按页面、实验、训练版本和账户保存界面状态。复制来源由原运行的 `parent` 保留。旧记录首轮按复制链归组，迁移先备份并核验 SQLite。模型按预测版本去重，账户定位到单次运行及其参数组合，资料和账本仍按原清单与内容哈希读取。[工作台设计](workbench.md) · [研究实验](research_lab.md)

`workbench_factors` 提供质量时间轴和公式卡片共用的因子目录。`workbench_quality` 独立生成日、月聚合并与冻结版本对账。`src/quant_core/workbench/reports.py` 按已选账户、相位及基准读取发布成果，逐日核对净值、现金、持仓与成交。

## 三层数据与五个 Core 数据集

| 层/数据集 | 粒度或主键 | 本阶段用途 |
| --- | --- | --- |
| Raw 响应 | 请求键、下载批次、原始行序 | 保留SDK返回字段、原值、索引和来源；可以重新解释 |
| `security_observations` | 代码、原始批次 | 同一批次只有一个请求历史日；不冒充历史主表 |
| `daily_prices` | 代码、交易日 | 当前单一来源、单一未知复权口径的快照内唯一 |
| `status_events` | 稳定事件标识 | 当前固定来源，哈希包含代码和事件内容；保留未知动作 |
| `calendar` | 交易所、自然日 | 当前单一来源快照；标明交易所和验证范围 |
| `universe` | 代码、日期 | 规则版本由快照保存；不冒充全A股分母 |
| Mart | 未来按因子、特征、标签或策略定义 | 预留；不生成虚假训练数据 |

详细列定义、映射和业务键见[数据字典](data_dictionary.md)。上述是第一版单来源、单口径快照的实际唯一键；未来多来源或多复权价格同表时，必须把 `source`、`price_adjustment` 等纳入键，不能直接拼接。Parquet 文件自身不提供本项目业务主键约束，必须由标准化、质量检查和快照查询共同保证。

## 沪深研究候选扩展

2026-10-27 新增 `mart/candidate/sh_sz/objects/{table}/year=YYYY/month=MM/{content_hash}.parquet` 和 `snapshots/{fingerprint}.json`；表为 universe、coverage、dataset。主 Core 五表及其 catalog 不变；新入口不会把全部审计批次直接交给旧 normalize。DuckDB 在内存中创建 `sample.*` 视图，只读取选定清单及通过哈希核验的分区，不重复存一份行情表。

月分区内容不变即复用，发生修订只写受影响分区并生成新清单。研究指纹包含规则版本、输入来源哈希与输出分区，旧快照可继续读取；没有隐式清理、覆盖或自动研究准入。此复用已在候选入口实现，旧 `Lake.publish` 的整体 Core 快照机制尚未替换，不能宣称全市场调度已完成。

原始普通 OHLCV 与后复权仍在 Raw；研究候选只投影所需 close、普通量额/约束与派生特征，不复制两套全部 OHLCV。起止来自任务计划和日历，不是数据库可追溯历史的固定下限。全市场增量按月只加载相关片段，动量和标签修订考虑前后20个交易日的跨月依赖；不能直接以“一个月文件变了”截断计算窗口。详细语义、边界和未实现成交回测见[专题](shsz_research_dataset.md)。

## 批量第一阶段扩展

`state/bulk_stage1.duckdb` 独立管理campaign预算、任务PENDING/RUNNING/COMPLETED/FAILED/RETRY、API尝试、Raw批次和Core/Mart发布指针，不复制行情为数据库实体表。请求前持久计数，重启不重置；只有完整且重新验哈希/预期键通过的任务完成。价格任务等待市场T与不限制代码的市场S发现均完成，避免漏掉全月停牌证券。

新Core在 `core/bulk_candidate/pilot_202306`，表为daily_prices、adjusted_close、status_daily、universe、coverage；新Mart在 `mart/candidate/bulk_202306`，只保存dataset的派生特征、标签、状态及来源。后复权Core只留close，量额只由普通日线标准化；未通过单位或逐行一致性核验则标准量额NULL。两层均复用通用月度内容对象/manifest，不扫描所有版本或旧目录。

采集/发布以崩溃可释放的独占OS锁串行化；该锁内的独立批量输出不另依赖会遗留的排他标记文件。先完成新文件和读回，再在一个事务中登记Core/Mart清单、质量报告哈希、切换 `pilot_core.*、pilot_mart.dataset` 视图和当前候选指针；失败回滚，旧版本仍可指定publication_id读取。主catalog及原研究准入不改变。

2026-10-28[独立复核](bulk_api_review.md)补齐既有契约的校验和恢复：bulk要求SH日历及5—7月完整自然日覆盖，业务日期统一后查冲突，完成门对齐下游字段/状态约束；连续中断也受单任务两次尝试上限约束，先验收已存Raw。共用JSON写入器先完成同目录临时文件再排他发布，清单中断不占据最终路径。没有字段/单位/收益公式或金融准入语义变化，原请求和输出版本保持不变。

历史任务生成器可接受任意起止月，真正执行器仍限定本轮七股/日期/接口和30次总预算。全市场月计划、2021—2026流式处理、近期修订回查、前后20日跨月依赖及日更调度的范围见[实施记录](bulk_stage1.md)和[下载方案](bulk_download_plan.md)，未实现的部分不作为现有能力宣传。

## 容量与共用请求控制

2026-10-28[容量阶段](bulk_capacity_results.md)复用TaskStore/Raw，新增独立state/bulk_capacity_202306_v1.duckdb，campaign与30次预算固定，输入发布/样本/业务参数冻结；实际28次请求，旧台账不迁移。bulk_capacity及runner实现逐档拆分/重复、按预期键验证、容量类异常拆小和限流/日限额延期恢复；预期按来源引用运行时展开，避免台账重复存大键列表。容量试验不调用Core/Mart发布，剩余全市场只保存不可执行优化计划。

provider 的入口通过同一数据仓库的 `api_control.duckdb` 和操作系统文件锁协调请求。A 股分钟、日线的频率、冷却和日流量各自计算；两模块以实收响应正文和未结响应预留估算用量。认证与其他尚未核对额度的接口沿用 240 次/分钟、4 GB/日和原有保守估算。账本保存字节数与请求编号，凭编号可与单独保存的来源回执对照。其他客户端或数据根的用量需另行与账号后台核对。[分模块计量](minute_bars.md#额度与对账)

2026-11-01起采用AGENTS.md的项目长期采集权限，取消30/64次单次、100次月度和7000次全局等默认累计次数门槛。TaskStore/CollectionBudget仍在请求前持久记录尝试，保留原预算字段、campaign绑定、失败和恢复历史，不改冻结计划或清零。历史budget及execution_authorized字段不再充当逐次许可，运行用量报告列budget_enforced=false；独立运行可显式设置max_new_calls，None为无限次数、0为仅缓存。恢复仅释放已退休次数/授权门槛造成的暂停并记事件，不释放质量、身份或供应商限流暂停，不重置任务尝试次数。同一已绑定campaign仍需原调度上下文维护全局统计，不能绕开台账。

普通/后复权仍各自保留Raw字段与口径，状态显式真假不推断生命周期；现有版本、月分区和正式准入均不改变。通用月任务生成器可按显式已核验日历和2万证券日包络调整代码批，23天月份取869只；旧入口拒绝不支持的紧凑预期上下文。旧run仍限七股，新capacity只允许1000代表样本、一次市场日和已列状态验证，配置参数不会自动打开全市场执行。

## Raw 保真与认证安全

六月整月扩展见[月执行器](bulk_month_executor.md)及[实际采集验收](june_collection_acceptance.md)：复用容量执行器的单请求恢复路径，v1保留14次冻结版本；v2由父计划哈希、原候选池及差异审查报告派生，独立june_market_202306_v2任务/发布catalog和100次业务总预算，单次运行另限额。跨campaign只登记四批已验收Raw引用；month_edges在子请求前保存拆批关系，构建只选择通过的有效叶子。完整性/金融质量/独立核验及生命周期门通过后，以既有月度内容对象写独立v2六月候选Core，并事务切换该catalog中的june_core视图和发布指针。旧根和旧catalog保留；没有全历史调度、Mart或research_ready升级。

2026-10-31通用扩展见[跨月试点](cross_month_pilot.md)：market_period/cache/month负责年月、显式缓存、发现与分母冻结；发现和原MonthSession价格阶段共用同一TaskStore总预算，单次额度扣除发现阶段实际调用。通用Core继续使用原六张月表和内容寻址Parquet，以market_YYYYMM_vN隔离catalog/根、month_core查询，旧六月计划与june_core接口兼容。cross_month做纯计算，cross_storage验证明确的Core publication/文件哈希和日历，再发布独立Mart/cross_mart；只重建指定研究月，旧输入/输出版本保留。没有全历史自动调度或模型训练。

每次响应使用新批次目录；保存下载时间、来源、接口、经过白名单筛选的业务请求参数、SDK版本、原始字段顺序和类型、行数、原始值哈希以及文件哈希。批次号和获取时间只描述此次观察，不能冒充历史公开可用时间。

普通列优先保持供应商原字段名，作为便于查询的原值投影。**每一行都附加** `__raw_payload` 带类型JSON，作为SDK值回放依据；它不是只在混合类型失败时才生成。`__raw_index`、`__raw_ordinal` 分别保存索引值和行序，元数据保存原列顺序、dtype说明和索引名称。原列不能可靠直写Parquet时，`lossless_json_envelope`布局仅保存这三个 `__raw_` 字段；原列名、dtype和完整值通过manifest与payload回放，不能让查询投影替代原值回放。

`payload_sha256`只覆盖按原行序拼接的payload文本，不单独覆盖索引、列名或dtype元数据；完整性检查还须核对Parquet文件及元数据。第一版面向接口常见标量、空值、日期、字节、列表、元组和字典，不承诺任意Pandas扩展dtype、分类顺序或索引对象类别均完全复原。未支持的值类型、重复或非字符串列名、与 `__raw_` 保留字段冲突均应显式失败，不能静默丢字段。空响应保存成功记录及schema，不作为下载失败或退市证明。

Raw 的“原始”边界是 SDK 返回的 DataFrame，不是供应商 HTTP 原报文；SDK 可能已经过滤数据。保留原字段不意味着保留认证响应：账号、密码、Token、认证头、SDK日志和异常原文禁止进入数据、元数据和报告。凭据只从环境变量或被忽略的本地配置读取，不作为命令行参数。

新适配器只接受经审阅的SDK1.0.4，不改安装文件或持久化认证，遇已有SDK缓存/会话仍停止。项目长期允许固定官方网关HTTP；选择HTTPS时仍验证证书，禁止verify=False或错误后暗中回退。两种传输均拒绝非官方域名、异常端口、嵌入凭据及所有重定向。SDK冗余Basic头被过滤，登录用账号/密码摘要，业务用Token，均不落盘或打印。旧两股、七股和容量入口保留各自业务参数范围；通用月执行器只执行明确冻结计划，不因取消次数门槛而放宽金融契约或候选池。

## 分区、快照与查询

Raw 按供应商、接口、下载UTC年月和批次组织。Core五个数据集均按各自业务日期的年月分区：日线和候选网格用 `trade_date`，证券观察用 `requested_asof_date`，事件用 `effective_date`，日历用 `calendar_date`。一个分区包含同月多只股票，避免每只股票每年一个文件；当前每表每月一个 `part.parquet`。起始日期来自请求计划，不写死在表定义、标准化函数或目录枚举中。

```text
raw/pandadata/<接口>/year=YYYY/month=MM/<批次>/response.parquet
raw/pandadata/<接口>/year=YYYY/month=MM/<批次>/manifest.json
core/candidate/<快照>/<数据集>/year=YYYY/month=MM/part.parquet
core/candidate/<快照>/manifest.json
state/writer.lock                 仅运行持锁期间存在
reports/run_<运行ID>.json
```

快照从当前catalog中**每个请求键最近一次成功的Raw批次**合成，包括此前已经登记的成功请求，不仅是本次刚下载的部分；范围仍限于本地已授权样本，不能解释成全市场完整数据库。每次需要新快照时重写该集合的完整Core文件，旧快照保留，未实现跨快照复用未变分区。查询只选一个快照，不能将所有快照 `UNION ALL`。本阶段没有分布式调度、自动物理清理或正式研究发布功能。

DuckDB catalog 只保存 `raw_batches`、`snapshots` 和 `current_snapshot` 三张小型管理表，以及 `candidate`、`research` 视图定义。批次记录指向Raw manifest，快照记录指向Core manifest，`current_snapshot`的 `candidate` 行指向当前候选快照。快照manifest的 `inputs` 保存输入Raw批次记录，包括批次ID、请求键、接口、获取时间、Raw manifest路径及哈希，可追溯派生候选网格。

候选视图使用 manifest 中经过校验的**明确文件列表**，不会用覆盖整个 `data_root` 的通配符。DuckDB 可直接读取Parquet，无需把相同行情再导入DuckDB表；视图本身只保存查询定义。[DuckDB Parquet 文档](https://duckdb.org/docs/2.0/data/parquet/overview)、[DuckDB 视图文档](https://duckdb.org/docs/2.0/sql/statements/create_view)

`query()`只读打开catalog，校验所选manifest和Core文件哈希，然后在内存连接中重建候选/研究视图；支持显式选择旧 `snapshot_id`。SQL入口只接受一条SELECT，不执行建表、删除、COPY或多语句命令。该入口不是任意不可信SQL的文件访问沙箱；调用方应使用受审阅的查询，不能把SELECT语法限制解释为禁止所有外部文件读取。

本轮全部真实样本属于 `candidate`，`research_ready=false`。`research` 查询入口保持空集；切换当前候选快照不等于批准进入正式研究层。

## 幂等、断点恢复与历史修订

1. 请求键由来源、接口、按JSON键序稳定编码的业务参数和契约版本生成，不含认证信息。成功登记的请求再次运行时先校验本地Raw文件及manifest哈希，再复用结果，不重新下载；已登记文件损坏会停止，不静默改写或覆盖。
2. 请求成功后立即写不可变Raw和元数据，再登记 `raw_batches`。网络失败不会抹去其他成功请求，恢复只补未完成部分。失败类别保存在运行报告，不另建请求状态机。崩溃后未登记的孤立文件不会被扫描、自动恢复或删除；后续从未完成请求重新下载为新批次。
3. 同业务键、同值的记录只保留一条。相同批次中同键不同值属于冲突，不能任意选第一行或最后一行。Raw 仍完整保留，冲突阻止标准化结果进入可研究快照。
4. `refresh` 必须显式请求；它生成新Raw批次，即使业务值与上次相同也保留新的观察记录。合成Core时相同业务键按获取时间及批次号选择最新批次；旧Raw和旧快照仍保留，没有自动差异审计或物理清理。
5. 流程先完成标准化与质量门，再写新Parquet并读回核对行数与文件哈希，以catalog事务登记快照、更新候选/研究视图并切换当前指针。随后查询核对候选行数及研究入口全0。结构失败不发布新候选；未登记半成品不进入当前manifest。
6. 快照fingerprint目前由契约版本和选中Raw批次ID列表生成，不是直接用原始值哈希判断内容相同。常规重复运行复用同一批次和当前快照；显式refresh产生新批次和新fingerprint，因此会新建快照。请求完成与候选发布分别记录，均不能代表金融质量通过。
7. 修改标准化金融口径、字段契约或质量发布规则时必须同步提升 `lake.CONTRACT_VERSION`，避免新规则复用旧 Core。同一版本的纯路径/读回校验加固不改变业务内容。当前版本号也参与请求键，升级会触发新请求；批量阶段应将 Raw 请求身份与 Core 规则版本分离，避免只重算 Core 也必须下载。

状态事件当前使用内容生成标识；更正内容可能变成新事件，不能自动识别为对原事件的修订或撤回。批量建设前需取得稳定供应商事件键，或制定审阅后的事件更正/撤回匹配规则；本版不把这些事件自动转换成可信状态区间。

日增量未来采用“小范围重叠回查 + 显式修订快照”，不能只从最大交易日往后追加。全量校验、修订频率与保留期限须在授权批量下载前确定。并发写入初版只允许一个运行进程，避免同时改 catalog 和当前指针。

## 历史时点与股票池约束

`stock_code` 使用带交易所后缀的内部标识，中文名称仅展示。供应商当前证券名单不能倒推历史全市场；历史池需要当时上市、摘牌、停复牌和风险警示证据。

现有小样本审计已经发现：历史 `get_stock_detail` 请求仍可能返回后来的名称和摘牌信息；`get_trade_list` 会遗漏仍在市但停牌的股票。前者本阶段只进入 `security_observations`。后者的研究结论保留，但新适配器本轮只支持日线、基本信息、特殊状态事件和日历四个接口，**不重新调用或实现名单接口**，也不自动完成名单交叉审计。[供应商接口参考](https://github.com/quantskills/skill-pandadata-api/blob/main/references/api-docs.md)定义接口和字段，既有实测限制来自项目本地审计；不能把文档示例当作全面验证。

以下状态必须独立表达：

- 在市、ST/退市风险警示、其他风险警示、停牌、退市整理期、摘牌不互相替代。
- `unknown` 或 SQL `NULL` 表示证据不足，不等于否。事件前没有种子状态或完整前史时，不默认正常。
- 公告日、生效日和研究决策时可用时间分别保存。第一版 `available_at` 是公告日加**一个自然日**的DATE规则值，避免当日盘前可得假设；它不是已验证的真实发布时间，也不是经交易所日历推导的下个开市日。该规则不修复供应商事件遗漏或公告日期错误。
- 部分撤销、叠加、描述不明或未知枚举不能统一转换 `NORMAL`。
- 缺少行情的业务含义是 `missing_unexplained`；当前物理表只记录 `bar_present=false`，不另外生成原因列。零成交、固定价格或不在供应商名单中均不能单独证明停牌。
- 停牌股票不能新开仓。股票从当日可交易池移出时，已有持仓仍必须保留并单独处理估值、恢复交易与退市退出；本阶段尚未实现持仓和回测系统。

`daily_prices.is_suspended` 当前全部保留NULL，0/1原值仅作分布统计，不外推为统一停牌事实。`universe`由**实际返回行情的证券代码集合 × 实际返回行情的日期集合**生成；没有任何bar的请求证券、所有样本同时缺失的日期不会自动出现。因此它不能检查完整请求分母或完整交易日缺口。`listed_asof`、`is_st`、`tradable_for_new_entry`保留NULL；如将来注入经过验证的明确停牌状态，新开仓应为false。缺bar格子的 `raw_batch_id=derived_candidate_grid` 是派生标记，其来源由快照的输入Raw清单追溯，不是一个API下载批次。

## 质量门与本阶段验收

| 门槛 | 检查内容 | 通过含义 |
| --- | --- | --- |
| 保存/可追溯 | Raw读回、行序/索引/原值哈希、manifest、来源参数 | 文件可以复现此次SDK结果 |
| 已实现结构检查 | 必需列及值、代码后缀、日线/日历请求日期边界、有效/零时日期、布尔类型、空/冲突键、非有限数、负量额、正价格及OHLC关系、上市/摘牌顺序 | 无FAIL时允许建立候选快照；不代表金融准入 |
| 已实现约束检查 | 事件规则可用日不早于公告次日、日历交易所枚举、不得丢持仓、明确停牌不得新开仓 | 仅验证代码约束，尚未自动与公告或另一行情源对账 |
| 待补金融证据 | 单位、复权、停牌填充、历史名称污染、公告基准、名单矛盾、完整请求日期与代码分母 | 当前统一列为未知，不自动声明通过 |
| 待补研究准入 | 沪深北历史分母、完整状态前史、独立行情对账、公司行为和可用时间 | 需要另行验收后才可批准特定范围进入正式研究集 |

Core质量报告使用 `structural_pass`、`structural_findings`、`financial_unknowns` 和 `research_ready` 分别表达结构结果和证据边界：有结构问题时 `overall=FAIL`，否则 `overall=UNVERIFIED`，`research_ready`始终false。网络、存储或执行错误由运行报告另行记录。结构通过不提升金融准入状态，正式研究视图为空。

小样本计划覆盖普通上市、历史 ST 和已退市股票；具体是否在线取得响应需查运行报告。合成测试应验证缺行不当停牌、未来基本信息不成为已知历史事实、重复/冲突、失败恢复及重复运行。自动检查尚不等于从公告完整识别了ST、停牌或摘牌的历史事实。离线合成测试、保存响应重放和真实API执行分别报告，未验证范围不得外推。

下一阶段应先补证券历史主表、交易所日历、量额及复权证据，再估算分月分批下载成本、供应商许可和配额，确定失败恢复、修订回查及审计比例。财务与估值表应另外设计报告期、公告时间、修订版本和可用时间，不在本轮用当前值回填历史。

通用月执行器实际五月/七月验收及六月跨月Mart见[执行记录](may_july_collection_acceptance.md)。新增cross_bridge沿用现有月台账、TaskStore、单请求Raw和统一网络控制，将两月独立post-close重叠证据绑定具体Core；cross_storage在多月构建和发布前核验证据。month_lifecycle只保存不可覆盖的官方增补及池外摘牌占位隔离，不改旧计划、分母或Raw。Core/Mart仍按显式清单查询；专属候选catalog更新前先备份验证，旧发布保留。

历史调度层由history_plan/history_runner及collection_budget组成，独立history_*.duckdb只保存任务、明确版本和额度；现有月TaskStore在认证前预检、业务请求前同时保留全局额度。持久绑定阻止月CLI绕过预算，失败不退款。history_bridge复用已验证独立Raw，按缺键扩展完整两月并集，跨年日历及所有跨过的版本边界必须核验。旧Raw/Core结构不迁移。

labels_v2仅在已有Core/V1锚点上生成独立`mart/candidate/labels_v2_YYYYMM`，使用明确selection临时挂载DuckDB的labels_v2.dataset，不替换V1 catalog。报价、保守成交障碍、最终实际回收分层表达；未知和困难行保留。实现、依赖与数据准入见[专题](history_scheduler_and_labels_v2.md)。

identity_alias只处理已有官方公告及逐月独立量价/状态证据的300114.SZ/302132.SZ单例。生效前v1保留；新增切换月v2在同一验证路径中检查两代码重叠价态及切换前收/复权尺度，派生池保留生效前旧代码、生效后新代码，同一security_id每日唯一。显式resolution同时绑定旧价格计划、原池、官方PDF、四份独立价格Raw和原状态Raw；读取时重新校验，不以pass标志代替证据。market_month写新派生池/差异审查/价格计划，history_runner.resume在同一暂停月任务中绑定该证据，复用旧campaign和统计。未冻结价格计划才允许首次绑定，已发布版本须另走显式修订。旧计划、Raw和快照不改；没有证据的月份或其他身份问题继续阻断，见[生效前恢复](identity_alias_recovery.md)及[切换月与跨年验收](history_boundary_collection.md)。

post_open_core在明确基础Core上追加一张open字段表，以新selection引用旧文件；不重建Parquet/DuckDB或切换旧视图。独立跨月open/close证据绑定两个增量版本和日历，只对实际核验的代码生效。open_returns用单一参数化市场时钟计算所有h；open_returns_storage复用明确动量版本并保存独立候选Mart。V1/V2维持历史复现兼容，不再扩展延迟/终值预测；交易处置仍属回测职责。

新历史月可在首次冻结前显式--post-open，把open+close字段契约持久化到原月任务；中断后自动沿用，不能原地替换旧冻结字段计划。主体和独立核验均检查open，history_bridge在新字段配置下也一次取得open/close，避免再下载同一跨月窗口。旧70个月/209任务及其哈希、预算不改，新研究周期/字段补采依赖放不可变companion计划，按最大h+1和真实日历计算，未知日历先列前置依赖，不凭空指定日期。详见[实现与迁移](post_open_returns.md)。

return_identity是收益计算的薄适配，复用identity_alias的单例证据校验，不建立证券主数据层。cross_storage在明确Core中读取并重验身份来源，cross_month/open_returns仅在窗口矩阵内部按已验证身份索引，同时保留当日有效业务代码；open_returns_storage强制沿用同一特征证据。新身份政策分别版本化，旧查询和旧结果保留。history_bridge可在旧close-only父计划外显式冻结新的open/close核验计划，不改父计划；已经验证且来源版本匹配的独立open Raw可以重验复用，主体Raw不能充当独立核验。

## 配置驱动的量价实验

长期能力依赖由[ROADMAP](ROADMAP.md)维护，当前验收与未完成项由[PROJECT_STATE](PROJECT_STATE.md)维护；本架构文档不重复维护实验结果数字。

schema 2在同一配置/CLI上增加`experiment_schedule`与`scheduled_runner`：先按实际市场入场日解析季度，逐版本筛选已成熟标签，再调用共用`fit_named_model`。静态引用首次模型；按每日有效版本拼接完整预测后，共用`run_continuous_portfolio`一次模拟全部全局相位，模型换版不进入账户重置逻辑。`scheduled_compare`只切统计区间、做同日配对及既有区块抽样，不重新启动账户。固定研究约束与通用配置校验分开；代码执行内容、拟合实际时间和历史假设均归档。[预注册设计](quarterly_experiment_design.md)

`prediction_archive` 核验来源、完整候选、模型窗口与时钟，最后以哈希链事件提交预测。历史重放和增量采集有独立的生产入口。`forward_inputs` 保存真实 Raw 回执并重建候选，`forward_campaign` 绑定未来日历、决策时点、模型字节和状态，`forward_evaluation` 按到期日追加评价。工作台只读版本化状态快照。[前瞻生产与时间口径](prediction_archive.md)

连续账户由 `lab_account` 传入独立交易日历，`top4_portfolio` 输出订单、持仓、净值及开盘敞口。`lab_benchmark` 用实际敞口匹配指数。`selection_experiment` 核对同池键、截止日前缀和同日配对差。`selection_exposure` 在两个固定估值日核对持仓市值及行业。[输入、输出与数据血缘](selection_increment_v1.md)

`scripts/experiment.py`仅组织命令；`experiment_plan`校验类型、字段、日期和支持的金融组合，`experiment_inputs`绑定冻结基线、Mart、Core和来源保护。它们复用`frozen_inputs`及`FrozenReader`，不从当前推荐数据版本反推旧输入。预注册方案及哈希先于特征审计和新模型结果持久化。

`price_volume_features`是两项新增量价特征的唯一公式实现；旧`top4_diagnostics`通过兼容包装复用。`experiment_features`按市场日历计算必要前史，构建内容寻址月分区并审计训练覆盖。每月只增加稳定身份、当日代码、两个值、缺失原因和可得时间，不复制旧行情和标签。依赖和输出SHA匹配的完整分区直接复用。

`experiment_samples`保留基础候选分母并按显式名称形成float32矩阵；`experiment_runner`共用一套训练、全池预测和组合管线。M0先核对旧模型、完整分数、原评价及C账本，扩展模型核对同一候选键和监督键。新入选证券按实际身份从冻结执行行情补读。`experiment_evaluation`计算原分数IC/平均秩RankIC；`experiment_compare`报告全部模型和相位，复用旧日级区块抽样和来源完全匹配的反向动量C结果。

运行目录可包含中断文件，验收完成后最后写出的 `experiment.json` 或 `comparison.json` 作为发布标记。完整重放核验配置、输入与输出哈希。工作台从已登记的比较清单读取选中结果，核验使用的输出哈希与账户契约。[设计](price_volume_experiment_design.md) · [结果与复现](price_volume_experiments.md)

## 研究任务、因子和证据

`scripts/research.py` 使用 `research_workflow` 的提案校验、追加版本和诊断状态。已有记录继续使用原工作区 SQLite 表。工作台以只读方式查找完成状态的诊断，并校验所选因子、版本和结果文件。

`factor_registry` 登记已审核公式与实现摘要；`published_experiments` 从版本化来源索引选择 comparison，调用 `read_experiment()` 验证发布、输入和输出，分别解释 schema 1 的多运行与 schema 2 的多单元/模型版本。`factor_diagnostics` 读取该实验明确引用的月度 Mart 和特征审计，复用原候选、市场日时钟与成熟门；仅在显式执行时写入独立 UUID 报告。使用既有 OS 文件锁及本地事务，崩溃、并发和重复点击不能发布伪成功结果。详细边界见[工作流设计与验收](research_workflow.md)。

## 研究参考与能力目录

`scripts/research_reference.py`组织目录读取、接口调查、按月构建、结果读取及只读诊断。`reference_data`只允许已审核接口和已冻结请求，复用PandaDataProvider认证隔离/同源网络控制及Lake Raw/catalog；不扩展旧两股适配器或旧Core标准化规则。连续失败停止新增请求，成功Raw按哈希恢复。

`reference_build`从明确冻结验收和原Mart恢复月份、身份及未复权价格，`reference_quality`执行用途门、完整日历、唯一键、LEFT JOIN分母保护及同日价格×股数验证。独立`core/research_reference_v1/<plan_hash>`不替换原candidate视图；只有完整验收后写manifest。数据未通过历史PIT或行业区间验收时，不能由清单状态推断适用于特征。

`reference_diagnostics`只读M0—M3已发布预测/持仓/NAV，输出日级和相位级参照及未知率，不触发训练或回测。`config/pandadata_capabilities_v1.json`是未来研究流程可读取的用途目录，包含证据引用而不是新行情数据库；本轮没有研究Agent执行器、后台调度或交易适配。

## 财务分级研究

研究实验的方法层由 `cross_section` 处理单日特征与成熟标签，`lab_diagnostics` 复用因子分组统计，`lab_benchmark` 绑定指数发布计算账户超额。`lab_tasks` 管理日志与协作取消，`lab_implementation` 保存包源码快照；`ui/lab_methods` 控制参数并展示发布，不在加载时计算模型或采集。[详细边界](research_methods_v1.md)

V7 从冻结的 V6 证券日生成跨因子缺口清单。来源层按公司、组成期和科目保存可独立查询的金额区间，月面板只在信号时已生效的区间内连接，并保留所用来源键。特征、共用金额、可选回退和本地审计明细分别输出。指标使用方显式选择发布版本。[发布结构与使用方式](ml_coverage_v7.md)

`financial_exploration` 从既有财务分区、v3 核准的字段和历史证券身份冻结概率抽样框。`financial_exploration_audit` 保存双向交易所目录和原件收据，异常页由独立文本引擎复核。Core 按字段和事件日保留供应商及官方来源，Mart 用同一证券日左连接常规时钟、延迟时钟和严格 v3。质量报告绑定上述本地文件的 SHA-256，通过独立抽样门后才允许模型适配器读取监督数据。通道、分区和复算入口见[财务探索发布](financial_exploration.md)。

## 迁移前的模块说明


`lhb_collect` 按竞价发布日历冻结沪深范围，`lhb_source` 保存逐日原包，`lhb_catalog` 按月写入 Parquet 并在独立 DuckDB 中登记版本。`lhb_recheck` 用点名回包核对整日缺行，工作台读取当前登记版本。[龙虎榜录入与核对](lhb.md)

iFinD 开盘竞价使用冻结日线名单逐日取数，原始回执和按日发布的 Parquet 独立保存。DuckDB 事务登记版本后，工作台按同一清单读回竞价行。[竞价数据库与续采方式](opening_auction.md)

竞价核验流程读取基础视图 `auction_base_daily`。正式查询 `opening_auction_daily` 在仍缺量额的证券和日期上连接已登记的智能选股暂采版本，验证原包、证券身份和日线依据，保留核验标记。工作台按同一竞价分区与暂采版本读取，旧版本仍可单独重放。[暂采数据与后续核准](opening_auction.md#智能选股待核报价)

分钟模块的网络超时在关闭响应后按本机已读正文结算。历史结算使用同一请求编号连接持久账本、作业事件和单批失败记录，保留原始失败类别、历史预留及证据清单。分钟回补在等待日额度期间重查账本。[额度与结算命令](minute_bars.md#额度与对账)

已核实缺口的推算后复权分钟价在 `stock_minute_post_derived_v1` 单独发布。DuckDB 视图 `minute_post_derived` 将每个推算版本绑定到当前供应商日分区的清单与哈希，原始行情与推算行情有独立的读取入口。[推算价格与版本](minute_bars.md#推算后复权)

分钟线复用 PandaData 鉴权和日线冻结股票池。跨进程请求账本按实际接口分别计算分钟、日线模块的频率和响应流量，保留请求编号、未结预留和历史回执的归属。原始回包按接口、月和请求保存，价格通过的分钟线按交易日、口径写入 Parquet。独立 DuckDB 在同一事务登记版本、文件及覆盖明细，工作台和研究查询读取登记版本。[分钟存储、查询与恢复](minute_bars.md)

旧版工作台以数据质量、因子库、研究实验为一级页面。研究实验按本地活动日期索引实验，再由预测版本关联回测账户。模型详情从原训练登记读取，跨实验复用预测时仍可追溯原始训练。五页布局的结果链接会解析为同一实验的内部视图。

单因子比较表按所选阶段读取同一发布中的 IC 和 RankIC，默认取确认期两项中的较低值排序。详情按因子与研究版本绑定候选期限、每日证据和后续观察。关联账户通过本次对照研究定位。训练版本的预测日数取自模型登记，账户的持有和选股间隔取自账户契约。质量页的桌面矩阵和窄屏月份列表共享同一份月度统计和下钻选择。

自动挖掘由独立工作进程执行。固定公式、行情和标签版本先生成逐月分区，筛选期选定预测期限后写入锁定清单，确认期和去重阶段只消费这些登记结果。发布清单同时引用所有单因子结果和入库名单。训练登记固定清单哈希，并通过正常的研究实验接口创建预测、验证和扣费账本。[挖掘协议与结果](factor_mining.md)

数据沿 Raw、Core、Mart、研究发布四个环节流转。研究输入由清单中的相对路径与 SHA-256 唯一确定。实时前瞻另存真实接收时间、决策截止与追加事件。工作台读取登记版本。仓库保存代码、无秘密模板、合成测试与必要文档，真实行情、财报、模型和账本位于配置的数据根。

| 环节 | 输入与职责 | 消费方 |
| --- | --- | --- |
| 采集 | 统一限流和请求台账，每次请求保留参数、批次、接收时间与 Raw 内容。手工财务导出按 DES 和原件哈希登记。 | 历史质量门、实时回执、证据复查 |
| Core | 对齐沪深历史身份、名单、交易日、行情单位及普通/后复权开盘价。按报告期保存财报版本和可用日期。 | 跨月接缝、月度财务面板 |
| Mart | 用信号时已知的数据生成候选、特征，记录标签实现日及有效性。财报修订按公司、报告期和科目生效。 | 单因子研究、季度模型与同池对照 |
| 研究运行 | 冻结候选、训练边界、特征、成本、调仓参数、代码与版本；训练只用已成熟标签。 | 全池预测、订单、持仓、每日净值与分项归因 |
| 前瞻模拟 | 保留决策前输入、原分数与意向。独立行情回执支持模拟成交、费用、估值和逾期退出。 | 开盘前准时率、收盘对账与到期评价 |
| 工作台 | 仅绑定本地服务。任务通过显式入口启动；页面筛选和浏览只读已发布数据，草稿和命名存于独立本地工作区。 | 研究者复核和下一轮预登记 |

### 模块与证据

`closing_update` 按交易日绑定行情、市值和财报收据。日分区及校验清单写完后再更新盘后发布指针。最新收盘数据页按所选版本读取日明细。[盘后更新](closing_update.md)

`closing_selection` 在已发布的收盘数据上生成两个股票池各自的排名，记录封榜时间并评价上一交易日的原榜。个人持仓按生效日保存在本机工作区，简称只参与展示。[盘后选股](closing_update.md#盘后选股与昨日收益)

`rank_exit_study` 用前一收盘的排名、空位和现金生成下一开盘的模拟订单，发布可对账的现金、持仓和订单。工作台通过版本索引关联评分与账本。[排名退出账户](rank_exit_history.md)

`market_factor_sources` 核验早期和冻结 Core，`market_factor_store` 发布独立的月度特征、覆盖率和版本索引。`market_formula_store` 将登记表达式绑定解释器和行情输入。`market_factor_diagnostics` 按稳定身份接入单独验收的开盘标签。财务覆盖、冻结训练和前瞻模拟各自沿用其登记版本。[来源与运行方式](market_factor_history.md)

`market_seams` 在两个相邻月的 Core 均通过后，核对覆盖整个月对的独立复权开收盘报价，按原始请求批次登记证明。`reports/market_seams_v1` 的当前指针随每条通过的接缝原子更新。行情因子发布绑定其中一个不可变版本，历史批处理也可复用相同凭据。`market_seam_audit` 将固定候选池的前后差异、缺失原因及逐股复算结果写入 `reports/market_factor_seam_audit_v1`，工作台按所选月分区查找匹配的审计。

`early_monthly_acceptance` 跟随早期行情验收，登记新增月份在接缝补齐前的实际版本。行情发布任务消费通过的接缝。收益窗口的前后交易日与独立报价齐全后，`early_window` 从本地凭证生成多期限标签。窗口合并到最新行情检查点时，会再次核对每个依赖月的 Core 和标签分区。任务状态与失败记录位于 `reports/market_monthly_acceptance_v1`。[后台任务与月份验收](market_factor_history.md)

2011 年 12 月的前序行情由独立月度计划验收，通过 `early_warmup` 绑定早期计划、接缝证据和补齐前的行情版。行情因子发布在 `context_months` 中绑定该月，供滚动窗口与标签验收读取。研究时间轴及月度回补分母沿用 2012 年起的正式月份。

- 路径来自 `quant_core.config.load_settings`。数据根下的 `warehouse_v1` 管理 Raw、Core、Mart、模型、报告和状态库。DuckDB 只按清单读取 Parquet，锁和不可变发布控制并行及重试。月度行情和跨月任务使用各自的版本与核验收据。[仓库实现和分区细节](warehouse_architecture_reference.md) · [数据字典](data_dictionary.md)
- 训练与标签边界由 `lab_data`、`lab_training` 和研究契约组织。连续账户通过 `lab_account` 和组合撮合实现，按前收盘权益分别核算持仓、仓位、费用和拒单。因子与行业暴露以及应计增量均单独发布。[连续账户](selection_increment_v1.md) · [逐股账本](security_attribution.md) · [风格归因](selection_style_v1.md) · [财务对照](financial_review.md)
- `forward_campaign`、`forward_selection_campaign` 和 `forward_shadow` 分别组织三动量档案、五因子同池评分与模拟账户。归档保存模型或规则、预测截止日和发布快照，晚到或缺失的输入保留原状态。[三动量事件](prediction_archive.md) · [五因子登记和对账](forward_selection.md)
- `ui/` 使用发布读取器核对版本并裁剪查询。单股透视从当前选中实验追到同一证券日的原始输入和订单。[工作台入口、交互和只读边界](workbench.md)
