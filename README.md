# A 股 AI 辅助量化研究系统

财务 V8 已按 70 个月重算。用 `load_month(month, version="v8")` 读取。八项在量价合格池共同覆盖 82.78%，工作台的时间轴可查看当月逐日结果。[实际补回、证据和剩余原因](docs/ml_disclosure_v8.md)

财务与估值 V7 的八项共同覆盖达到量价合格证券日的 82.56%。`load_month(month, version="v7")` 读取特征，`load_financial_inputs_month(month)` 读取同一键和时点的共享金额。[覆盖与用法](docs/ml_coverage_v7.md) · [新财务特征取数规则](docs/data_contract.md#新财务特征的取数与补证)

归母盈利特征 V6 将供应商标明的归母净利润按实际披露和更正日期生成共用底稿。EP、ROE 通过 `load_month(month, version="v6")` 读取，其他因子可用 `load_parent_profit_month(month)` 取得相同的 TTM 金额。原量价合格池的当期 EP、ROE 覆盖分别为 88.03%、87.12%。[取数示例、实测与限制](docs/ml_parent_v6.md)

财报更正按科目核验后的当期特征使用 `load_month(month, version="v5")`。量价合格池中，V5 补回 418,501 个合并 ROA、3,511 个归母 EP 和 3,154 个归母 ROE。命令 `python scripts/ml_profit.py verify` 核验本机冻结发布。[V5 证据、覆盖与使用](docs/ml_profit_v5.md)

机器学习财务与估值 V4 的默认八列使用当期财报和供应商日市值。按月读取 `quant_core.ml_finance_data.load_month`，可显式附加较早完整 TTM。覆盖汇总用 `python scripts/ml_finance.py summary` 查看。[口径与实测](docs/ml_finance_v4.md) · [逐月覆盖](docs/ml_finance_v4_monthly.csv) · [发布引用](config/ml_finance_release_v4.json)

八项财务与规模指标的 V3 覆盖见[实测结果](docs/style_coverage_v3.md)和[逐月增减表](docs/style_coverage_v3_monthly.csv)。`python scripts/style_coverage.py summary` 读取量价合格池，`--pool all` 切换全部候选，`verify` 对照原始候选与冻结发布。

直接历史市值与 BP V2 在原 70 个月证券日上独立发布。`python scripts/style_cap.py monthly --month 2024-04` 查看 V1/V2 两套分母的覆盖与进出，`python scripts/style_cap.py examples` 查看本机原始金额和日期。[方法与结果](docs/style_cap_v2.md) · [逐月对照表](docs/style_cap_v2_monthly.csv)

财务与规模风格 V1 可用 `python scripts/style_characteristics.py status` 查看冻结实验，或在工作台打开“财务与规模风格”。70 个月覆盖、单股组成项、已核准的股本日期和完整相位结果见[方法、结果与运行命令](docs/style_characteristics.md)。

CSMAR 首批 18 个历史指标覆盖原 70 个月冻结候选。面板、来源、逐月覆盖与固定单因子诊断分别发布，使用 `python scripts/csmar_indicator_history.py verify` 核验本地版本。[指标口径与运行命令](docs/csmar_indicator_history.md)

四项财务代表另有 250 自然日主方案与 200 日对照。两套使用相同证券日、原静态 XGBoost 和 Top4 交易契约。工作台可读取已发布的四月覆盖、模型和逐相位账户汇总。[口径、实验结果及重放命令](docs/csmar_four_age_experiment.md)

量价取自 PandaData，新财务数据从 CSMAR 手动导入。Parquet 保存长期数据，DuckDB 提供查询。当前投资范围为沪深普通 A 股，保留历史已退市证券，北交所在本阶段范围外。已发布2021年1月—2026年10月的70个月候选Core/Mart、三项动量特征的XGBoost基线及冻结Top4模拟回测。各版本以相应验收与实验清单为准；历史市场全集完整性和实际可成交收益仍待验证，整体保持 `research_ready=false`。旧QMT/PTrade接口已退出活动依赖。

CSMAR 已接入基础报表、实际与预约披露日期、更正事件及 FI 全部 11 类指标。运行 `python scripts/csmar_library.py check` 查看固定发布，`python scripts/csmar_library.py search 每股` 检索字段、定义和用途。当前截面可按表查询，冻结候选另有按历史时点取数的入口。[指标清单、覆盖和可运行命令](docs/csmar_indicator_library.md)

已有 PandaData 沪深财报使用独立的财务 Core 与披露事件 Mart。该来源的年度期末、正式重述与调整后期初难以区分，已停止扩大以年末总资产为分母的全市场实验，严格 v3 在原范围内继续使用。`python scripts/financial_balance_scope.py verify` 可复查定版及实际影响。[来源、覆盖与路线决定](docs/financial_balance_scope.md)

下面的命令分别查看发布范围，以及指定证券在决策时点的六项因子。

```powershell
python scripts/financials.py inspect
python scripts/financials.py query --security 600519.SH --at 2025-04-07T15:01:00+08:00 --factor-only
```

查询返回每个因子的值或阻断原因、来源版本及报表年龄。省略 `--factor-only` 可查看逐期报表与单季换算。历史范围、采集恢复与诊断结果见[历史财报仓库](docs/financial_warehouse.md)。

要核实过去某日能查到哪一版财报，可按股票、报告期和披露事件查看原公告、`date` 截止与两种 `is_latest` 响应的逐案对照。[财报截止日审计及离线复查方法](docs/financial_cutoff_audit.md)

财务查询默认读取 v3。可以按决策时点查看单个字段历次披露的原件、确认、更正与阻断，也可以对照同一冻结证券日上 v2 与 v3 的覆盖。旧版用 `--release config/financial_release_v2.json` 或 `--release config/financial_release_v1.json` 读取。[字段版本与验收](docs/financial_field_versions.md) · [70 个月新旧对照](docs/financial_field_coverage_monthly.csv) · [v3 发布引用](config/financial_release_v3.json) · [v2 历史记录](docs/financial_continuity.md)

全市场供应商历史探索 v1 的原发布继续保留。运行 `python scripts/financial_exploration.py status` 查看已发布数据和模型质量门，运行 `python scripts/financial_exploration.py field --security 600519.SH --period 2022q4 --field net_profit --at 2024-04-04T15:01:00+08:00` 可追溯当时的字段值、日期假设和来源。两项核心因子有 89.61% 的冻结证券日可计算，双向独立公告抽样阻断了模型对照。[分级规则、抽样与真实覆盖](docs/financial_exploration.md) · [逐月表](docs/financial_exploration_monthly.csv) · [本地版本引用](config/financial_exploration_release_v1.json)

财务探索修复 v2 已重放原 280 包，并在事先冻结的另外 280 包上验证。独立留出再次发现把调整后期初作为上年末的错误，真实静态 A/B/C 在读取标签前被阻断。运行 `python scripts/financial_repair.py experiment` 可核对绑定版本；`python scripts/financial_repair.py field --security 002317.SZ --period 2020q4 --field total_assets --at 2022-04-27T15:01:00+08:00` 默认读取已知问题隔离版。[根因、覆盖和质量结果](docs/financial_repair_v2.md) · [70 个月对照](docs/financial_repair_monthly_v2.csv)

```powershell
python scripts/financials.py coverage-table --table monthly
python scripts/financials.py coverage-table --table reasons
python scripts/financials.py coverage-table --table comparison
python scripts/financials.py field-versions --security 600810.SH --period 2025q1 --field net_profit --at 2026-04-23T15:01:00+08:00
python scripts/financial_filing_sample.py --campaign config/financial_expansion_v2.json
```

长期目标是将自然语言研究问题转为经过审核的假设、数据需求和可复现实验，保留成功与失败结果，再逐步建立前瞻记录、影子运行及独立交易风控。研究与实盘权限分开。路线、阶段依赖及验收见 [ROADMAP](docs/ROADMAP.md)，真实完成状态、限制及下一步见 [PROJECT_STATE](docs/PROJECT_STATE.md)。

四组配置驱动量价实验已发布，第一批指数/股本研究参照与数据能力目录见[数据说明](docs/research_reference_data.md)，对照结果见[只读参照报告](docs/research_reference_results.md)。[研究工作流 V0.1](docs/research_workflow.md) 将结构化提案、五个因子、显式单因子诊断与已发布的量价、季度实验贯通；原六个研究页面仍保留自己的冻结来源。

## 开发与接续

长期开发规则见根目录 [AGENTS.md](AGENTS.md)。在此项目中新建聊天时先核对工作目录、Git 状态及 Python，阅读路线、当前状态和相关实现；独立工作树须核对分支和所需本地配置，不假定继承其他聊天的临时环境。

文档分工：README 维护项目介绍和运行方式，[架构文档](docs/architecture.md) 维护系统设计，[数据契约](docs/data_contract.md) 维护字段与金融口径，[问题清单](docs/open_issues.md) 维护未解决事项。逐列映射保留在配套[数据字典](docs/data_dictionary.md)，不复制到 AGENTS.md。当前不需要子目录 AGENTS.md；将来某目录出现独有的命令或约束时，仅增加差异规则。

## 目录

```text
src/quant_core/        配置、数据源、Raw 编码、标准化、质量检查、存储及流程
scripts/              采样、查询、测试、旧备份恢复核验的薄入口
config/               可移植配置模板及两只股票的有限采样计划
tests/                合成数据和临时 DuckDB/Parquet 的离线测试
research/             研究说明；活动模型实现位于src/quant_core
docs/                 架构、字段字典、安全清理、运行和验收文档
archive/              旧代码、数据和 Git 本地备份，不进入 Git
```

数据根目录由 `load_settings()` 读取。模板默认 `~/quant_database`，本机实际路径只写在被忽略的 `config/local.toml` 或 `QUANT_DATA_ROOT`。所有被 Git 跟踪的代码、配置模板及文档共用同一份通用版本，不另行维护本机版 README 或 AGENTS.md。

```text
<data_root>/
  db/quant.duckdb          旧测试库经备份后重建为空库，不是新系统 catalog
  raw/、reports/、scripts/…  未纳入清理的历史原件保留，新系统不扫描
  parquet/market/daily/    指定旧 QMT Parquet 已清理，不作为正式来源
  warehouse_v1/
    raw/pandadata/         按接口、采集年月、批次保存不可变原始返回
    core/candidate/       按快照、表、业务年月保存跨股票 Parquet
    mart/candidate/       有限研究样本、动量及估值标签，不含训练模型
    models/               冻结模型、预测、回测和独立契约对照版本
    catalog.duckdb        批次、快照管理和显式文件查询视图
    state/                写入锁等运行状态
    reports/              本地质量及运行报告
```

## 运行

PandaData已获项目范围内的长期HTTP/API采集授权，普通下载、补采和验证不再逐次确认请求次数。仅允许固定官方网关`pandadata.pandaaiquant.com`，拒绝外部域名、异常端口和重定向；账号、密码及Token继续只在内存/安全本地配置中使用。默认可用官方HTTP；`--https-only`强制验证HTTPS且不回退，不关闭证书校验。

统一网络上限为240次/分钟、每日4GB；认证、失败及重试也计数。未知计费流量按HTTP体×2＋每请求4096字节估算，再预留100MB；这不是供应商实际扣量。旧单次30/64次、月度100次及全局7000次只保留历史计划和用量记录，不再阻断运行。执行命令仍需`--write`和明确任务范围；省略`--max-new-calls`不设次数上限，显式0仅复用缓存，正整数为可选运行控制。旧授权参数仅作兼容，无须提供。

复用 Conda `pandadata` 环境，先核对解释器。无需安装项目，可从项目目录执行：

```powershell
conda activate pandadata
python -c "import sys; print(sys.executable)"
python scripts/run_tests.py
python scripts/warehouse.py sample
python scripts/warehouse.py sample --write
python scripts/warehouse.py query --sql "SELECT stock_code, trade_date, close FROM candidate.daily_prices ORDER BY trade_date, stock_code LIMIT 10"
python scripts/warehouse.py query --sql "SELECT count(*) AS n FROM research.daily_prices"
```

`sample` 默认只展示计划，不联网、不创建数据目录。`--write` 才允许认证和写入新 warehouse；已完成请求校验哈希后复用。`--refresh` 明确创建新的 Raw 修订和候选快照，旧文件保留，失败可从已完成请求恢复。同一输入重复运行不会新增 Raw/Core 记录，但每次保留独立运行报告。

当前计划为普通上市股票 `000001.SZ` 与历史 ST、已退市股票 `002411.SZ`，共 12 个短窗口请求。具体日期仅是测试窗口，不是数据库历史起点。Raw 保留 SDK 返回的原字段与原值，并附加类型载荷和来源；它不等同于 HTTP 原始字节。

配置按显式 `--config`、`QUANT_CONFIG`、`config/local.toml`、模板顺序选择；`QUANT_DATA_ROOT` 覆盖数据根。凭据仅从 `PANDA_DATA_USERNAME`、`PANDA_DATA_PASSWORD` 或被忽略的本地 `[pandadata]` 配置读取。项目不自动加载 `.env`，不要把账号、密码、Token 写进模板或命令行。

新机器首次使用时，从 `config/settings.example.toml` 建立被忽略的 `config/local.toml`，仅在本地设置真实 `paths.data_root` 和必要凭据；已有本地配置应保留，不能用模板覆盖。配置不随 Git 分发，新聊天或独立工作树均须核验实际读取结果。不要使用 assume-unchanged 或 skip-worktree 隐藏文档差异。

2026-10-25实测REST HTTPS网关证书主机名不匹配；自2026-11-01起，依项目长期授权默认可使用官方HTTP，不修改SDK或本地配置。选择HTTPS时仍须正常校验证书。完全命中缓存时不登录或联网。传输细节见[环境说明](docs/environment.md)；旧验收记录中的一次性许可仅描述当时条件。

## 验收与研究边界

原Core-v1样本完成 Raw → Core → DuckDB；日线27行、证券观察2行、事件2行、日历19行、观察网格30行。该旧候选仍为 `UNVERIFIED`，未自动回写新量额/状态口径，`research.*` 视图保持为空。其 `candidate.universe` 只是观察网格；新六月T∪S候选见下方批量章节，也未宣称完整市场可信。

旧代码在可靠备份后移至本地归档。2026-10-25 后续清理仅重建旧测试库并删除指定旧 QMT Parquet，PandaData 仓库及其他数据保留；恢复方法、通用文件核验及待提交清单见[本次清理报告](docs/cleanup_report.md)。现有 Git 发布历史保留，提交和推送需当前任务授权。详细交付：

- [架构、分区及修订设计](docs/architecture.md)
- [字段数据字典与映射](docs/data_dictionary.md)
- [安全处理及恢复说明](docs/rebuild_safety.md)
- [待确认删除清单](docs/deletion_review.md)
- [真实采样与测试报告](docs/validation_report.md)
- [PandaData 已知研究约束](docs/pandadata_audit.md)
- [历史股票池、逐日状态与后复权接口复核](docs/pandadata_interface_review.md)
- [沪深股票池、收益样本及 Top4 口径](docs/shsz_research_dataset.md)
- [下一阶段全市场获取方案](docs/bulk_download_plan.md)
- [批量采集第一阶段及本地验收](docs/bulk_stage1.md)
- [批量API契约与可靠性独立复核](docs/bulk_api_review.md)
- [请求容量实测、推荐批次及新下载预算](docs/bulk_capacity_results.md)
- [六月全市场执行器、缓存复用与候选发布](docs/bulk_month_executor.md)
- [2023年6月实际采集、股票池差异与本地验收](docs/june_collection_acceptance.md)
- [通用月执行器、五月/七月计划与跨月Mart](docs/cross_month_pilot.md)
- [尚未解决的问题](docs/open_issues.md)

新增接口调查入口`python scripts/probe_interfaces.py`默认展示固定13项计划；`--write`才采集或复用审计Raw，按上述长期权限使用官方HTTP，不提供全市场下载。审计使用独立catalog，不改变现有样本Core。2026-10-25实测表明停牌并集能补回样本遗漏，但北交所和全历史完整性未通过；后复权量、昨收与OHLC存在口径差异，因子含未来区间信息，仍不能直接投入正式模型训练。

2026-10-27 沪深收益候选另见上方专题：同一后复权 close 计算动量与标签，不使用混口径昨收或后复权量，不把模型未使用的因子公告字段作为研究阻断项。候选数据保存在 `mart/candidate/sh_sz`，主 Core 不变。有限样本为 180 行，完整性、代码回填、量额单位及跨版本20日收益仍有明确限制。

```powershell
python scripts/research_sample.py plan
python scripts/research_sample.py build --legacy-run CACHED_RUN_ID
python scripts/research_sample.py build --legacy-run CACHED_RUN_ID --write
python scripts/research_sample.py query --manifest SAVED_MANIFEST --sql "SELECT label_status_20, count(*) FROM sample.dataset GROUP BY 1"
```

将CACHED_RUN_ID替换为本地已保存的PandaData审计运行标识，SAVED_MANIFEST使用构建返回路径。build仅使用经过哈希核验的缓存，不联网；不加`--write`不写输出。独立collect入口默认dry-run，采集与构建分开，真实采集使用项目长期权限。月度内容对象及快照保留旧版本，重复构建复用相同文件，不扫描所有历史快照。

## 月度批量试点

本轮七股覆盖2023年5—7月，六月历史T∪S候选5,028代码、20交易日；18次业务请求通过，任务及失败尝试的30次预算持久化。普通/后复权各413行，六月Mart140行；全部仍为candidate。普通量额经四个跨股票/年份独立样本核验，采用股/人民币元的候选映射，原Core未知口径不改变。具体证据、边界及整月2,872次新增请求估算见[第一阶段记录](docs/bulk_stage1.md)。

```powershell
python scripts/bulk_download.py --legacy-run CACHED_RUN_ID plan
python scripts/bulk_download.py --legacy-run CACHED_RUN_ID run --write --max-new-calls 0
python scripts/bulk_download.py --legacy-run CACHED_RUN_ID build --unit-evidence SAVED_UNIT_JSON
python scripts/bulk_download.py --legacy-run CACHED_RUN_ID build --write --unit-evidence SAVED_UNIT_JSON
python scripts/bulk_download.py query --sql "SELECT label_status_20, count(*) FROM pilot_mart.dataset GROUP BY 1"
```

此入口依赖本机已有、校验通过的2023年PandaData审计缓存，CACHED_RUN_ID须为实际本地运行标识；不随Git分发真实缓存。SAVED_UNIT_JSON为保存在本地reports中的独立HTTPS核验文件；省略它会保持标准量额未知。build和query均不联网；build不加 `--write` 只计算报告，整月计划只生成不执行。

run不加`--write`也是dry-run；上例显式0仅验证缓存恢复，不调用供应商。新增采集使用长期权限，HTTP不再需要额外开关；执行范围仍固定七股及既定日期，不能用此入口代替通用月执行器。

新任务管理位于 `warehouse_v1/state/bulk_stage1.duckdb`；Core与Mart分别位于 `core/bulk_candidate/pilot_202306` 和 `mart/candidate/bulk_202306`。只读查询入口校验选定清单及文件哈希；主catalog与旧数据不动。重复构建复用月分区，历史修订写新对象，失败不切换已发布候选指针。

## 请求效率与容量验证

2026-10-28独立容量试验新增28次业务请求，100/200/500/1000只月价格通过拆分核对，最大档重复及旧七股对照一致；两种状态的整月未筛选响应明确返回真假。下一候选计划推荐1000只/月价格、市场范围/月状态各一次，详见[实测和预算](docs/bulk_capacity_results.md)。1000是已测粒度，不是供应商上限；价格/状态的数据契约和研究准入不变。

```powershell
python scripts/bulk_download.py capacity-plan
python scripts/bulk_download.py capacity-report
python scripts/bulk_download.py capacity-run --write --max-new-calls 0
python scripts/bulk_download.py capacity-report --write
```

capacity-plan/report只读已有数据；report加--write才保存新证据报告。capacity-run需要--write，保留冻结capacity_202306_v1及持久用量，原30次规划数不再作为运行上限；已完成任务直接复用。2026-10-28的28次实测及当时授权条件保留为历史记录。

通用配置模板包含request_control和bulk_download；本地配置可采用更保守参数，不修改原凭据。月批次按显式日历限制在约2万证券日包络内，23天月份缩为869只；这是完整性验证包络，不是请求额度或服务端上限。共用网络台账执行上述240次/分钟、4GB保守流量及额外余量控制，串行、含认证，429/日限额暂停并持久化。任务/网络台账仍在原state目录，不迁移、不清零。

优化月计划保存在本地容量证据JSON，明确execution_authorized=false。现有run继续只服务原七股试点，capacity执行器只服务固定容量范围；两者均不会因测试成功自动下载剩余全市场。

## 六月全市场月执行器

独立month-plan/derive/run/build/query入口已接入既有缓存、恢复、统一节流和Parquet/DuckDB候选发布。详见[实际采集验收和查询命令](docs/june_collection_acceptance.md)。month-run默认dry-run；--write且--max-new-calls 0只复用缓存。旧14/100次计划数和哈希保留，但不再限制累计调用；单会话64次限制取消，每任务最多两次尝试、异常暂停和全部质量门保留。

六月冻结5,028代码、100,160证券日的普通/后复权及两种状态均已完整覆盖，保留research_ready=false；20日窗口缺失不补五月/七月。状态分母外11,300键已经互斥分类，UNKNOWN不升级为历史在市。冻结分母覆盖不等于真实市场全集穷尽；旧Raw、catalog、计划及七股快照保留。

## 通用历史月与跨月研究候选

`scripts/monthly_download.py`支持显式year/month，先取得当月日历和历史T∪S(true)，再冻结分母并复用原月价格执行、断点恢复和独立Core发布。每月独立campaign和持久用量统计，显式运行上限可另设，`--max-new-calls 0`仅重放缓存；`scripts/cross_month.py`只拼接显式Core版本，以市场日历计算过去5/10/20日与未来5/20日收益，保留特殊证券及缺失原因。

五月、七月已真实采集并发布独立Core候选，分别99,704/105,458证券日；两个边界覆盖六月全部5,028代码的独立后复权核验通过。新六月Mart保留100,160行，mom_20和label_20分别98,341/98,903个非空值，全部特征＋20日标签＋当前历史入场规则通过95,661行。仍为candidate，未训练XGBoost，未验证真实成交或历史PIT。详见[实际采集、查询、预算与限制](docs/may_july_collection_acceptance.md)；[原开发准备记录](docs/cross_month_pilot.md)保留。

## 多年度计划与收益标签V2

`scripts/history_download.py`在原月执行器之上提供2021-01—2026-10任务图、全局持久用量统计、暂停恢复、明确Core修订和相关边界/Mart失效处理。已有三个月Core和六月V1 Mart直接复用；开发阶段生成[70个月清单](docs/history_month_manifest.md)和代表月份方案，当时新增真实请求0，未启动67个月下载。现行权限按上方长期规则执行，原计划数值只保留作历史参考。

`scripts/labels_v2.py`新增独立开盘尝试/持仓事件候选：T+1开盘尝试、T+21计划退出，停牌不移动市场时钟；延迟退出、未知回收、ST和摘牌独立记录，V1的label_20及历史候选行不变。日线报价候选不当作真实成交，实际退出/终值须可信证据，当前六月实例两类真实回报均NULL。公式、字段、运行方式和准入限制见[调度及V2说明](docs/history_scheduler_and_labels_v2.md)。

2021年1/2月、2024年5/6月已完成真实发现，共36次业务请求；四个月两类状态均完整覆盖各自冻结候选键，但均含新旧代码并存的历史身份冲突，已在价格前暂停，未发布新Core。旧生命周期增补的来源身份格式复用缺陷已修复，277项离线测试通过。详见[代表月份发现、阻断与验收](docs/representative_pilots_acceptance.md)；不能据此启动剩余月份批量采集。

上述单例现已通过官方变码公告和四个月两代码独立价态证据核验：新派生池保留当时有效代码300114.SZ，吸收74个未来别名302132.SZ键，原池及Raw不改。四个月Core候选已发布，共345,301证券日，两组完整相邻月独立后复权核验通过；本轮新增90次业务请求，原全局台账累计126/7000。285项离线测试通过，仍不具备剩余63个月无人值守采集或正式研究准入条件。恢复方式、明确版本查询及限制见[历史代码单例修复与恢复验收](docs/identity_alias_recovery.md)。

## 后复权开盘收益与多周期研究

`scripts/open_returns.py`以明确Raw和基础Core建立open_post增量版本，复用原mom_5/10/20，统一计算T+1开盘至T+h+1开盘的后复权价格收益。horizons由配置控制，默认5/10/20、主周期20；一次实验只选一个目标，模型特征不含未来状态或标签。原V1/V2及已发布文件保留，延迟退出/终值等不再扩展为预测目标。

未来新月使用`history_download.py run --post-open`或`monthly_download.py plan --post-open`，在原持久账本中直接取得后复权open和close。旧字段计划不原地变更，已完成月份只补缺少的字段，旧快照不覆盖。字段验收、独立版本查询、迁移方式、样本和限制见[开盘收益与多周期验收](docs/post_open_returns.md)。该字段开发阶段未采集其余63个月，未训练XGBoost。

## 跨年真实采集与后续分批推进

2026-11-01已新增完成2025年2月、11月、12月及2026年1月、2月五个Core候选，共490,910证券日，普通/后复权/ST/停牌相对各自冻结候选池均100%覆盖。新请求直接含后复权open、close，增量open层复用同批Raw。2025年2月官方变码单例保留旧代码8日、新代码10日，仅吸收8个已证实的未来别名重复键；Raw及旧池不改。

已从原7个月扩展到12个月Core，余58个月按质量门分批推进，不全量无人值守启动。明确版本、独立open/close边界、请求/磁盘、零请求重放、历史保护及下一批安排见[历史跨年与代码切换验收](docs/history_boundary_collection.md)。当前仍为candidate，未新建Mart或训练模型，候选覆盖不证明历史市场全集穷尽。

## 2025年12月研究样本与连续历史采集

2026-11-02已零请求复用2025年11月至2026年2月的四个月Core，生成12月118,976行开盘收益Mart。mom_5/10/20有效118,272/117,970/117,494行，label_open_post_5/10/20有效118,452/118,376/118,390行；当前入场候选114,660行，同时具备全部动量及20日标签且符合入场规则113,556行。缺失、ST和停牌行保留，旧V1/V2含义与版本不变，未训练模型。

实际20日开盘窗口需要2025年11月3日至2026年2月2日，不能只选11—1月；全部标签端点及保守成熟时点已逐行核验。Jan1训练边界检查正确隔离98,743行未成熟的20日合资格样本。数据继续保持research_ready=false，历史PIT、真实成交/权益和池外UNKNOWN等限制保留；后续新月直接采集后复权open/close，逐月完成Core和独立相邻边界核验后继续推进连续数据。

随后新增2025年7—10月及2026年3—6月八个月Core，共854,000候选证券日；四类数据及后复权open相对各自明确分母完整，八个相邻边界open/close独立核验均零差异。累计20/70个月，最长连续段为2025年7月—2026年6月；余50个月逐批推进。2026年6月原池误含688287.SH官方摘牌日一个键，旧v2计划保持失败证据，独立v3按官方日期修订为109,327证券日，同证券此前七日及其他行保留。覆盖、缺失、请求、明确版本查询及金融限制见[本轮完整验收](docs/december_mart_and_continuous_history.md)。

## 2021—2026年连续历史与跨代码收益验收

2026-11-03补齐剩余50个月。原计划70个月连续覆盖2021年1月至2026年10月，69个相邻边界均有独立后复权open/close核验。月度覆盖率以各月冻结的历史候选池为分母。300114.SZ与302132.SZ使用经证实的稳定身份计算跨代码动量与收益，输出保留当日交易代码。2023年5—7月的派生版本去除61个重复别名键，原版本可按明确选择复现。

2021年1月、2025年2月、2026年1月和2026年10月的代表Mart均通过发布后的DuckDB查询及时间审计。当前数据适合按实际标签成熟时间切分的探索性价格预测，所有发布保持`research_ready=false`。逐月覆盖、边界NULL、真实请求、磁盘占用和复现命令见[连续历史与稳定身份收益验收](docs/history_continuity_and_identity_returns.md)。

## 机器学习价格预测基线

`scripts/ml_baseline.py build` 从明确验收版本构建70个月的候选Mart，`train` 使用固定时序切分训练20日开盘价格收益回归，并与20日动量排序比较。实验使用独立的本地模型目录。复现命令、数据限制与样本外结果见[20日开盘价格收益预测基线](docs/xgboost_open20_baseline.md)。

`scripts/top4_review.py` 使用显式的既有实验清单及SHA重放冻结模型，与正向、反向、等权动量和无信号等权四股对照。回测输出为基于后复权价格的候选经济收益。运行方式、成交限制和结果见[Top4组合复核](docs/top4_economic_review.md)。

`scripts/identity_audit.py` 按冻结清单扫描70个月证券身份并独立复算已知变码窗口。另可指定有证据的生命周期文件，生成只修订NULL标签原因的独立补丁。 [历史证券身份完整性审计](docs/history_security_identity_audit.md)

`scripts/top4_attribution.py` 从冻结回测和官方生命周期证据重建逐笔损益，并检查排名尾部和候选量价因子。 [Top4逐笔亏损归因](docs/top4_loss_attribution.md)

### 回测时序与研究契约对照

`scripts/backtest_contract.py` 直接复用冻结的全预测池，无须重训或下载。显式配置见 [A/B/C配置](config/backtest_contract_abc.json)，口径及结果见[回测契约校正](docs/backtest_contract_correction.md)。A保留旧规则，B仅移除开盘的当天最终成交量否决，C仅在B上改用固定稳定身份哈希处理精确同分；均保留基础成本及全部21相位。

下列变量须指定为所选本地清单及其已记录SHA；本轮可直接复制的变量定义见[固定输入命令](docs/backtest_contract_correction.md#本轮固定输入命令)。三个操作按需独立执行。

```powershell
python scripts/backtest_contract.py compare --review $frozenReview --review-sha $reviewDigest --facts $officialFacts --facts-sha $factsDigest
python scripts/backtest_contract.py verify-legacy --review $frozenReview --review-sha $reviewDigest --facts $officialFacts --facts-sha $factsDigest
python scripts/backtest_contract.py inspect --manifest $comparison --manifest-sha $comparisonDigest
```

`verify-legacy`在内存中校验并装载原Git执行模块、复用原预测，核对原环境和账本；`compare`用新代码生成独立结果；`inspect`只核对已发布结果与绑定来源，不要求当前源码或采集推荐版本等于历史版本。输入路径来自所选清单，SHA须明确提供，不自动挑选最新版本。新结果只在计算和验收完成后发布于`warehouse_v1/models/backtest_contract_v1/run-*/comparison.json`，旧文件不变。V0.1.1仍展示旧Top4，新契约先经命令行和结构化产物查询。

### 配置驱动的量价实验

`scripts/experiment.py`在同一冻结来源上支持3、4、5个显式特征，执行方案校验、预注册、月度特征复用、训练、全池预测、评价及C契约回测。固定四组方案见[配置](config/price_volume_experiment_v1.json)，设计及修订见[预注册记录](docs/price_volume_experiment_design.md)，结果和可直接运行的读取命令见[四组对照](docs/price_volume_experiments.md)。未知字段、未支持的金融约定、缺少来源和未通过M0对账均报错。

```powershell
# 使用已核实的pandadata环境及原隔离研究依赖；不安装或升级。
$env:PYTHONPATH = '.tmp/ml_baseline_deps'
$experimentPlan = 'config/price_volume_experiment_v1.json'
python scripts/experiment.py validate --plan $experimentPlan
python scripts/experiment.py register --plan $experimentPlan
python scripts/experiment.py features --plan $experimentPlan
# auditPath/auditDigest取上一条命令返回的明确清单及SHA，不自动选最新版本。
python scripts/experiment.py run --plan $experimentPlan --feature-audit $auditPath $auditDigest
python scripts/experiment.py inspect --manifest $experimentManifest --manifest-sha $experimentDigest
# 对照必须显式提供方案中的全部实验，不能只选表现最好的模型。
python scripts/experiment.py compare --plan $experimentPlan --experiment $m0 $h0 --experiment $m1 $h1 --experiment $m2 $h2 --experiment $m3 $h3
```

`run`默认按方案顺序运行全部模型，也可先`--model M0`，再以`--baseline-run $m0 $h0`运行指定扩展模型。所有操作禁止网络请求；新结果只发布到独立`models/price_volume_experiments_v1/`，完整分数和模型留在本地数据根，不纳入Git。当前工作台仍读取旧基线和旧Top4清单；新四组结果先通过上述CLI和报告查看，不替换旧页面数据。

### 固定季度更新与预测留档

同一入口的schema 2支持M0/M1各自的静态和季度扩展训练，静态直接引用首次季度模型；预测拼接后运行完整连续账户和全局21相位。[固定设计](docs/quarterly_experiment_design.md)、[配置](config/quarterly_experiment_v1.json)、[研究报告及复现命令](docs/quarterly_experiments.md)和[追加式留档](docs/prediction_archive.md)分别保存方法、结果和使用说明。旧schema 1及固定A/B/C入口保留约束。

```powershell
$env:PYTHONPATH = 'src;.tmp/ml_baseline_deps'
$experimentPlan = 'config/quarterly_experiment_v1.json'
python scripts/experiment.py validate --plan $experimentPlan
python scripts/experiment.py register --plan $experimentPlan
python scripts/experiment.py features --plan $experimentPlan
# 使用上一步返回的auditPath和auditDigest；一次执行固定四格。
python scripts/experiment.py run --plan $experimentPlan --feature-audit $auditPath $auditDigest
python scripts/experiment.py compare --plan $experimentPlan --experiment $experimentManifest $experimentDigest
python scripts/prediction_archive.py inspect
```

季度版本发布在独立`models/quarterly_experiments_v1/`，预测记录在`reports/prediction_archive_v1/`。历史模拟与迟生成记录不能标成真实前瞻；真实前瞻尚未启动，决策前增量快照是近期独立任务。工作台「新版实验与组合」按类型读取两类新清单；旧模型和旧回测页面不切换解释口径。

## 本地研究工作台

在仓库根目录运行下列命令。已有前端虚拟环境时只需执行最后一行。数据路径继续使用 `config/local.toml` 或 `QUANT_DATA_ROOT`。

```powershell
python -m venv .tmp/workbench-venv
.\.tmp\workbench-venv\Scripts\python.exe -m pip install -e ".[workbench]"
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\workbench.ps1 -Action InstallShortcuts
```

双击桌面的 **Quant Research Workbench**。启动器等待 [本地工作台](http://127.0.0.1:8501) 就绪后打开默认浏览器。再次双击会复用已确认的工作台。双击 **Quant Research Workbench - Stop** 关闭本启动器创建的进程。命令行可运行上面的脚本并把 `-Action` 改为 `Start` 或 `Stop`。

- 找不到虚拟环境或依赖时，按上述安装命令检查现有环境。启动器不会安装软件。失败详情在 `.tmp/workbench-launcher/`。
- 8501 被占用时，先确认提示中的程序。手动运行工作台时，可使用 `streamlit run (Resolve-Path .\ui\app.py).Path --server.address 127.0.0.1 --server.port 8501`，便于启动器用绝对路径识别本项目。旧的相对路径实例请在原终端按 Ctrl+C 关闭，再双击桌面快捷方式。
- 若 Windows 为该快捷方式提供「固定到任务栏」，可右键选择。Windows 11 中可能需要先选「显示更多选项」。固定后点一次确认它打开工作台。 [Microsoft 任务栏帮助](https://support.microsoft.com/en-us/windows/experience/personalization/customize-the-taskbar-in-windows)
- 移动项目后，先移走指向旧位置的同名桌面快捷方式，再从新位置执行 `InstallShortcuts`。

V0.1.1 默认使用「简洁研究模式」，先看页面摘要和核心图表。侧栏切换「专业分析模式」可展开统计详情、查看完整表格字段；两种模式的数据、计算与导出相同。版本筛选位于「高级设置」，完整哈希和字段解释位于页尾「技术来源与金融口径」。

日常研究从侧栏 **研究任务** 开始：新建或导入 JSON 提案，选择所需因子、填写资料和假设；进入 **因子登记与诊断**，选择冻结来源、分段和信号日期，点击「启动单因子诊断」。已完成报告可直接重看、切换因子和导出 CSV。点击「继续查看同源模型增量与组合」，比较模型排序、Top4报价收益和全部21相位的成本后账户。新增记录、待审核公式和诊断统计只保存在本机 `.quant-workbench/`；浏览、筛选和保存不会启动研究计算。缺少旧XGBoost清单时，独立研究任务仍可使用。

等价 CLI 为 `python scripts/research.py sources`、`import --proposal <提案.json>`、`export --research-id <研究ID>`、`diagnose --research-id <研究ID> --source quarterly_v1 --factor realized_vol_20 --start 2025-01-01 --end 2025-01-31` 和 `report --job-id <诊断ID>`（子命令均接在 `python scripts/research.py` 后）。提案格式、数据边界、真实验收与失败恢复见[研究工作流说明](docs/research_workflow.md)。

切换到「策略回测实验室」，选 XGBoost、相位 0，在「研究参数与成交假设」中选择基础成本与成交约束，可直接查看 2025-03-11 调仓。曲线点选会联动当日账本，交易表选行后可进入个股。摘要使用完整冻结区间，顶部日期只筛选曲线与明细；TopN 价格收益诊断不代表模拟账户收益。

侧栏「保存与恢复研究视图」保存当前页面和筛选条件，在研究记录页选择「常用视图」恢复。个人记录保存于 `.quant-workbench/`。导出时使用表格下方「导出当前表格 CSV」，保留原字段、完整精度及版本哈希。更新代码后如仍显示旧界面，先用桌面 Stop 快捷方式关闭，再重新启动并刷新浏览器。数据来源、页面能力及验收见[工作台设计](docs/workbench.md)。
