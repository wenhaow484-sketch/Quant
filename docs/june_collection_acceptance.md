# 2023年6月实际采集与候选数据库验收

2026-10-30，开发基线1c9ce30。本轮只采集冻结的六月沪深普通A股，保留相关退市证券；没有下载五月/七月价格、扩展2021—2026历史、训练模型或运行正式回测。数据和证据留在配置数据根，本文只保留必要的汇总、口径与复现方法。

## 股票池差异

两份旧Raw状态响应均为111,460行，即5,573代码×20个交易日。逐日代码集合完全相同，没有重复业务键。相对冻结T∪S(true)的100,160证券日，两接口均多11,300键，涉及585代码；额外键集合完全一致，停牌/ST都为False 11,300、True 0、NULL 0。所有冻结键的两种状态均有明确值。

585不是简单的5,573−5,028：其中545代码在整月候选池都没有，贡献10,900条；另40代码在月内只有部分日期进入候选池，贡献其余400条。额外证券日不能直接除以20当作遗漏股票数量。

互斥归因结果如下，UNKNOWN不当作正常上市或确认遗漏：

| 分类 | 证券日 | 不同代码 | 证据与含义 |
| --- | ---: | ---: | --- |
| 已证实上市前 | 1,146 | 69 | 已保存交易所新上市表/上市公告及发行人公告；含后续月份IPO |
| 已证实摘牌后 | 40 | 6 | 000150、000540、600242、600466、600532、600781的明确摘牌日期 |
| 代码变更/身份冲突 | 20 | 1 | 000043于2019年更换为001914；新代码在冻结池有20日，不新增主体 |
| 非当前沪深普通A股范围 | 40 | 2 | 689009、990018不满足现有普通A股代码范围；不由此宣称990018不存在 |
| 已证实历史池遗漏 | 0 | 0 | 本次已核实证据未发现，不代表已穷尽真实市场 |
| UNKNOWN | 10,054 | 507 | 未完成逐个生命周期取证，或官方原件未能完成本地验证 |
| **合计** | **11,300** | **585** | 证券日逐键互斥；程序通常不假设跨分类代码数可加 |

这支持“供应商对较宽代码集合生成历史False状态”的猜测：固定矩阵中确有已证实上市前、摘牌后和停用代码的False。它没有证明供应商内部实现，也不能把其余UNKNOWN归成同一原因。状态True同样不能独立证明历史上市身份。额外记录完整留在原Raw及新分类Parquet，不扩冻结候选池。

已有6月19日全市场普通行情Raw共5,011行，其中当前范围内5,010行全部在冻结池，没有发现范围内额外行情键。这只是一天的独立交叉证据。已保存官方资料中的生命周期边界也未发现候选日期落在上市前/摘牌后。

主要官方来源示例：

- [深交所2023年6月创业板新上市表](https://docs.static.szse.cn/www/certificate/secondb/GEMmsb/W020230710408966944400.html)、[2023年7月新上市表](https://docs.static.szse.cn/www/market/periodical/month/W020230808524522805996.html)。
- [上交所双元科技上市公告](https://www.sse.com.cn/disclosure/announcement/listing/ipo/c/c_20230607_89857859.shtml)、[中昌摘牌公告](https://www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20230620_90024147.shtml)。
- [深交所000043更换为001914公告](https://www.szse.cn/disclosure/notice/general/t20191211_572534.html)。

完整资料URL、原件路径、SHA256及含生效日期的事实条目在reports/june_universe_review_503ed8bbd347fb80816f0872c056ba832f9aa52379def29432ed95e6cd3874a9.json；分类明细和公开原件在同一数据根reports。证券身份/摘牌事实只做诊断和质量门，不进入历史特征或用来删样本。

## 计划、预算与实际采集

旧v1计划1df5eb93…、14次预算及其台账均保留。新v2计划cf9c9686…的supersedes记录旧文件哈希及计划指纹，并绑定原股票池、日历、容量证据和上述审查。新campaign为june_market_202306_v2，总业务预算100次，正常主体10＋独立核验2＋恢复余量88；失败和重试照计，跨进程和重启不退还。单次运行独立限额0—64，本次先20、恢复运行8，不因总预算提高而无限重试。

| 实际业务用途 | 成功请求 | 返回证券日/每接口 |
| --- | ---: | ---: |
| 复用旧1000代码价格 | 0新请求 | 普通及后复权各19,955 |
| 剩余4,028代码主体 | 普通5＋后复权5 | 各80,205 |
| 独立50代码核验 | 普通1＋后复权1 | 各984，逐键逐字段一致 |
| 一次接口失败 | 0成功、1失败 | 未产生合格Raw，保留已耗次数 |
| **实际新增业务调用** | **12成功＋1失败＝13** | **剩余87次** |

第9次请求为后复权第4个千股批次，interface_exception导致停止，具体原始原因未确认。已完成8批均保留。仅为该失败任务记录显式恢复事件并转为RETRY，原api_attempts错误行及计数不改；第二次请求返回19,892行并通过质量及后续抽样，随后完成余下任务。没有第三次尝试、盲目拆分或扩大范围。此次真实中断恢复证明成功Raw可复用；容量500/250故障拆批仍由离线测试验证，本轮没有实际拆批。

两份111,460行状态均直接引用旧Raw，未重请求。缓存批次及来源可见v1文档和新覆盖报告。所有真实业务请求仅为六月冻结代码的get_stock_daily/get_stock_daily_post。统一控制仍串行120次/分钟、每日4,000,000,000字节HTTP体预算、100,000,000字节外部余量，单响应64MiB，429或日限额停止；没有追求300次/分钟，没有更改SDK、本地账号或长期TLS配置。

共用网络台账实测增量：业务发送120,250字节、响应2,605,227字节；另2次认证发送150、响应986字节，合计2,726,613字节（约2.60MiB）。范围为解压前HTTP体，不含头/TCP，也不是已核实的账户计费流量。失败请求在业务13次及字节台账内，没有退款。公开交易所取证不属于PandaData业务预算。

新增价格Raw为12个Parquet及12份manifest，合计6,475,991字节；独立Core为6个Parquet，合计4,391,627字节（约4.19MiB），另有快照清单。Raw/普通/后复权来源批次逐行可追溯，没有复制四份旧缓存。以上是文件逻辑大小，不等于文件系统实际分配空间；状态Raw已有体积不算新增下载。

## 完整性和金融质量

普通价格和后复权close各100,160/100,160，ST和停牌状态各100,160/100,160；四者相对冻结分母覆盖率均100%。尚未下载、失败/未知请求造成的缺键、不明缺键均0。重复键、非正/异常OHLC、负量额、量额隐含均价异常、停牌状态冲突、T名单与停牌冲突及已知生命周期冲突均0。两接口独立核验各984键，没有缺键或值差异。

| 交易日 | 候选/预期证券日 | 普通实际 | 后复权实际 | ST/停牌各实际 |
| --- | ---: | ---: | ---: | ---: |
| 06-01 | 4,997 | 4,997 | 4,997 | 4,997 |
| 06-02 | 4,999 | 4,999 | 4,999 | 4,999 |
| 06-05 | 5,000 | 5,000 | 5,000 | 5,000 |
| 06-06 | 5,001 | 5,001 | 5,001 | 5,001 |
| 06-07 | 5,001 | 5,001 | 5,001 | 5,001 |
| 06-08 | 5,002 | 5,002 | 5,002 | 5,002 |
| 06-09 | 5,004 | 5,004 | 5,004 | 5,004 |
| 06-12 | 5,005 | 5,005 | 5,005 | 5,005 |
| 06-13 | 5,005 | 5,005 | 5,005 | 5,005 |
| 06-14 | 5,006 | 5,006 | 5,006 | 5,006 |
| 06-15 | 5,007 | 5,007 | 5,007 | 5,007 |
| 06-16 | 5,008 | 5,008 | 5,008 | 5,008 |
| 06-19 | 5,010 | 5,010 | 5,010 | 5,010 |
| 06-20 | 5,012 | 5,012 | 5,012 | 5,012 |
| 06-21 | 5,015 | 5,015 | 5,015 | 5,015 |
| 06-26 | 5,014 | 5,014 | 5,014 | 5,014 |
| 06-27 | 5,018 | 5,018 | 5,018 | 5,018 |
| 06-28 | 5,019 | 5,019 | 5,019 | 5,019 |
| 06-29 | 5,018 | 5,018 | 5,018 | 5,018 |
| 06-30 | 5,019 | 5,019 | 5,019 | 5,019 |
| **合计** | **100,160** | **100,160** | **100,160** | **100,160** |

这些是供应商返回的候选证券日，包含停牌日；100%不等于每天可交易。普通OHLC和股/元量额用于真实价格与成交，后复权仅close_post，不混用复权OHLC/volume。单位证据仍标sample_cross_checked_candidate_only，不宣称全历史PIT可信。

已确认退市集合的候选/普通/后复权数量一致：000150为6，000540为19，600242为18，600466为3，600532/600781各17，后来退市002411为20。其余600122、600767、601258的观察边界单列在本地查询凭据，不把首末bar冒充摘牌证据，也未因整理期或停牌删行。全部后来退市证券的穷尽核验仍未完成。

302132.SZ保留20行identity_warning，entry_candidate为False；不自行并成300114，不修改Raw或按未来信息改池。window_status保留全部100,160键，mom_20与label_20均NULL，原因分别为missing_pre_june_history、missing_post_june_history。

## 使用与验收边界

旧命令默认查询v1；v2查询必须显式传入新计划，避免混看旧快照。配置加载遵循项目规则，下面从配置数据根取确定文件，不扫描“最新”快照：

```powershell
conda activate pandadata
$monthPlan = '<data_root>/warehouse_v1/reports/june_month_plan_cf9c96866fd4d614288b7c738607a4726275f0c3a9a5246f7fcb294db49b998e.json'
python scripts/bulk_download.py month-query --plan $monthPlan --sql "SELECT count(*) n, count(DISTINCT stock_code) stocks FROM june_core.daily_prices"
python scripts/bulk_download.py month-query --plan $monthPlan --sql "SELECT trade_date,expected_security_days,actual_plain_security_days,actual_post_security_days FROM june_core.coverage ORDER BY trade_date"
python scripts/bulk_download.py month-query --plan $monthPlan --sql "SELECT p.stock_code,p.trade_date,p.close,a.close_post,s.is_suspended,s.is_st FROM june_core.daily_prices p JOIN june_core.adjusted_close a USING(stock_code,trade_date) JOIN june_core.status_daily s USING(stock_code,trade_date) WHERE p.stock_code='002411.SZ' ORDER BY p.trade_date"
# 离线幂等重放；不需要授权新请求，也不登录。
python scripts/bulk_download.py month-run --plan $monthPlan --write --max-new-calls 0
```

新计划生成使用month-derive --prior-plan ... --pool-review ... --business-budget 100 --write，不修改旧计划。campaign绑定首次计划及总预算；再次派生不同哈希不能重置同campaign计数。通用TaskStore允许配置不同业务预算，旧试点/容量入口仍保留自身30次限制；本入口继续限制六月，不因此开放未来月份。失败接口的此次人工有界恢复记录留在month_checks，未提供自动重试任意FAILED任务的开关。

离线原175项与新增14项共189项通过，137.480秒，socket联网阻断。新增测试覆盖总/单运行预算、重启累计、100次用尽不再认证、旧计划及原台账保护、独立候选根、官方生命周期诊断不删样本、证实池遗漏/生命周期冲突阻止发布、矩阵与互斥分类。旧故障拆批、崩溃恢复、Raw去重、429/流量限额、Parquet和DuckDB回滚测试保留。真实重放和发布幂等结果、HTTP字节与磁盘实测保存在本地验收JSON，下文补充最终凭据。

## 最终发布和保护凭据

- 发布ID：6f88a99ac646dfd9d6997251717edd1692be7b02ff26d0bf1ce00ef8f28edefc。
- 快照指纹：234be451f845b7d692df14fec74831b605e2aff14dc5a52380a5112ace1a9d6d。
- catalog：state/june_market_202306_v2.duckdb；Core根：core/bulk_candidate/june_market_202306_v2；两者相对warehouse根定位，旧v1和旧试点不改。
- 最终验收：reports/june_collection_acceptance_19365bdf1fa215f439ee23ce8491ffa6ec7c93ec6ba83c6da6924dad83f0807b.json，含执行SQL、返回值、计量、恢复和文件保护结果。
- 覆盖率：reports/june_month_coverage_223cdc73682a9f07c4505e38458420a4b34517a317dd8419bbe0e3ec78b9419f.json；发布质量报告以june_month_quality_发布ID.json保存，两者内容一致。

实际16个任务全部COMPLETED（4缓存＋10主体＋2核验），api_attempts保留12条SAVED及1条ERROR。零请求重放成功，业务累计仍13/100、网络文件哈希不变。重复构建的完整质量报告一致；再次发布new_publication=false、同一发布ID、0新分区/6复用，Raw和Core全部文件数量及哈希不变。候选catalog仅有1条发布记录。

DuckDB实际联查普通/后复权返回100,160行、5,028代码、研究准入真值0。状态表ST True为3,180证券日、停牌True为580、未知状态0、已知生命周期冲突0。窗口表100,160行全部保留，两个20日数值列非空计数均0；身份警报302132的20行入场候选计数0。各表和逐日SQL凭据在验收JSON，未以模拟测试代替真实查询。

新catalog逻辑大小5,779,456字节。验收凭据写入前共新增65个文件、22,761,278字节，含公开取证、分类、报告、Raw和Core，不含已有共用计量库的增长；可据逐项大小重新计算。完整读回/重放涉及大量Raw解码，耗时数分钟；跨月扩展前应实测本机离线构建吞吐，不能用接口亚秒耗时估算整仓构建时间。

逐哈希对比采集前529个数据文件：缺失0，除state/api_control.duckdb记录授权调用外变更0。旧Raw/旧catalog/旧Core/旧计划、配置与安装SDK全部不变。Git数据隔离和新增内容敏感信息检查通过，真实数据、供应商原件、任务日志和本机路径未纳入Git。采集验收结束时按用户要求只做本地验收，HEAD为1c9ce30，尚未提交或推送；随后按用户另行发出的Git交付指令审核、提交与同步，实际提交及工作区状态以Git为准。

本轮代码/测试变更：

| 文件 | 修改 |
| --- | --- |
| [bulk_month.py](../src/quant_core/bulk_month.py) | 从旧14次冻结计划派生哈希绑定审查的v2，campaign/目录隔离，保留HTTP及单会话保护 |
| [bulk_tasks.py](../src/quant_core/bulk_tasks.py)、[bulk_capacity_runner.py](../src/quant_core/bulk_capacity_runner.py) | 通用持久化总预算与入口单次运行限额分开，旧容量入口仍默认30 |
| [bulk_month_runner.py](../src/quant_core/bulk_month_runner.py) | 采用计划预算及独立锁/台账，已有失败恢复和重试门保留 |
| [bulk_universe_review.py](../src/quant_core/bulk_universe_review.py) | 两类状态矩阵核对及可留证的互斥分类，不由真假推断上市 |
| [bulk_month_dataset.py](../src/quant_core/bulk_month_dataset.py) | 绑定池差异，纳入官方生命周期诊断和发布阻断，完整保留研究窗口缺失 |
| [bulk_month_storage.py](../src/quant_core/bulk_month_storage.py) | 独立v2候选Core/catalog，新增池遗漏门和按计划查询 |
| [bulk_download.py](../scripts/bulk_download.py) | 新增month-derive及month-query --plan |
| [test_june_collection.py](../tests/test_june_collection.py) | 新增14个合成离线回归，原175项未删改 |

文档同步README、architecture、data_contract、data_dictionary、open_issues和v1月执行器的历史版本提示，并新增本报告。采集验收结束时工作区为13个已跟踪文件修改、3个未跟踪源码/测试/报告，均属于本任务；当时暂存0、冲突0、未合并分支0、额外工作树0、已有提交未推送0，没有识别到其他任务未交付成果。后续Git交付复核修正了首页阶段描述和06-08覆盖表的文档笔误，未改行情、候选分母或程序逻辑。

仍不得宣称真实全市场集合已穷尽，不能将候选数据升级research_ready。六月采集工程闭环通过后，可规划其他月份的受控试点；2021—2026大规模启动仍须逐月历史池/日历与身份规则、跨月窗口和PIT/单位适用性方案、额度计费与安全传输核对以及新的明确授权。
