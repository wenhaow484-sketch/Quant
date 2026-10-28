# 批量下载系统独立复核

日期：2026-10-28。代码基线：`97b3642`，包含批量系统 `a851675`、本地参考库规则 `af35c94`；复核开始时 `main` 与本地远程跟踪引用一致，工作区干净，只有一个工作树。没有联网刷新远程引用。

结论：现有七股候选系统可以继续离线重放和查询；发现并修复 **7类可复现边界缺陷：1类P0、6类P1**。等级按触发后的影响划分，不能理解为已经发生7次生产故障。现存18批Raw未发现这些故障；离线重算得到与原发布完全相同的质量报告。当前入口仍不能执行六月全市场计划，数据仍为candidate，未批准XGBoost训练或正式回测。

## 范围、证据与执行边界

先阅读AGENTS、README、批量阶段记录/方案、数据字典及相关架构/契约。逐项审查 `bulk_tasks/provider/runner/quality/dataset/storage.py`、`scripts/bulk_download.py`，追踪到安全适配器、Raw编解码、缓存日历、历史池、收益标签和月分区发布器。

- 参考库位于仓库同级 `<仓库名>.local/vendor_docs/pandadata`；来源固定为 `quantskills/skill-pandadata-api@810e61ef475ff0d1a247c847bf4b3e34ba318aa4`，面向旧SDK 0.0.12。四个原文文件的SHA256与本地来源清单一致。本轮未重新获取在线文档。
- 实际解释器为Conda `pandadata`，Python 3.12.15，panda_data 1.0.4，pandas 3.0.6，DuckDB 2.0.0，NumPy 1.26.4。SDK仅检查包元数据/源码AST，未导入SDK认证模块；当前源码哈希与18批Raw记录的SDK源码哈希全部一致。
- 复用明确的既有2023年日历缓存、18批Raw、请求台账、单位证据、Core/Mart发布和六月计划。真实DuckDB只读打开；未执行真实run、build --write、采集、刷新、发布或迁移。
- 新增真实HTTP请求 **0**；业务尝试仍 **18/30**，剩余12次未消耗。回归进程阻断socket联网；模拟供应商只返回合成DataFrame或抛出固定类别错误。
- 本地复现脚本和详细证据位于被忽略的 `.tmp/bulk_review_20261028/`；原始106项测试日志为 `.tmp/bulk_review_baseline_tests.txt`。真实数据、第三方原文、日志和本机配置不纳入本次Git交付。

## API契约复核

旧文档定位使用 `method-index.md`，再读取相应章节；实际参数和payload以本机1.0.4源码及已保存请求为调用依据。

| 方法 | 文档及本机SDK核对 | 当前调用和返回证据 | 结论 |
| --- | --- | --- | --- |
| get_trade_list | 旧文档api-docs:196起；SDK trading_tools_reader:362起。date接受字符串/列表且实际必填；exchange默认SH，验证值SH/HK/US；无symbol、st或fields参数 | 7次请求，每次2或3个明确日期，覆盖六月20交易日；exchange=SH的Raw同时包含SH和SZ代码，最大14,994行 | SH在此接口是观察到的沪深市场组，不能按字面过滤成仅上交所；继续保留历史T |
| get_suspended_list | 旧0.0.12原文和索引未收录，不能据此判为不可用。SDK trading_tools_reader:285–344提供实际实现；symbol可省略或字符串/列表；start_date/end_date虽默认空串，运行校验必填；is_suspended默认None | 市场S省略symbol、明确is_suspended=True；个股请求不传此筛选，保留真假。整月市场S580行、单日31行、七股三月427行 | 参数沿用正确；SDK负责把is_suspended映射为isSuspended，不能手动改参数名或加exchange |
| get_st_list | 同样未收录在旧文档；SDK trading_tools_reader:347–358，调用同一状态helper。日期必填，symbol可省略，is_st默认None | 七股三月427行，明确真假；无is_st=True筛选 | 是ST状态筛选，不是行情st包含开关；未请求成员仍未知 |
| get_stock_daily | 旧文档api-docs:436起；SDK market_reader:159起。symbol默认空串且可字符串/列表；日期实际必填、跨度不超过五年；fields默认None，indicator默认空串，st默认True | 两股六月40行；七股5/6/7月140/140/133行。显式fields=[]、indicator=''、st=True | 不使用指数股票池筛选，不排除ST；SDK把symbol映射为payload的symbols，适配器无需改写 |
| get_stock_daily_post | 旧文档api-docs:827起；SDK market_reader:668起，参数及五年校验同普通日线 | 三次均仅请求symbol/date/close，140/140/133行，实际返回也仅这三列 | close单独进入adjusted_close；不混入普通OHLC、量额、昨收或真实委托限价 |
| get_trade_cal | 旧文档api-docs:7起；SDK trading_tools_reader:42起。日期可省略；exchange默认SH，支持SH/HK/US；is_trading_day默认None，0/1筛选；fields可字符串/列表 | 复用2023年365个自然日及其他已存短窗口，均请求/返回SH；本轮不新发日历请求 | 沪深研究沿用SH日历，不能添加当前SDK拒绝的exchange=SZ，也不能把其他市场日历按最新获取时间覆盖SH |

版本差异和未知限制：

1. `get_trade_list`的SDK说明文字称date非必填，但函数实际执行非空校验；普通日线的SDK说明也有类似日期措辞错误。状态方法的默认空串同样不表示可省略日期。已有调用都显式传日期，无需改生产请求。
2. 旧文档的日线st描述提到type；当前两个日线方法没有type业务参数，多余kwargs被拒绝。不能据此添加type。`st=True`表示包含ST；`is_st=True`表示筛选ST状态为真，两者职责不同。
3. 普通volume/amount的绝对单位未由旧文档明确。本轮继续沿用项目已有四个独立样本支持的股/元候选映射；后复权volume不作为真实成交量，pre_close不作为后复权收益分母。
4. 未发现这六个reader对股票列表长度、T的日期列表长度或日线返回行数设置7只/3日等上限。两个日线明确执行五年跨度校验；状态helper只执行起止顺序校验。服务端限制、配额及大请求截断边界仍未知。
5. SDK的fetch_dataframe只转换单次响应，未看到这些reader自动翻页或按服务端总行数检查完整性；service中的100,000行分块是本地DataFrame转换，不是供应商行数上限。
6. **7只/批是本地试点执行范围及已验证粒度**，3日期T、月度价格、三月状态也只是已验证窗口。`bulk_provider.py:25`的上限来自本地白名单。通用规划器接受batch_size不构成执行许可。本轮未提高任何执行上限。

## 已确认缺陷及最小修复

以下位置以本轮文件为准；复核基线旧位置同时列出，避免将新防线误读为原来已经存在。除日历问题可能直接污染收益时点外，其他问题主要影响完成标记、恢复和可用性；旧发布仍受candidate隔离和下游质量门保护。

### R1 / P0：缓存日历可缺日、越界或混入其他市场

- 位置：[research_cache.py:89](../src/quant_core/research_cache.py#L89)，调用方[bulk_dataset.py:126](../src/quant_core/bulk_dataset.py#L126)、[CLI:17](../scripts/bulk_download.py#L17)。基线只校验is_trade枚举和批次内冲突，随后按日期选最新记录；bulk只额外数六月20天。
- 条件/证据：完整自然日请求中移除一个开市日，或加入较新HK日历覆盖相同日期，原函数均接受。五月或七月缺日时，六月20天检查仍可能通过。原回归新增用例在修改前失败。
- 影响：行情预期键同步缩水，h日动量/标签实际跨越错误交易日，decision_date和标签实现日期也会偏移；后续XGBoost可能使用错误收益跨度和时间隔离。未发现既有2023年缓存触发此故障，不能声称现有标签已发生泄漏。
- 最小修复：校验请求/响应市场、日期格式和边界；有明确起止且未筛选交易日的请求必须覆盖全部自然日；bulk的计划和构建都要求已证明覆盖2023年5—7月。保留按批次修订交易日标志的既有行为；交易日筛选响应可以读取，但不能单独证明完整自然日覆盖。
- 回归：`test_calendar_missing_natural_date_is_rejected`、`test_calendar_other_market_cannot_overwrite_shsz_sessions`、响应市场/越界、窗口不足、筛选响应和完整日历正例；原日历修订测试保留。

### R2 / P1：连续中断可绕过单任务两次尝试上限

- 位置：[bulk_tasks.py:166](../src/quant_core/bulk_tasks.py#L166)、[bulk_runner.py:64](../src/quant_core/bulk_runner.py#L64)。基线recover总把RUNNING变成RETRY；reserve只检查campaign总预算；两次上限仅在ProviderError分支检查。
- 条件/证据：模拟在远程调用后、Raw登记前连续中断两次；第三次启动原来仍进入认证/请求分支。新增用例修改前在第三次认证处失败。
- 影响：重复消耗请求额度，最多仍受总预算30限制，但会挤占其他任务。总预算持久化本身没有重置缺陷。
- 最小修复：共享MAX_TASK_ATTEMPTS=2，reserve事务和执行器同时限制；先查找、验收已登记Raw，再判断是否需要停止远程重试。
- 回归：`test_repeated_interruption_cannot_trigger_a_third_business_attempt`、`test_reservation_enforces_task_attempt_limit_without_spending_budget`、`test_registered_raw_on_second_attempt_is_still_recovered`。原30次预算测试改用30个独立合成任务，仍验证总预算不重置；未减少原断言。

### R3 / P1：任务尚未关联Raw时，损坏缓存逃逸恢复异常处理

- 位置：[bulk_runner.py:44](../src/quant_core/bulk_runner.py#L44)。基线lake.load_meta(cached)位于cached_integrity异常处理之外。
- 条件/证据：Raw已登记但尚未把批次号关联任务时中断，随后发现该缓存损坏；原函数直接抛ValueError，既不落FAILED类别，也不继续处理其他任务。单独的修改前测试复现ERROR。
- 影响：阻断整个恢复进程；已有Raw不会被覆盖，但任务台账不能准确解释停止原因。
- 最小修复：对该缓存发现分支应用相同的完整性异常处理，标记FAILED/cached_integrity，禁止自动重下。
- 回归：`test_corrupt_registered_raw_before_task_link_is_terminal_without_redownload`；原已关联任务的损坏Raw测试继续保留。

### R4 / P1：完成门与下游普通行情契约不一致

- 位置：[bulk_quality.py:14](../src/quant_core/bulk_quality.py#L14)、[bulk_quality.py:50](../src/quant_core/bulk_quality.py#L50)，下游bulk_dataset原132、202行。
- 条件/证据：普通响应缺limit_up/limit_down列，或trade_status=2；基线validate_response都返回pass=True，任务可以COMPLETED，下游构建再失败或停止发布。
- 影响：完成状态误导重跑和操作判断，已完成任务仍无法构建候选；原下游质量门阻止了这些未知枚举进入发布，未发现正式研究数据受污染。
- 最小修复：完成门要求下游已需要的两列，并提前执行既有0/1枚举契约。不要求未知限价值必须为正，不替供应商填充数值。
- 回归：`test_quote_missing_downstream_required_limit_fields_is_rejected`、`test_unknown_trade_status_cannot_mark_task_complete`。原合成OHLC夹具补齐两列，所有原断言保留。

### R5 / P1：不同日期字符串可掩盖同日冲突业务键

- 位置：[bulk_quality.py:27](../src/quant_core/bulk_quality.py#L27)。基线接受YYYYMMDD/ISO两种日期，却仍按原始字符串查重复键。
- 条件/证据：同一证券的20230601与2023-06-01分别返回close=10和11，原质量门通过；后续标准化日期后才发现冲突。
- 影响：错误标记COMPLETED，推迟完整性失败；直接绕过下游标准化使用任务结果也可能产生重复键。
- 最小修复：只在校验副本中统一业务日期，再查同值重复/冲突；不修改Raw原字段、原值或已保存文件。
- 回归：`test_mixed_date_formats_cannot_hide_conflicting_quote_keys`。

### R6 / P1：状态响应未校验是否遵守显式布尔筛选

- 位置：[bulk_quality.py:51](../src/quant_core/bulk_quality.py#L51)。基线只验证返回值是bool。
- 条件/证据：请求is_suspended=True或is_st=True，却返回False，原质量门仍通过；两个合成子用例在修改前都失败。
- 影响：可能错误确认市场S发现任务成功，稀释历史停牌分母；服务端契约变化会推迟到锚点/构建才暴露。已存市场S响应全部为True，未观察到真实供应商违约。
- 最小修复：显式传入布尔筛选时逐行核对；未传筛选仍保留真假，不将缺行补false。
- 回归：`test_boolean_response_must_honor_explicit_filter`，同时覆盖停牌和ST。

### R7 / P1：JSON清单中断会留下占据正式路径的半文件

- 位置：[lake.py:43](../src/quant_core/lake.py#L43)，使用方research_storage.py:68、bulk_storage.py:42。基线直接以x模式打开最终JSON并dump；重跑遇到路径已存在会读取半份JSON失败。
- 条件/证据：dump写一部分后模拟中断，原最终manifest仍存在，无法按相同内容重试。旧DuckDB指针没有错误切换，但新发布卡住。
- 影响：候选发布不可恢复；月分区仍保留，现有事务回滚可以保护旧发布。本问题未证明旧库损坏或历史文件丢失。
- 最小修复：共用json_new先在同目录排他写临时文件、flush/fsync，再排他发布最终路径；不覆盖旧文件，只清理本次自建临时文件。操作系统强制终止可留下未引用partial，重跑不会把它当正式清单，也不自动清理历史孤立文件。
- 回归：`test_interrupted_json_write_is_retryable_and_never_visible_as_final`、`test_existing_json_is_never_overwritten`、bulk发布集成测试`test_interrupted_manifest_write_keeps_publication_and_allows_retry`；原事务回滚和旧版本查询测试保留。

## 保留的风险、限制与优化建议

| 等级/性质 | 位置与证据 | 影响及最小后续动作 |
| --- | --- | --- |
| P1 潜在完整性风险 | bulk_quality的名单任务只掌握预期日期；bulk_dataset的coverage是请求覆盖观察。T日期组齐全无法证明当日所有证券齐全；无代码市场S省略非锚点成员也可能无法察觉 | 已有预期价格键只能发现相对T∪S分母的缺行，不能发现T和S共同漏掉的证券。下一候选试点保留单日/小批锚点、逐日证券日矩阵、全月停牌对照和异常停止；覆盖完整性继续标未验证。无需猜测服务端上限或伪造完整分母 |
| P0 潜在研究风险，已有隔离 | research_dataset的identity_warning/时间隔离及bulk_dataset的IDENTITY_ALERTS、DELISTINGS。302132的20个历史回填日仍有警报；摘牌后14行状态仍存在；20日标签13行保留退市删失 | 无独立身份映射、完整上市/摘牌边界及下载版本PIT证据时不能提升research_ready。下一候选采集保留隔离和未知状态，训练准入另验收；不要按false状态推断仍在市，不按后来代码自动合并主体 |
| P1 扩展缺口，非本轮新缺陷 | bulk_provider固定七股、TaskStore总预算30、bulk_dataset只构建七股Mart；june_market_plan仅返回计划 | 不能只提高数字就启动全市场。后续需有单独授权范围、独立campaign和预算、分批续跑及月度构建入口；现有试点台账保留 |
| P1 传输/配额待核实 | 已存运行用过一次HTTP授权；HTTPS证书异常记录来自2026-10-25，本轮未联网重验；未找到可信账户余量/限流接口 | 下一采集前确认可用且证书有效的网关、账户许可与调用预算；若仍需HTTP须取得针对新范围的明确授权。不能沿用旧特许或关闭证书校验 |
| P2 规模性能风险 | completed_inputs/read_cached_inputs逐批读回，build_bulk_pilot聚合DataFrame；build_research_dataset生成代码×日历网格；Raw每批保存manifest和Parquet | 七股和六月候选池可以处理，但几千只、多年份会放大内存、哈希和小文件成本。全市场执行阶段按月加载和固定输入，实测峰值内存/耗时/磁盘后再决定优化；本轮无全量性能承诺，也未重新设计存储 |
| P2 维护建议 | 批量模块大量紧凑单行代码；plan和执行白名单分开 | 后续随真实功能改动改善可读性和入口说明即可，本轮不为代码风格扩大diff |

长期停牌方面，T∪不限制代码的市场S设计正确，六月确实补入5个从未进入T、全月停牌的代码；这不证明跨年停牌和所有退市/IPO已覆盖。普通与后复权仍分表；未来标签、事后停牌状态没有进入FEATURE_COLUMNS或历史候选筛选；持仓保留规则、空研究入口均保留。没有发现需要重新设计Parquet/DuckDB或修改SDK安装文件的依据。

## 数据重放与回归结果

| 检查 | 本轮结果 |
| --- | --- |
| 原有离线套件，修改前、网络阻断 | 106/106通过，23.644秒 |
| 最初14项新增故障/正例用例，修改前 | 11个测试方法失败，其中布尔筛选含2个失败子例，共12条失败；3个正例通过。后续缓存恢复用例另复现1个ERROR |
| 首轮定向回归 | 51/51通过，9.734秒；随后增加缓存发现分支回归 |
| 最终完整套件 | 124项：原106项 + 新增18项，全部通过，26.324秒；日志见本地all_tests.txt |
| 18批Raw | manifest/Parquet/原值载荷读回校验全部通过；18项COMPLETED、18项SAVED；业务预算18/30不变 |
| 只读发布查询 | 普通413、后复权413、状态427、历史候选池100,160、coverage20、Mart140；退市20日删失13行 |
| 离线重新计算 | 质量报告与原发布JSON逐项相同，锚点全部零差异；全部输出仍research_ready=false，未写入真实仓库 |
| 六月计划 | 哈希/来源通过；5,028代码、20交易日、100,160证券日、还需估算2,872次调用；重新生成的关键规模一致，仍未执行 |
| 数据/环境保护 | 原451个数据文件、本地配置及SDK源码哈希不变；本地参考库来源文件哈希通过；真实数据库未以写模式打开 |

新增18项包括 `tests/test_bulk_review.py` 的17项和 `tests/test_bulk_dataset.py` 的1项发布中断集成用例。原测试仅调整预算夹具和普通日线两列夹具，没有删除测试、减少断言或降低质量标准。完整套件运行方式仍为：

```powershell
conda activate pandadata
python scripts/run_tests.py
```

本轮回归额外在入口通过Python审计钩子阻断socket联网；详细命令保留在本地复核记录。合成测试验证异常路径，已保存Raw验证现有批次，二者都不能代替更大范围的真实接口或金融质量验收。

## 修改及版本范围

| 文件 | 实际修改 |
| --- | --- |
| src/quant_core/research_cache.py | 日历请求/市场/自然日完整性校验及所需区间证明 |
| scripts/bulk_download.py、src/quant_core/bulk_dataset.py | bulk规划/构建要求已覆盖5—7月完整日历 |
| src/quant_core/bulk_tasks.py、bulk_runner.py | 两次尝试统一上限、先复用已存Raw；损坏缓存发现分支归类失败 |
| src/quant_core/bulk_quality.py | 提前检查已有下游字段/枚举、规范日期键、核对状态筛选 |
| src/quant_core/lake.py | JSON原子且排他发布，不覆盖旧清单 |
| tests/test_bulk_review.py、test_bulk_dataset.py、test_bulk_stage1.py | 新增18项回归，原夹具对齐既有字段契约和单任务上限 |
| README、架构、阶段记录、问题清单、本报告 | 复核入口、准确参数和现有防线说明 |

`bulk_provider.py`、`bulk_storage.py`和月度Parquet布局无需修改；其执行域与事务/查询保护已检查并由相关回归覆盖。没有字段、单位、收益公式或金融准入语义变更，本轮属于既有契约的读回/恢复加固；原请求身份、core-v1与shsz-bulk-pilot-v1保留。离线重算完全相同，避免无业务必要地触发历史重下。没有更新AGENTS长期规则。

## 六月全市场试点启动判断

**当前不具备直接启动条件。** 七股样本/候选发布链路可用，六月全市场计划可作为下一阶段输入。下一轮最低前置事项为：

1. 验收本轮修复；明确批准候选全市场采集的日期、代码范围、接口、请求预算和失败停止条件。保留7只已验证粒度；扩大批次须另行有界验证。
2. 为该范围实现并验证受控执行与月度构建入口，使用独立campaign，不改写已结束试点的预算；预算至少覆盖2,872次计划调用，另计重试和核验。先进行离线故障/续跑验收，再开始真实采集。
3. 核实当前安全传输和账号可用性/配额；旧HTTP授权不延续。本轮没有这些新联网证据。
4. 使用明确日历和T∪S候选分母，保留证券身份隔离、缺行诊断、全月停牌及锚点对照，数据继续candidate。采集后以整月实测更新完整性、耗时、压缩率及空间估计。

XGBoost训练和可信成交回测还需单独验收证券身份/生命周期、适用范围PIT和修订、退市终值/删失、无法成交及成本约束；本轮没有提前将候选数据升级。

Git交付只包含此次修复、合成测试和必要文档。没有重新提交历史批量成果，没有修改历史，没有自动推送；提交ID及最终工作区状态以实际Git输出和交付说明为准。复核开始没有其他未交付修改；被忽略的本地历史证据不是未合并开发成果。
