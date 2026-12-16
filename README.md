## A-Share AI-Assisted Quantitative Research System

A personal quantitative research system for China A-shares, built end to end in Python.

**What it does**
- Historical market and financial data engineering with point-in-time correctness: delisted securities are retained to avoid survivorship bias, and every factor respects when information was actually available
- Factor research with disciplined admission gates: 47 daily price-volume hypotheses tested, 20 passed dual IC / RankIC thresholds after deduplication, 8 remained valid in two later out-of-sample windows
- Reproducible stock-selection experiments comparing XGBoost, Ridge and a hash baseline on the same candidate pool, with continuous accounts that record holdings, rejected orders and transaction costs
- A local Streamlit workbench for data-quality checks, factor inspection and backtest review

**Stack:** Python 3.12, DuckDB, Parquet, XGBoost, Streamlit

**Research standards:** no look-ahead bias, ST stocks and trading suspensions handled explicitly, T+1 and daily price limits modeled in backtests, all results reproducible from frozen inputs.

*Research use only — not investment advice.*

# A 股 AI 辅助量化研究系统

以历史时点的沪深普通 A 股为研究范围，保留相关退市证券。仓库包含行情与财务数据工程、因子研究、可复现选股实验、日线撮合账户和本地 Streamlit 工作台。

工作台「数据与运维 → 龙虎榜」可按日期、股票和上榜原因查询事件及席位，初始范围与集合竞价对齐。PandaData 历史回补、TeaJoin 查询命令及账户额度见[龙虎榜录入与核对](docs/lhb.md)。

当前入口见 [状态与命令](docs/PROJECT_STATE.md)，数据跨版本读取见 [架构](docs/architecture.md)，文档分类见 [索引](docs/INDEX.md)。本轮的 [分阶段改动与验收](docs/refactor_delivery.md) 包含冻结快照、查询测速和恢复记录。

## 已登记研究

- 47 项日线量价假设中，20 项通过两段 IC、RankIC 双门槛并去重入库，8 项在两个后续区间仍双双过线。「因子研究 → 单因子准入」可核对所有成功与失败结果，「实验与回测」按日期展开实验、训练版本和回测账户。[逐因子证据和六组扣费回测](docs/factor_mining.md)

- 8 项行情单因子中有 5 项在 20 日开盘收益上同时通过 IC、RankIC 大于 0.03 的门槛。五项等权略提高全池排序，但 Top4 扣费收益中位数低于同池单因子。[单因子、标签与账户对照](docs/single_factor_gate.md)

- 因子库已发布 20 日成交额稳定度和 120 日隔夜趋势。研究实验保留五项量价基线与两个独立新增因子的 Top4 训练、预测和扣费账本。[同池结果及复算](docs/market_formula_top4.md)

- 比较五因子 XGBoost、Ridge 与同候选池哈希基准。连续账户保存持仓、拒单和费用，可按季度、起点追查逐股收益差及原始订单。[控制变量与固定历史对照](docs/selection_increment_v1.md) · [逐股归因](docs/security_attribution.md)
- 三动量模型已为 2026 年 11 月 19 日开盘留存首批预测。五因子账户在 11 月 18 日登记 XGBoost、Ridge 与哈希的前瞻对照，首个计划信号日为 11 月 19 日，首个决策日为 11 月 20 日。实际收到的输入、缺口和到期评价由本机追加档案记录。[三动量留档](docs/prediction_archive.md) · [五因子前瞻账户](docs/forward_selection.md)
- 工作台从 2012 年起逐月展示已验收的历史行情。在数据质量页点击「20日动量」的月份，可查看跨月复权证明和同一候选池新增的有效数。因子库可预览和发布量价公式，研究实验用已成熟的开盘报价评价因子。财务与估值视图单独展示冻结 V9 的八项覆盖。[历史行情因子](docs/market_factor_history.md) · [财务覆盖](docs/target_recovery_v1.md)
- 加入经公告核验的应计因子后，固定历史对照的成本后日均差为 +0.24 个基点，21 日和 42 日分块区间均跨零。季度财报双向抽样和该项实验可在研究实验目录的历史专题核对。[研究结果与局限](docs/financial_review.md)

## 快速开始

沪深普通 A 股的普通、后复权 1 分钟线按冻结交易日向前回补，当前进度和运行状态见分钟任务的只读报告。在工作台「数据与运维 → 分钟行情」可查个股及分钟、日线各自的当日用量。运行 `python scripts/minute_bars.py status --billing` 可查看已登记的日期、行数、缺口和分模块额度。[分钟库与查询示例](docs/minute_bars.md)

iFinD 的每日开盘集合竞价另存为独立日表。在同一页面可查已入库日期的竞价价、股数和金额。运行 `python scripts/opening_auction.py status` 查看当前任务窗口与七年（2020–2026）已发布覆盖进度；程序读数统一推荐调用 `quant_core.data_api.read_auction()`（默认 `verified_only=True`）。[开盘竞价查询与字段](docs/opening_auction.md)

在仓库根目录使用 Python 3.12。首次使用时根据模板建立本机配置。若已有本地配置，请直接检查数据根。

```powershell
conda activate pandadata
python -c "import sys; print(sys.executable)"
if (!(Test-Path config/local.toml)) { Copy-Item config/settings.example.toml config/local.toml }
python scripts/warehouse.py sample
python scripts/run_tests.py
```

`sample` 展示采集计划。真实采集需明确范围并指定 `--write`。路径配置按显式配置、`QUANT_CONFIG`、`config/local.toml`、模板的顺序读取，`QUANT_DATA_ROOT` 可覆盖数据根。真实数据、账户凭据和模型位于 Git 外。[环境、依赖与替代启动方法](docs/environment.md) · [供应商访问与限额](docs/development_rules.md#数据库账号与网络安全)

## 本地研究工作台

「数据与运维 → 最新收盘数据」按交易日展示行情、市值、财报检查及估值指标的有效数，可查看缺失证券和原因。月内更新和历史整月验收分别发布。[盘后更新与补采](docs/closing_update.md)

「因子库 → 盘后选股」默认展示主板＋创业板，可切换沪深普通 A 股。两份榜单分别显示前十、持仓排名变化和昨日原榜的报价涨跌。证券代码旁显示最新可核实的简称。「最佳单因子 → 关联账户」可查看主板＋创业板的四股账户。[定时发布与收益口径](docs/closing_update.md#盘后选股与昨日收益) · [账户比较](docs/rank_exit_history.md)

已有工作台环境时可使用桌面的 **Quant Research Workbench** 或执行下面的启动命令。首次安装时在独立环境安装前端依赖。

```powershell
python -m venv .tmp/workbench-venv
.\.tmp\workbench-venv\Scripts\python.exe -m pip install -e ".[workbench]"
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\workbench.ps1 -Action Start
```

启动器只监听 127.0.0.1。将操作改为 `InstallShortcuts` 可安装桌面启动和停止快捷方式，将操作改为 `Stop` 可关闭该启动器创建的实例。[页面与筛选说明](docs/workbench.md) · [实验操作及独立研究解释器](docs/research_lab.md)

数据质量与因子库展示同一发布的月度、逐日覆盖。在「实验与回测」的训练版本内打开「逐日预测分数」，输入证券代码可核对信号日因子、财报披露、模型分数和订单。选择该版本的回测账户和调仓起点可查净值、交易成本与拒单原因。

## 仓库导航

| 位置 | 用途 |
| --- | --- |
| `src/quant_core/`、`scripts/` | 数据契约与计算逻辑，受控命令行入口 |
| `ui/`、`tests/` | 本地工作台、合成测试及显式启用的真实页面验收 |
| `config/`、`research/` | 可移植配置、冻结引用和研究方案 |
| `docs/`、`archive/` | 实现与证据说明，历史本机归档 |
| `<data_root>/warehouse_v1/` | Raw、Core、Mart、模型、质量报告与 DuckDB 目录 |

新任务冷启动只需先读[工作规范](AGENTS.md)、[当前状态快照](docs/PROJECT_STATE.md)及[术语对照表](docs/glossary.md)，其余长文档按任务域按需查阅。程序读取已发布数据统一推荐 `quant_core.data_api` 与机器可读契约 `quant_core.schemas`。本轮评审的完成范围和暂缓理由见[建议逐项交付](docs/review_delivery.md)。系统边界见[架构](docs/architecture.md)。字段、单位、修订和历史可得时间见[数据契约](docs/data_contract.md)及[数据字典](docs/data_dictionary.md)。未决风险见[问题清单](docs/open_issues.md)。

## 回测时序与研究契约对照

A/B/C 固定回放保留原始预测，分别检验开盘时点和同分次序对交易的影响。各操作要求指定登记文件及 SHA-256。[运行与校验命令](docs/historical_replay.md#回测时序与研究契约对照) · [固定输入](docs/backtest_contract_correction.md#本轮固定输入命令)

从原月度试点到 70 个月的历史采集、量价实验与季度重放，可按对应版本查阅[历史采集与冻结回放](docs/historical_replay.md)。
