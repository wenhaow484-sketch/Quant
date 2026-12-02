# 当前项目状态快照（Updated: 2026-12-02）

> **维护规则**：本文档为**覆盖式当前快照**，严禁在顶部追加每日流水账。阶段过程记录请按月归档至 [docs/changelog/](changelog/2026-11_12.md)，更早历史见 [project_state_history.md](project_state_history.md)。

## 一、数据资产现状与唯一推荐读入口

新代码统一优先通过 `quant_core.data_api` 读取已发布数据（字段契约见 `quant_core.schemas`），不再直接扫描旧目录或查询空视图 `lake.research.*`。

| 数据集 | 已发布覆盖区间 | 最新规模 / 进度 | 当前口径与核心限制 | 推荐入口 / 状态命令 |
| --- | --- | --- | --- | --- |
| **历史日线行情与标签** | 2012-01 至 2026-10（178 月） | 全期 178 个月及 5/10/20 日开盘报价标签验收完成 | 保留历史退市身份；无北交所；仍为 `candidate` 研究口径 | `market_factor_sources` / [历史行情因子](market_factor_history.md) |
| **盘后日线与估值** | 2026-11-02 至 2026-11-30（21 日，工作日 20:30 增量） | 11-30 覆盖 5,223 股（归母 EP 5,085、BP 5,164）；增量已含开盘竞价 | 盘后原表保留 ST，研究过滤统一走 `universe_rules.eligible_universe()` | `data_api.read_closing_day()` · `python scripts/closing_update.py status` |
| **开盘集合竞价** | 2020-01-02 至 2026-11-30（1,674 日）+ 盘后日增 | 8,001,570 股日中 **6,678,039 项独立核准**，1,295,909 项标 `screen_unverified`（合并 99.65%）；企业密钥已停用 | `data_api.read_auction()` 默认 `verified_only=True` 排除待核暂采；**尚未接入回测撮合** | `data_api.read_auction()` · `python scripts/opening_auction.py status` |
| **1 分钟行情（普通/后复权）** | 2013–2026-11-27 冻结 3,375 日（从近到远回补中） | 2026-12-02 实盘库读回已发布 **522 个交易日**（`2024-10-08` 至 `2026-11-27`）；实时进度以 `data_api.dataset_inventory()` 为准 | 分模块+全账户 5 GiB/日、300 次/分钟计量；**尚未接入回测/因子** | `data_api.read_minute()` · `python scripts/minute_bars.py status --billing` |
| **龙虎榜（事件/席位）** | 2020-01-02 至 2026-11-30（1,674 日） | 2026-12-02 实盘库读回已登记全部 **1,674 个交易日**；缺行与空席位明细以 `status` 为准 | `available_at` 历史披露时点待核；TeaJoin CLI 须显式 `--write` | `data_api.read_lhb()` · `python scripts/lhb.py status` |
| **PIT 财务与估值特征** | 历史主区间（V9 + 补缺） | V9 基础面板 + `profit_pilot` / `annual_recovery` / `target_recovery_v1` | 运行时 4 层补丁链；`ml_finance_data.load_month` 旧默认仍是 `v4`，新代码务必用 `data_api` | `data_api.read_financial(month=..., version='latest')` |

## 二、研究与回测核心结论快照

| 专题 | 关键已验证结论 | 重要限制 / 风险警示 | 详细证据 |
| --- | --- | --- | --- |
| **同池多因子对照（50 股 / 21 相位）** | 2025-01 至 2026-10：5 因子 XGBoost 相对 `IdentityHash` 成本后日均仅 **+1.41 bp**，21/42 日分块 CI 均跨零；加入公告核验应计因子增量 **+0.24 bp**（跨零） | 未证明统计显著成本后 Alpha；行业历史公开时点待证 | [selection_increment_v1.md](selection_increment_v1.md) · [financial_review.md](financial_review.md) |
| **自动量价挖掘（47 项假设）** | 20 项过初筛双门槛，8 项在后续两段均过线；20 因子 XGBoost 与五因子等权扣费中位数均低于单因子 | 初筛 188 组缺多重检验校正与市值中性化；`2013–2026-10` 已反复查看，属开发集 | [factor_mining.md](factor_mining.md) · [single_factor_gate.md](single_factor_gate.md) |
| **低成交金额 Top4 排名退出** | 主板+创业板 2013–2026-11-27 报价模拟：万一 `+4,554.58%` / 万三 `+4,144.00%`；叠加 1/4 月空仓年化 `35.89%`（但 2025–2026 落后原账户） | **`UNTRADABLE_QUOTE_ONLY`**：98.4% 成交超日量 1%，209–442 笔超全天 100% 成交量，且未做市值中性化与基准对照 | [rank_exit_history.md](rank_exit_history.md) |
| **盘后选股与前瞻验证** | 盘后低成交金额双池每日 20:30 封榜；三动量与五因子前瞻已分别于 11-18/19 登记，首批 20 日收益最早 12-17 收盘后评价 | 前瞻仅 21 决策日检验力不足，且缺外部只读哈希锚定；盘后榜单已接入新鲜度红灯与持仓清空二次确认 | [closing_update.md](closing_update.md) · [forward_selection.md](forward_selection.md) |

## 三、工程防错与治理进度（2026-12-02）

- **已落地**：按目标 `.duckdb` 路径绑定的统一短事务写锁 `exclusive_catalog_lock`（修复分钟/竞价同库写锁错配）；受控 HTTP 守卫 `http_guard`（补齐 iFinD/TeaJoin `trust_env=False` 与体积上限）；`scripts/teajoin.py` 强制 `--write` 门禁；`scripts/run_tests.py` 注入 `QUANT_WORKBENCH_DIR` 隔离本机工作区；清理盘后与挖掘链路 `pyarrow` 导入冲突；上线 `data_api`、`schemas`、`universe_rules`、`research_stats`、`ui/components` 及仓库棘轮护栏测试 `tests/test_repo_guardrails.py`；扩大 `mypy` 覆盖至 8 个核心边界模块。
- **尚未完成（下一步优先级）**：
  1. **工作区提交治理**：将此前混杂的 88 项未提交变更（分钟/竞价/龙虎榜/TeaJoin）与本次工程防错改进按专题拆分为清晰原子提交并推送；
  2. **研究主线纠偏**：用 `universe_rules` + `research_stats` + 已采 `opening_auction_daily` 真实竞价量建立市值中性化、容量感知的 **30–50 股组合回测**，停止追逐无容量微盘 Top4；
  3. **目录与数据库收敛**：将 ~260 个历史一次性战役模块迁入只读 `legacy_campaigns/`、把 4 层财务补丁物化为单版 Mart，并收敛 `state/` 下 428 个历史散落 `.duckdb`；
  4. **工作台四工作区重整**：按「今日决策 / 因子研究 / 实验与回测 / 数据与运维」重组导航、清理 960 行废弃一代 UI 并把全部 UI SQL 下沉至后端只读层。

范围限定沪深普通 A 股（保留历史退市，不含北交所）。未决风险与长期路线分见 [open_issues.md](open_issues.md) 与 [ROADMAP.md](ROADMAP.md)。
