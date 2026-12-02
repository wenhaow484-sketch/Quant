# 核心术语与防歧义对照表（Glossary）

面向新会话大模型与研究者快速对齐内部词汇，禁止将不同领域的同名词混用。

## 一、极易混淆的同名概念（务必区分）

| 简称 | 领域 | 唯一标准标识 | 精确含义 |
| --- | --- | --- | --- |
| **回测 A/B/C** | 回测撮合 | `BacktestContract` A / B / C（`backtest_contract.py`） | A = 旧当日终量否决+代码升序；B = 移除终量前视（`posttrade_only`）；C = B + `stable_identity_hash` 打破精确同分 |
| **财务 A/B/C** | 财务证据时钟 | `Clock Tier` A / B / C（`financial_exploration`） | 按公告披露日可得性划分的财务时点时钟等级（常规 / 延迟 / 严格核验），**与回测 A/B/C 完全无关** |
| **月度 `entry_candidate`** | 历史月行情 | `market_factor_sources.py` | 已剔除 ST、停牌、身份警告的历史可入池标记 |
| **盘后 `entry_candidate`** | 盘后日线 | `closing_update_v1` | **历史上保留了 ST**；新代码统一使用 `quant_core.universe_rules.eligible_universe()` 显式剔除 ST 与次新股 |

## 二、高频内部术语与代码标识符

| 内部简称 | 代码标识符 / 路径 | 准确含义与使用边界 |
| --- | --- | --- |
| **唯一公共读入口** | `quant_core.data_api` | 新代码读取盘后日线、分钟、竞价、财务、龙虎榜的首选只读门面（替代空表 `lake.research.*` 与默认旧版 `v4` 的 `ml_finance_data`） |
| **机器可读 Schema** | `quant_core.schemas` | 核心表字段、DuckDB 类型、主键与枚举的单一事实源，由 `tests/test_repo_guardrails.py` 自动核验 |
| **冻结 V9** | `ml_complete_release_v9.json` | 第 9 代历史 PIT 机器学习财务面板基础版（八项模型列） |
| **财务补缺版 / 最新财务** | `target_recovery_v1`（`data_api.read_financial(..., version='latest')`） | 在 V9 上叠加 `profit_pilot -> annual_recovery -> target_recovery` 公告补缺后的最新财务特征 |
| **智能选股·待核** | `verification_status='screen_unverified'` / `status='screen_provisional'` | 仅由智能选股原报且缺独立专用行情复核的开盘竞价暂采值；`data_api.read_auction()` 默认 `verified_only=True` 将其排除 |
| **竞价底表 vs 正式视图** | `auction_base_daily` vs `opening_auction_daily` | 底表仅含独立核验结果（未核准处为 NULL）；正式视图对剩余缺口左连暂采报价并附加 `verification_status` |
| **原包 / 回执** | `raw/` + `manifest.json` + `raw_sha256` | 外部供应商原始返回内容及其不可变 SHA-256 指纹 |
| **T∪S** | 市场交易名单 ∪ 状态发现名单 | 构造历史候选股票池分母的并集方式，避免遗漏停牌证券 |
| **双门槛** | `min(mean IC, mean RankIC) > 0.03` | 单因子挖掘的历史初筛阈值（新研究须额外叠加市值中性化残差 IC、Newey-West t-stat 与 BH-FDR） |
| **21 相位 / 调仓起点** | `phase ∈ [0, 20]` | 21 日调仓周期下的 21 个独立起始交易日，防止单一起点偶然性 |
| **身份哈希基准** | `IdentityHash`（`lab_training.py`） | 同候选池内按固定盐值 + 日期 + 稳定身份哈希排序的无信号随机基线 |
| **置零压力净值** | `stress_equity = equity - stale_value` | 假设期末停牌/退市滞后估值持仓全部归零后的保守净值 |
| **不可交易纯报价模拟** | `UNTRADABLE_QUOTE_ONLY`（`research_stats.py`） | 存在单笔超全天 100% 成交量或 ≥25% 成交超日量 1% 的模拟账本，禁止视作可实盘策略 |
| **准入批次** | `forward_selection_campaign` | 前瞻对照在首个决策日前通过时点核验并锁定的输入批次 |
