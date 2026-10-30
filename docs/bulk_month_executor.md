# 2023年6月全市场月执行器与本地验收

本文保留v1执行器及2026-10-29零请求验收记录。2026-10-30已另建100次预算v2计划，完成真实采集；最新结果及查询方式见[六月采集验收](june_collection_acceptance.md)。下文14次是旧冻结版本，不能原地改预算或复用其哈希冒充v2。

2026-10-29，代码基线407926a。范围只有六月沪深普通A股候选池，包含已有历史退市和代码身份警报。本轮开发、离线故障测试和已有缓存复用，不发送新的认证或业务请求，不采集剩余4,028代码，不自动提交或推送。

## 入口和输入

`bulk_month.py`冻结来源/任务/预算和缓存；`bulk_month_runner.py`复用容量执行器的单任务Raw保存、尝试计数、重试窗口与恢复路径，补入月度范围、独立核验和持久拆批树；`bulk_month_dataset.py`只读构建覆盖矩阵和Core；`bulk_month_storage.py`复用已有内容寻址月分区和DuckDB事务发布。旧七股、容量预算和主catalog不迁移。

输入为已发布历史T∪S候选池、已校验2023年SH日历、容量证据和原单位验收。计划冻结来源发布ID/清单哈希、日历证据、Raw批次/哈希、每个业务参数、预期来源、单位和策略版本。读回发现变化即停止，不选择“最新Raw”代替冻结批次。

下面使用配置数据根的路径变量，实际文件保存在本地，不把真实股票清单或Raw纳入Git：

```powershell
conda activate pandadata
# 将三个变量设为配置数据根下已保存的具体文件/缓存标识。
$capacityEvidence = '<data_root>/warehouse_v1/reports/bulk_capacity_evidence_<hash>.json'
$calendarRun = '<已有日历缓存运行标识>'
$monthPlan = '<data_root>/warehouse_v1/reports/june_month_plan_<hash>.json'
python scripts/bulk_download.py --legacy-run $calendarRun month-plan --capacity-evidence $capacityEvidence
python scripts/bulk_download.py --legacy-run $calendarRun month-plan --capacity-evidence $capacityEvidence --write
python scripts/bulk_download.py month-run --plan $monthPlan
python scripts/bulk_download.py month-run --plan $monthPlan --write --max-new-calls 0
python scripts/bulk_download.py month-build --plan $monthPlan --write-report
```

month-plan默认只读，--write才保存新的不可变计划；month-run默认dry-run，--write且新增上限0只写本轮独立台账/运行报告，完全不登录。month-build默认内存构建诊断，--write-report保存完整覆盖率JSON，包含全部缺键；--write仅在完整性及金融质量门通过后发布Core，否则保存诊断、退出码2，不创建部分候选发布。

下一轮取得真实采集授权后才可使用`month-run --plan $monthPlan --write --authorize-new-requests --max-new-calls 14`；HTTP还须针对该轮明确授权及`--allow-http-this-run`。默认HTTPS和证书验证不变。计划中的execution_authorized=false不随落盘变为授权，命令参数只是执行防误触边界。

采集及核验通过后：

```powershell
python scripts/bulk_download.py month-build --plan $monthPlan --write
python scripts/bulk_download.py month-query --sql "SELECT trade_date, historical_candidate_stock_count, actual_plain_security_days, actual_post_security_days FROM june_core.coverage ORDER BY trade_date"
python scripts/bulk_download.py month-query --sql "SELECT count(*) n FROM june_core.daily_prices p JOIN june_core.adjusted_close a USING(stock_code,trade_date)"
```

## 实际缓存复用

本地正式计划指纹为`1df5eb930cf9abb40d23e5d42f6014839e37d44ef1b9cf023509b99d085f05e7`。对应reports/june_month_plan_<指纹>.json，包含每批完整股票列表和任务ID。来源容量证据指纹为a8ae5e91b91c6df3f7bd65b0507ab44a16d9b52e040eb793cd2073fd7b0e2e59。

| 用途 | 冻结Raw批次 | 原响应行 | 本轮用途 |
| --- | --- | ---: | --- |
| 普通六月1000代码 | 5b1a7156c1f34c40abfa367a8f207fe9 | 19,955 | 直接引用原Raw及哈希 |
| 后复权六月1000代码 | 81b107db47de478daa4f4a295606c491 | 19,955 | 只使用close，不混普通价量 |
| 市场整月未筛选停牌 | 4364b8f216a7434690c3fc87c843829e | 111,460 | 对100,160候选键使用显式真假 |
| 市场整月未筛选ST | 5bd42e78d8ca4325b7c3e04acd488bd6 | 111,460 | 对100,160候选键使用显式真假 |

两次缓存运行均为4项COMPLETED、12项PENDING，六月campaign已用0/14。没有复制Raw文件、重新认证或发送业务请求；旧容量28/30及旧试点18/30不变。状态每接口分母外11,300键继续只保留Raw和诊断，不加入历史在市集合。

## 正式执行清单和停止条件

| 角色 | 业务日期/字段 | 数量 | 新业务请求 |
| --- | --- | --- | ---: |
| 主体普通行情 | 20230601—20230630，普通全字段，indicator=''、st=True | 4批×1000＋1批×28代码 | 5 |
| 主体后复权 | 同月，仅symbol/date/close，indicator=''、st=True | 与普通相同的4,028代码 | 5 |
| 独立小批核验 | 同月，普通/后复权各取每主体批10个代码 | 50代码/接口，逐键逐值比对 | 2 |
| 失败、重试或拆批增量 | 失败也计数，不与上述请求重复计算 | 全campaign剩余余量 | 2 |
| **总上限** | 独立campaign，跨重启不重置 | **正常12次，最多14次** | **14** |

不新增状态、历史名单、日历或五月/七月价格请求；不使用旧campaign剩余额度。1000只×20日为验证包络，不是供应商上限。失败/重试/断连后的未知结果均按持久reserve保守计数，每任务最多两次远程尝试。

容量类缺键、超时或响应体上限可拆为500、250等，子任务与边先于子请求落盘；父Raw原样留存。组合全部合格后父任务可标COMPLETED，quality明确resolution=children，构建只选有效叶子，不把失败父Raw重复并入。某批失败会持久下调后续批次上限；预算不足以完成全部拆批时保留进度并停止，不能承诺14次足够处理任意失败。主体阶段保留尚未完成的独立核验额度。

负价、非有限值、OHLC异常、重复键、量额隐含均价异常、行情/停牌冲突、独立值差异及缓存哈希不符均停止或阻断发布，不按容量问题盲目重试。鉴权/权限错误停止；429、客户端分钟/日限额保留冷却和retry_at并停止当前运行。继续执行必须仍在同一冻结预算、来源和时间窗口内。

## 流量预算

统一网络控制仍为串行120次/分钟、每日4,000,000,000字节HTTP体预算、100,000,000字节外部余量、单响应64MiB、至少60秒限流冷却。认证也计入共用网络额度，独立于14次业务预算；本轮没有认证。

根据容量阶段1000代码的压缩形状，10次主体＋2次小批核验预计新增HTTP体2,775,161字节（约2.65MiB）、Raw Parquet6,279,172字节（约5.99MiB）。小批发送体按已测大批体积保守预留；认证、失败及重试另计，每个实际网络响应先预留64MiB，未知传输不因重启退款。这些是测量形状推算，不是本轮流量实测，也不是已核实的账户计费量。供应商扣量/日界仍需账户页面对账；其他工具未共用台账时不掌握账户全局余量。

## 当前覆盖和金融边界

本轮覆盖报告保存在reports/june_month_coverage_<内容指纹>.json，具体文件见最终验收说明；历史诊断版本保留。

- 历史候选代码并集5,028、20交易日、100,160证券日；每天候选数量和实际普通/后复权数量均逐日输出，不能按5,028×20补齐。
- 当前普通、后复权分别19,955键，尚缺各80,205键；它们属于未采集范围，不算已发现的供应商漏数。两种状态相对候选分母各100%覆盖。
- 报告单列awaiting_download_key_counts、failed_or_unknown_request_missing_key_counts及完整unexplained_missing_keys，区分尚未调用、已失败/结果未知和已有响应之后的不明缺行，不能把本轮未下载范围报告为供应商静默截断。
- 当前缓存重复、异常量价、行情/停牌冲突均0。已知002411.SZ的普通/后复权各20/20键；这只是已有证据支持的后来退市集合，不代表已掌握所有后来退市证券。
- 302132.SZ的20个历史身份警报行保留并标记；不合并成另一个代码，不删除困难样本，不用事后信息改变候选分母。全历史身份、退市终值和PIT研究准入仍未完成。
- universe的刷新状态值与其Raw批次/观察时间成套更新，原池旧状态及来源保存在source_*字段；新增回归曾复现“新状态仍挂旧来源”的错误并已修正，不改写原候选池文件。
- 普通OHLC、原生量额和已有限验收的volume_shares/amount_cny分开保存；异常标准值为未知，阻断发布。后复权只保留close_post。单位证据仍限sample_cross_checked_candidate_only。
- Core窗口表保留100,160行，mom_20/label_20全部NULL，原因分别为missing_pre_june_history和missing_post_june_history；不为窗口拉取五月/七月，也不删行。

coverage的分母是冻结历史T∪S，不证明供应商真实市场全集没有遗漏。所有输出research_ready=false。当前程序确认拒绝部分候选发布，尚未创建全市场六月Core快照，DuckDB真实完整查询需下一轮完成采集后才可提供。

## 存储与验收

新增独立state/june_market_202306_v1.duckdb，month_plans固定计划，campaigns/api_attempts管理14次预算，month_edges/运行批次上限持久恢复，month_checks留失败父证据、子组合和独立核验。计划和覆盖率/运行报告使用不可变新文件；旧518个数据文件作为本轮保护基线。

通过全部门后，Core写入core/bulk_candidate/june_market_202306的六张月表：daily_prices、adjusted_close、status_daily、universe、coverage、window_status。DuckDB只在这个新catalog内，以一个事务更新june_core视图和当前候选指针；旧分区、清单和发布均保留。查询逐清单验文件哈希，不扫描其他快照，支持指定旧publication_id。没有Mart/正式研究发布。

最终完整套件175项通过（原149＋新增26），144.270秒，socket联网已阻断。新增离线用例覆盖完整合成执行、缓存零调用、冻结来源、14次预算和独立校验余量、Raw/子任务中断恢复、1000→500→250、行情/状态/单位异常、True名单缺失不填false、状态值与来源成套更新、独立核验差异、限流/日限额延期、尝试上限、Parquet幂等、JSON中断和DuckDB事务回滚。最终真实缓存计划/两次0调用重放/内存构建及拒绝部分发布验收共57.203秒；没有为通过率删除原测试。合成通过不替代剩余4,028代码的真实返回验收。

## 下一轮需要授权

执行器已具备六月有界采集和候选发布路径；开始前仍需用户验收本轮，并明确授权这个冻结清单的最多14次新增业务请求（失败/重试含在内）、对应安全传输；如仍需HTTP，必须重新明确许可。同步核对账户可用流量/计费口径。若实际无法在预算内完成或质量门失败，报告剩余任务和原因，等待新的具体范围/预算，不自动扩大。
