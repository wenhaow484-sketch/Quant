# 当前项目状态快照（Updated: 2026-12-02）

> **维护规则**：本文档为**覆盖式当前快照**，严禁在顶部追加每日流水账。阶段过程记录请按月归档至 [docs/changelog/](changelog/2026-11_12.md)，更早历史见 [project_state_history.md](project_state_history.md)。

## 一、数据资产现状与唯一推荐读入口

新代码统一优先通过 `quant_core.data_api` 读取已发布数据（字段契约见 `quant_core.schemas`），不再直接扫描旧目录或查询空视图 `lake.research.*`。

| 数据集 | 已发布覆盖区间 | 最新规模 / 进度 | 当前口径与核心限制 | 推荐入口 / 状态命令 |
| --- | --- | --- | --- | --- |
| **历史日线行情与标签** | 2012-01 至 2026-10（178 月） | 全期 178 个月及 5/10/20 日开盘报价标签验收完成 | 保留历史退市身份；无北交所；仍为 `candidate` 研究口径 | `market_factor_sources` / [历史行情因子](market_factor_history.md) |
| **盘后日线与估值** | 2026-11-02 至 2026-11-30（21 日，工作日 20:30 增量） | 11-30 覆盖 5,223 股（归母 EP 5,085、BP 5,164）；增量已含开盘竞价 | 盘后原表保留 ST，研究过滤统一走 `universe_rules.eligible_universe()` | `data_api.read_closing_day()` · `python scripts/closing_update.py status` |
| **开盘集合竞价** | 2020-01-02 至 2026-11-30（1,674 日）+ 盘后日增 | **7,978,370 股日 100% 独立核准**（7,752,720 成交 + 225,650 零成交，`screen_unverified` 已清零，仅余 23,200 停牌行不可得）；已换用正式版 iFinD 密钥 | `data_api.read_auction()` 默认 `verified_only=True`、无默认截断；已接入 `capacity_portfolio.py` 实测容量回测 | `data_api.read_auction()` · `python scripts/opening_auction.py status` |
| **1 分钟行情（普通/后复权）** | 2013–2026-11-27 冻结 3,375 日（从近到远回补中） | 2026-12-02 实盘库读回已发布 **522 个交易日**（`2024-10-08` 至 `2026-11-27`）；实时进度以 `data_api.dataset_inventory()` 为准 | 分模块+全账户 5 GiB/日、300 次/分钟计量；可用于下一步 VWAP/TWAP 执行建模 | `data_api.read_minute()` · `python scripts/minute_bars.py status --billing` |
| **龙虎榜（事件/席位）** | 2020-01-02 至 2026-11-30（1,674 日） | 2026-12-02 实盘库读回已登记全部 **1,674 个交易日**；缺行与空席位明细以 `status` 为准 | `available_at` 历史披露时点待核；TeaJoin CLI 须显式 `--write` | `data_api.read_lhb()` · `python scripts/lhb.py status` |
| **PIT 财务与估值特征** | 历史主区间（V9 + 补缺） | V9 + `profit_pilot` / `annual_recovery` / `target_recovery_v1`；已备好单层物化器 `financial_canonical_v10` | `data_api.read_financial(..., version='latest')` 物化后自动走 v10 单文件快路径，未物化时透明回退 | `data_api.read_financial(month=..., version='latest')` · `scripts/materialize_financial_v10.py` |

## 二、研究与回测核心结论快照

| 专题 | 关键已验证结论 | 重要限制 / 风险警示 | 详细证据 |
| --- | --- | --- | --- |
| **市值中性化 + 实测竞价容量对照（2021-02..2026-10）** | 6,856,872 股日（5,603,732 行核准竞价）：EP 原始 RankIC `+0.026`(NW-t `1.53`) 经市值中性化升至 **`+0.047`(NW-t `3.52`, q=`0.0005`)**，低波动升至 `+0.103`(NW-t `5.95`)。低额 Top4 接入 ≤20% 实测竞价容量后，100 万净收益由 **`+78.75%`** 坍缩至 **`+2.22%`**（日均现金 **`97.77%`** 买不进）；中性化五因子 Top30/Top50 净收益 `-9.61%` / `-4.83%`（0 笔超日额 1%，`TRADABLE`），大幅跑赢同池 `IdentityHash` Top30（`-34.20%`）达 **+24.6 ~ +29.4 pct** | 5 日调仓换手 `133x` 导致累计费用+动态冲击高达 `36%–37%` 吃掉绝对超额；区间仍属开发探索集，下一步需降换手至 10–20 日或改分钟 VWAP | `scripts/capacity_study.py` · `src/quant_core/capacity_portfolio.py` |
| **同池多因子对照（50 股 / 21 相位）** | 2025-01 至 2026-10：5 因子 XGBoost 相对 `IdentityHash` 成本后日均仅 **+1.41 bp**，21/42 日分块 CI 均跨零；加入公告核验应计因子增量 **+0.24 bp**（跨零） | 未证明统计显著成本后 Alpha；行业历史公开时点待证 | [selection_increment_v1.md](selection_increment_v1.md) · [financial_review.md](financial_review.md) |
| **自动量价挖掘（47 项假设）** | 20 项过初筛双门槛，8 项在后续两段均过线；20 因子 XGBoost 与五因子等权扣费中位数均低于单因子 | 初筛 188 组缺多重检验校正与市值中性化；`2013–2026-10` 已反复查看，属开发集 | [factor_mining.md](factor_mining.md) · [single_factor_gate.md](single_factor_gate.md) |
| **低成交金额 Top4 排名退出** | 主板+创业板 2013–2026-11-27 报价模拟：万一 `+4,554.58%` / 万三 `+4,144.00%`；叠加 1/4 月空仓年化 `35.89%` | **`UNTRADABLE_QUOTE_ONLY`**：98.4% 成交超日量 1%，209–442 笔超全天 100%，且已被实测竞价容量回测证伪（100 万现金闲置 97.8%） | [rank_exit_history.md](rank_exit_history.md) |
| **多策略前瞻与盘后跟踪** | 统一注册表 `config/strategies_registry.json` 管理：当前活跃 `低成交金额 Top4`（20:30 封榜）；`五因子前瞻与影子账户`（2026-11-18 登记，已交卷 2/9 日）已按需标为 **已暂停** 只读留档 | 未定型策略暂停不占首屏，待新短线/高逻辑策略定型后统一接入多策略注册表；Windows 计划任务核查无残留五因子自动前瞻任务 | [closing_update.md](closing_update.md) · [forward_selection.md](forward_selection.md) |

## 三、工程防错与治理进度（2026-12-02）

- **已全部落地（并由 `tests/test_repo_guardrails.py` 棘轮门禁锁定）**：
  1. **原子提交治理**：全部 126+ 历史积压与治理文件拆分为清晰本地原子提交（均未 `git push`）；
  2. **容量感知中性化组合引擎**：上线 `capacity_portfolio.py` + `scripts/capacity_study.py`，接入 560 万行已核准开盘竞价实测容量、动态平方根冲击滑点、市值正交化、NW-t/BH-FDR 与 `TrialLedger`；
  3. **四分域架构与存储收敛**：全库活动代码 **`pyarrow` 归零（0 文件）**；建立 `quant_core.{infra,data,research,legacy_campaigns}` 四分域导出与反向引用门禁；上线 `catalog_registry.py`（只读盘点 6 个活跃域库 + 422 个历史封存库共 1.74 GB，提供跨盘可移植内存相对路径视图）；上线 `financial_canonical.py` 单层物化器与 `config/REGISTRY.json` + `docs/INDEX.md` 生命周期注册表；
  4. **工作台四工作区重整**：重构为「今日决策 / 因子研究 / 实验与回测 / 数据与运维」（完整兼容旧 URL）；上线 `workbench_api.py` 使 **`ui/` 直接 `import duckdb` 归零（0 文件）**、活动 UI 引用废弃 V1 模块归零（0 文件）；首屏直达容量研究与前瞻状态；`mypy` 覆盖扩大至 14 个核心边界模块。
- **下一步优先级**：
  1. 人工复核本地提交并决定是否 `git push`；在常规终端运行 `scripts/capacity_study.py run --write`（发布只读容量报告至工作台）与 `scripts/materialize_financial_v10.py materialize --write`（将 70 个月四层财务补丁物化为单层快路径，加速读盘 ~20x）；
  2. 在常规终端执行完整 `python scripts/run_tests.py`（补跑沙箱受限的 2 个 Streamlit `AppTest` 模块与 Playwright 浏览器验收）；
  3. 基于中性化多因子（已展现相对 `IdentityHash` +25~29 pct 优势）开展**低换手组合优化（10–20 日调仓 + 换手惩罚）**，并接入已采 522 天 1 分钟行情建模 VWAP/TWAP 执行，压缩 36% 交易摩擦。

范围限定沪深普通 A 股（保留历史退市，不含北交所）。未决风险与长期路线分见 [open_issues.md](open_issues.md) 与 [ROADMAP.md](ROADMAP.md)。
