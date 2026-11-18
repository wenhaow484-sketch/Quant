# 历史采集与冻结回放命令

各阶段的当时状态和参数供复核原版本。当前研究入口见[项目首页](../README.md)。

## 月度批量试点

本轮七股覆盖2023年5—7月，六月历史T∪S候选5,028代码、20交易日；18次业务请求通过，任务及失败尝试的30次预算持久化。普通/后复权各413行，六月Mart140行；全部仍为candidate。普通量额经四个跨股票/年份独立样本核验，采用股/人民币元的候选映射，原Core未知口径不改变。具体证据、边界及整月2,872次新增请求估算见[第一阶段记录](bulk_stage1.md)。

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

2026-10-28独立容量试验新增28次业务请求，100/200/500/1000只月价格通过拆分核对，最大档重复及旧七股对照一致；两种状态的整月未筛选响应明确返回真假。下一候选计划推荐1000只/月价格、市场范围/月状态各一次，详见[实测和预算](bulk_capacity_results.md)。1000是已测粒度，不是供应商上限；价格/状态的数据契约和研究准入不变。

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

独立month-plan/derive/run/build/query入口已接入既有缓存、恢复、统一节流和Parquet/DuckDB候选发布。详见[实际采集验收和查询命令](june_collection_acceptance.md)。month-run默认dry-run；--write且--max-new-calls 0只复用缓存。旧14/100次计划数和哈希保留，但不再限制累计调用；单会话64次限制取消，每任务最多两次尝试、异常暂停和全部质量门保留。

六月冻结5,028代码、100,160证券日的普通/后复权及两种状态均已完整覆盖，保留research_ready=false；20日窗口缺失不补五月/七月。状态分母外11,300键已经互斥分类，UNKNOWN不升级为历史在市。冻结分母覆盖不等于真实市场全集穷尽；旧Raw、catalog、计划及七股快照保留。

## 通用历史月与跨月研究候选

`scripts/monthly_download.py`支持显式year/month，先取得当月日历和历史T∪S(true)，再冻结分母并复用原月价格执行、断点恢复和独立Core发布。每月独立campaign和持久用量统计，显式运行上限可另设，`--max-new-calls 0`仅重放缓存；`scripts/cross_month.py`只拼接显式Core版本，以市场日历计算过去5/10/20日与未来5/20日收益，保留特殊证券及缺失原因。

五月、七月已真实采集并发布独立Core候选，分别99,704/105,458证券日；两个边界覆盖六月全部5,028代码的独立后复权核验通过。新六月Mart保留100,160行，mom_20和label_20分别98,341/98,903个非空值，全部特征＋20日标签＋当前历史入场规则通过95,661行。仍为candidate，未训练XGBoost，未验证真实成交或历史PIT。详见[实际采集、查询、预算与限制](may_july_collection_acceptance.md)；[原开发准备记录](cross_month_pilot.md)保留。

## 多年度计划与收益标签V2

`scripts/history_download.py`在原月执行器之上提供2021-01—2026-10任务图、全局持久用量统计、暂停恢复、明确Core修订和相关边界/Mart失效处理。已有三个月Core和六月V1 Mart直接复用；开发阶段生成[70个月清单](history_month_manifest.md)和代表月份方案，当时新增真实请求0，未启动67个月下载。现行权限按上方长期规则执行，原计划数值只保留作历史参考。

`scripts/labels_v2.py`新增独立开盘尝试/持仓事件候选：T+1开盘尝试、T+21计划退出，停牌不移动市场时钟；延迟退出、未知回收、ST和摘牌独立记录，V1的label_20及历史候选行不变。日线报价候选不当作真实成交，实际退出/终值须可信证据，当前六月实例两类真实回报均NULL。公式、字段、运行方式和准入限制见[调度及V2说明](history_scheduler_and_labels_v2.md)。

2021年1/2月、2024年5/6月已完成真实发现，共36次业务请求；四个月两类状态均完整覆盖各自冻结候选键，但均含新旧代码并存的历史身份冲突，已在价格前暂停，未发布新Core。旧生命周期增补的来源身份格式复用缺陷已修复，277项离线测试通过。详见[代表月份发现、阻断与验收](representative_pilots_acceptance.md)；不能据此启动剩余月份批量采集。

上述单例现已通过官方变码公告和四个月两代码独立价态证据核验：新派生池保留当时有效代码300114.SZ，吸收74个未来别名302132.SZ键，原池及Raw不改。四个月Core候选已发布，共345,301证券日，两组完整相邻月独立后复权核验通过；本轮新增90次业务请求，原全局台账累计126/7000。285项离线测试通过，仍不具备剩余63个月无人值守采集或正式研究准入条件。恢复方式、明确版本查询及限制见[历史代码单例修复与恢复验收](identity_alias_recovery.md)。

## 后复权开盘收益与多周期研究

`scripts/open_returns.py`以明确Raw和基础Core建立open_post增量版本，复用原mom_5/10/20，统一计算T+1开盘至T+h+1开盘的后复权价格收益。horizons由配置控制，默认5/10/20、主周期20；一次实验只选一个目标，模型特征不含未来状态或标签。原V1/V2及已发布文件保留，延迟退出/终值等不再扩展为预测目标。

未来新月使用`history_download.py run --post-open`或`monthly_download.py plan --post-open`，在原持久账本中直接取得后复权open和close。旧字段计划不原地变更，已完成月份只补缺少的字段，旧快照不覆盖。字段验收、独立版本查询、迁移方式、样本和限制见[开盘收益与多周期验收](post_open_returns.md)。该字段开发阶段未采集其余63个月，未训练XGBoost。

## 跨年真实采集与后续分批推进

2026-11-01已新增完成2025年2月、11月、12月及2026年1月、2月五个Core候选，共490,910证券日，普通/后复权/ST/停牌相对各自冻结候选池均100%覆盖。新请求直接含后复权open、close，增量open层复用同批Raw。2025年2月官方变码单例保留旧代码8日、新代码10日，仅吸收8个已证实的未来别名重复键；Raw及旧池不改。

已从原7个月扩展到12个月Core，余58个月按质量门分批推进，不全量无人值守启动。明确版本、独立open/close边界、请求/磁盘、零请求重放、历史保护及下一批安排见[历史跨年与代码切换验收](history_boundary_collection.md)。当前仍为candidate，未新建Mart或训练模型，候选覆盖不证明历史市场全集穷尽。

## 2025年12月研究样本与连续历史采集

2026-11-02已零请求复用2025年11月至2026年2月的四个月Core，生成12月118,976行开盘收益Mart。mom_5/10/20有效118,272/117,970/117,494行，label_open_post_5/10/20有效118,452/118,376/118,390行；当前入场候选114,660行，同时具备全部动量及20日标签且符合入场规则113,556行。缺失、ST和停牌行保留，旧V1/V2含义与版本不变，未训练模型。

实际20日开盘窗口需要2025年11月3日至2026年2月2日，不能只选11—1月；全部标签端点及保守成熟时点已逐行核验。Jan1训练边界检查正确隔离98,743行未成熟的20日合资格样本。数据继续保持research_ready=false，历史PIT、真实成交/权益和池外UNKNOWN等限制保留；后续新月直接采集后复权open/close，逐月完成Core和独立相邻边界核验后继续推进连续数据。

随后新增2025年7—10月及2026年3—6月八个月Core，共854,000候选证券日；四类数据及后复权open相对各自明确分母完整，八个相邻边界open/close独立核验均零差异。累计20/70个月，最长连续段为2025年7月—2026年6月；余50个月逐批推进。2026年6月原池误含688287.SH官方摘牌日一个键，旧v2计划保持失败证据，独立v3按官方日期修订为109,327证券日，同证券此前七日及其他行保留。覆盖、缺失、请求、明确版本查询及金融限制见[本轮完整验收](december_mart_and_continuous_history.md)。

## 2021—2026年连续历史与跨代码收益验收

2026-11-03补齐剩余50个月。原计划70个月连续覆盖2021年1月至2026年10月，69个相邻边界均有独立后复权open/close核验。月度覆盖率以各月冻结的历史候选池为分母。300114.SZ与302132.SZ使用经证实的稳定身份计算跨代码动量与收益，输出保留当日交易代码。2023年5—7月的派生版本去除61个重复别名键，原版本可按明确选择复现。

2021年1月、2025年2月、2026年1月和2026年10月的代表Mart均通过发布后的DuckDB查询及时间审计。当前数据适合按实际标签成熟时间切分的探索性价格预测，所有发布保持`research_ready=false`。逐月覆盖、边界NULL、真实请求、磁盘占用和复现命令见[连续历史与稳定身份收益验收](history_continuity_and_identity_returns.md)。

## 机器学习价格预测基线

`scripts/ml_baseline.py build` 从明确验收版本构建70个月的候选Mart，`train` 使用固定时序切分训练20日开盘价格收益回归，并与20日动量排序比较。实验使用独立的本地模型目录。复现命令、数据限制与样本外结果见[20日开盘价格收益预测基线](xgboost_open20_baseline.md)。

`scripts/top4_review.py` 使用显式的既有实验清单及SHA重放冻结模型，与正向、反向、等权动量和无信号等权四股对照。回测输出为基于后复权价格的候选经济收益。运行方式、成交限制和结果见[Top4组合复核](top4_economic_review.md)。

`scripts/identity_audit.py` 按冻结清单扫描70个月证券身份并独立复算已知变码窗口。另可指定有证据的生命周期文件，生成只修订NULL标签原因的独立补丁。 [历史证券身份完整性审计](history_security_identity_audit.md)

`scripts/top4_attribution.py` 从冻结回测和官方生命周期证据重建逐笔损益，并检查排名尾部和候选量价因子。 [Top4逐笔亏损归因](top4_loss_attribution.md)

### 回测时序与研究契约对照

`scripts/backtest_contract.py` 直接复用冻结的全预测池，无须重训或下载。显式配置见 [A/B/C配置](../config/backtest_contract_abc.json)，口径及结果见[回测契约校正](backtest_contract_correction.md)。A保留旧规则，B仅移除开盘的当天最终成交量否决，C仅在B上改用固定稳定身份哈希处理精确同分；均保留基础成本及全部21相位。

下列变量须指定为所选本地清单及其已记录SHA；本轮可直接复制的变量定义见[固定输入命令](backtest_contract_correction.md#本轮固定输入命令)。三个操作按需独立执行。

```powershell
python scripts/backtest_contract.py compare --review $frozenReview --review-sha $reviewDigest --facts $officialFacts --facts-sha $factsDigest
python scripts/backtest_contract.py verify-legacy --review $frozenReview --review-sha $reviewDigest --facts $officialFacts --facts-sha $factsDigest
python scripts/backtest_contract.py inspect --manifest $comparison --manifest-sha $comparisonDigest
```

`verify-legacy`在内存中校验并装载原Git执行模块、复用原预测，核对原环境和账本；`compare`用新代码生成独立结果；`inspect`只核对已发布结果与绑定来源，不要求当前源码或采集推荐版本等于历史版本。输入路径来自所选清单，SHA须明确提供，不自动挑选最新版本。新结果只在计算和验收完成后发布于`warehouse_v1/models/backtest_contract_v1/run-*/comparison.json`，旧文件不变。V0.1.1仍展示旧Top4，新契约先经命令行和结构化产物查询。

### 配置驱动的量价实验

`scripts/experiment.py`在同一冻结来源上支持3、4、5个显式特征，执行方案校验、预注册、月度特征复用、训练、全池预测、评价及C契约回测。固定四组方案见[配置](../config/price_volume_experiment_v1.json)，设计及修订见[预注册记录](price_volume_experiment_design.md)，结果和可直接运行的读取命令见[四组对照](price_volume_experiments.md)。未知字段、未支持的金融约定、缺少来源和未通过M0对账均报错。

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

`run` 默认按方案顺序运行全部模型，也可先 `--model M0`，再以 `--baseline-run $m0 $h0` 运行指定扩展模型。新结果独立发布到 `models/price_volume_experiments_v1/`，完整分数和模型留在本地。已冻结的四组结果可以在工作台的模型研究及历史回测页查看。

### 固定季度更新与预测留档

同一入口的schema 2支持M0/M1各自的静态和季度扩展训练，静态直接引用首次季度模型；预测拼接后运行完整连续账户和全局21相位。[固定设计](quarterly_experiment_design.md)、[配置](../config/quarterly_experiment_v1.json)、[研究报告及复现命令](quarterly_experiments.md)和[追加式留档](prediction_archive.md)分别保存方法、结果和使用说明。旧schema 1及固定A/B/C入口保留约束。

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

季度版本发布在独立 `models/quarterly_experiments_v1/`，预测记录在 `reports/prediction_archive_v1/`。三动量真实前瞻已开始留档，首笔预测在 2026 年 11 月 19 日开盘前提交。工作台的模型研究及历史回测页可选择静态量价或季度实验。
