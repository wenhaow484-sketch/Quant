# 当前项目状态快照（Updated: 2026-12-03）

> **维护规则**：本文档为**覆盖式当前快照**，严禁在顶部追加每日流水账。阶段记录按月归档，见 [12 月变更与验收](changelog/2026-12.md) 和 [以往记录](changelog/2026-11_12.md)，更早历史见 [project_state_history.md](project_state_history.md)。

## 一、数据资产现状与唯一推荐读入口

新代码统一优先通过 `quant_core.data_api` 读取已发布数据（字段契约见 `quant_core.schemas`），不再直接扫描旧目录或查询空视图 `lake.research.*`。

| 数据集 | 已发布覆盖区间 | 最新规模 / 进度 | 当前口径与核心限制 | 推荐入口 / 状态命令 |
| --- | --- | --- | --- | --- |
| **同花顺板块与指数** | 主段 2020-01 至 2026-12-02，早期段按指数价格验收前溯 | 12-02 主目录 480 个、概念 390 个，截图重点 16 个的指数与板块成分分开 | 日期目录为已取快照；七项日行情、涨跌家数和成分分别验收 | `data_api.read_ths_index_ranking()` · [指数覆盖与回补](ths_indices.md) |
| **历史日线行情与标签** | 2012-01 至 2026-10（178 月） | 全期 178 个月及 5/10/20 日开盘报价标签验收完成 | 保留历史退市身份；无北交所；仍为 `candidate` 研究口径 | `market_factor_sources` / [历史行情因子](market_factor_history.md) |
| **盘后日线与估值** | 2026-11-02 至 2026-12-02（23 日，工作日 20:30 增量） | 23 日逐只核对财务估值 120,132 股日；12-02 为 5,224/5,224，其中 190 只部分字段有已查明的空值原因 | 盘后原表保留 ST，研究过滤统一走 `universe_rules.eligible_universe()` | `data_api.read_closing_day()` · `python scripts/closing_update.py status` |
| **开盘集合竞价** | 2020-01-02 至 2026-11-30（1,674 日）+ 盘后日增 | **7,978,370 股日 100% 独立核准**（7,752,720 成交 + 225,650 零成交，`screen_unverified` 已清零，仅余 23,200 停牌行不可得）；已换用正式版 iFinD 密钥 | `data_api.read_auction()` 默认 `verified_only=True`、无默认截断；已接入 `capacity_portfolio.py` 实测容量回测 | `data_api.read_auction()` · `python scripts/opening_auction.py status` |
| **1 分钟行情（普通/后复权）** | 2013–2026-11-27 冻结 3,375 日（从近到远回补中） | 截至 2026-12-02 已登记 **525 个交易日**；12-02 有 3 只价差待核。研究全量读取可用 `iter_minute_batches()`，实时进度以 `data_api.dataset_inventory()` 为准 | 分模块+全账户 5 GiB/日、300 次/分钟计量；可用于下一步 VWAP/TWAP 执行建模 | `data_api.read_minute()` · `python scripts/minute_bars.py status --billing` |
| **龙虎榜（事件/席位）** | 2020-01-02 至 2026-11-30（1,674 日） | 2026-12-02 实盘库读回已登记全部 **1,674 个交易日**；缺行与空席位明细以 `status` 为准 | `available_at` 历史披露时点待核；TeaJoin CLI 须显式 `--write` | `data_api.read_lhb()` · `python scripts/lhb.py status` |
| **PIT 财务与估值特征** | 历史主区间（V9 + 补缺） | V9 + `profit_pilot` / `annual_recovery` / `target_recovery_v1`；已备好单层物化器 `financial_canonical_v10` | `data_api.read_financial(..., version='latest')` 物化后自动走 v10 单文件快路径，未物化时透明回退 | `data_api.read_financial(month=..., version='latest')` · `scripts/materialize_financial_v10.py` |

## 二、研究与回测核心结论快照

| 专题 | 关键已验证结论 | 重要限制 / 风险警示 | 详细证据 |
| --- | --- | --- | --- |
| **主板与创业板小资金组合** | 3 万元各半组合近六年年化 9.61%、最大回撤 39.80%。各板跌破 200 日均线后暂停买入，年化 12.74%、回撤 26.88%、平均现金 29.32%。按上涨股票占比暂停分别为 12.11%、21.92%、42.42%。缩量加宽度暂停近期累计 +54.74%。 | 均线暂停版在五个 252 日开户窗口两胜三平。六种均线改法均未通过预设稳健性要求。近 525 日核对分钟量，长期按日线估算，部分分红送股待核。 | 工作台「实验与回测 → 股票趋势与多因子 → 均线趋势跟踪」 · [均线研究](../research/trend_and_factors/moving_average_results.md) · [上一轮迭代](../research/trend_and_factors/iteration_results.md) · [首轮](../research/trend_and_factors/results.md) |
| **市值中性化与实测竞价容量（2021-02-01 至 2026-10-30）** | 6,856,872 股日、6,840,219 个股日有核准竞价。低成交额 Top4 加入竞价容量约束后，10 万元累计净收益 +15.94%、日均现金 85.82%；100 万元 +1.60%、日均现金 98.45%。百万元中性五因子 Top30/Top50 净收益分别 −8.38%/−1.71%，与各自同规模随机组相差 +32.61/+34.75 个百分点。 | 12 个模拟账户使用同一组冻结输入；上市年龄按固定历史首次可靠报价和市场交易日计算保守下界。区间是已观察的开发样本。 | 工作台「实验与回测 → 容量感知与中性化组合」· `python scripts/capacity_study.py status` |
| **同池多因子对照（50 股 / 21 相位）** | 2025-01 至 2026-10：5 因子 XGBoost 相对 `IdentityHash` 成本后日均仅 **+1.41 bp**，21/42 日分块 CI 均跨零；加入公告核验应计因子增量 **+0.24 bp**（跨零） | 未证明统计显著成本后 Alpha；行业历史公开时点待证 | [selection_increment_v1.md](selection_increment_v1.md) · [financial_review.md](financial_review.md) |
| **自动量价挖掘（47 项假设）** | 20 项过初筛双门槛，8 项在后续两段均过线；20 因子 XGBoost 与五因子等权扣费中位数均低于单因子 | 初筛 188 组缺多重检验校正与市值中性化；`2013–2026-10` 已反复查看，属开发集 | [factor_mining.md](factor_mining.md) · [single_factor_gate.md](single_factor_gate.md) |
| **低成交金额 Top4 排名退出** | 主板+创业板 2013–2026-11-27 报价模拟：万一 `+4,554.58%` / 万三 `+4,144.00%`；叠加 1/4 月空仓年化 `35.89%` | **`UNTRADABLE_QUOTE_ONLY`**：98.4% 成交超日量 1%，209–442 笔超全天 100%，百万元的新窗口容量对照中日均现金为 98.45%，参见本表的独立容量研究 | [rank_exit_history.md](rank_exit_history.md) |
| **多策略前瞻与盘后跟踪** | 统一注册表 `config/strategies_registry.json` 管理：当前活跃 `低成交金额 Top4`（20:30 封榜）；`五因子前瞻与影子账户`（2026-11-18 登记，已交卷 2/9 日）已按需标为 **已暂停** 只读留档 | 未定型策略暂停不占首屏，待新短线/高逻辑策略定型后统一接入多策略注册表；Windows 计划任务核查无残留五因子自动前瞻任务 | [closing_update.md](closing_update.md) · [forward_selection.md](forward_selection.md) |

## 三、工程防错与治理进度（2026-12-02）

- **已部署的主要防错机制（各项覆盖范围见对应测试）**：
  1. **原子提交治理**：全部 126+ 历史积压与治理文件拆分为清晰本地原子提交（均未 `git push`）；
  2. **容量感知中性化组合引擎**：上线 `capacity_portfolio.py` + `scripts/capacity_study.py`，按冻结的逐日竞价分区读回实际可用容量、动态平方根冲击滑点、市值正交化、NW-t/BH-FDR 与 `TrialLedger`；
  3. **四分域架构与存储收敛**：全库活动代码 **`pyarrow` 归零（0 文件）**；建立 `quant_core.{infra,data,research,legacy_campaigns}` 四分域导出与反向引用门禁；上线 `catalog_registry.py`（只读盘点 6 个活跃域库 + 422 个历史封存库共 1.74 GB，提供跨盘可移植内存相对路径视图）；上线 `financial_canonical.py` 单层物化器与 `config/REGISTRY.json` + `docs/INDEX.md` 生命周期注册表；
  4. **工作台四工作区重整**：重构为「今日决策 / 因子研究 / 实验与回测 / 数据与运维」（完整兼容旧 URL）；上线 `workbench_api.py` 使 **`ui/` 直接 `import duckdb` 归零（0 文件）**、活动 UI 引用废弃 V1 模块归零（0 文件）；首屏直达容量研究与前瞻状态；`mypy` 覆盖扩大至 14 个核心边界模块。
- **下一步优先级**：
  1. 复核 12 月 2 日普通和后复权分钟线与日线价格仍有出入的三个证券日；全部放行条件满足后再跑历史补库。盘后财务须按应核名单逐只验收，合理缺值保留依据。
  2. 发布容量研究使用已冻结的月度行情、标签、财务值和逐日竞价清单。新运行可用 `--inputs-sha` 重放同一批输入，网页与本地 `status` 读取同一份发布。
  3. 若继续研究，先固定资金、基准、模型与成本条件，在未参与筛选的后续日期验证。

范围限定沪深普通 A 股（保留历史退市，不含北交所）。未决风险与长期路线分见 [open_issues.md](open_issues.md) 与 [ROADMAP.md](ROADMAP.md)。
