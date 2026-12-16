# 当前项目状态

沪深普通 A 股个人研究系统，包含历史退市证券，排除北交所。数据按用途和证据分级。已发布的行情可供研究，实际成交、因果时点和策略准入需单独核验。

## 从哪里看最新结果

| 想知道什么 | 权威来源 |
|---|---|
| 换窗口接任、在途任务与验收 | [用户约束](management/USER_PREFERENCES.md) · [主 Agent 交接页](management/HANDOVER.md) · [任务表](management/TASKS.md) · [接任流程](management/MASTER.md) |
| 首轮数据检验和补证 | [分母、差异、版本与剩余风险](management/PHASE_ONE.md) · `python -B scripts/collection_evidence.py` |
| 盘前是否准予出单 | [盘前契约](management/PREMARKET.md) · `python -B scripts/premarket.py status` · 未验收时无订单 |
| 各域最新日期、实际覆盖、版本可用性 | `python scripts/dataset_tools.py status`，工作台「数据与运维」 |
| 盘后缺口、历史补库是否放行 | `python scripts/after_close.py status --full` 核对五域质量，`python -B scripts/minute_bars.py status` 单看历史传输许可、进程心跳和下一日 |
| 当日榜单与昨日表现 | 「今日决策」和 `python scripts/closing_update.py status --pool both`，以原封榜和回顾时点为准 |
| 正式发布和数据恢复 | `python scripts/research_registry.py status`、[迁移和恢复演练](recovery.md) |
| 研究证据、账户和容量 | 「因子研究」「实验与回测」，同时看版本、样本、基准与容量 |
| 代码架构、字段和遗留版本 | [架构](architecture.md) · [字段](fields.md) · [文档索引](INDEX.md) · [配置登记](../config/REGISTRY.json) |
| 工作台入口和验收 | [操作说明](workbench.md) · [界面验证](workbench.md#验收与边界) |
| 架构改造、分钟指针和已清理副本 | [Phase 0 至 8 记录](refactor_delivery.md) · [恢复副本](recovery.md#分钟补库临时版本) |

## 仍需跟进

- 分钟补库、价格差异、板块历史名单和未成熟标签随新数据变化。原分钟规则通过的行也存在成交均价超出展示高低价、或量额合计与日值不同的情况。涉及真实成交、分钟极值、止损或滑点的使用须另核。
- 低成交金额榜单沿用既有规则。事后补算与开盘前封存分开看。五因子前瞻保留暂停状态。
- 旧实验包含缺少完整实现源码的版本。研究结论和早期覆盖数字按对应发布复核，见 [历史快照](changelog/2026-12.md) 和 [风险清单](open_issues.md)。

本页只维护状态来源与持续约束。变更证据按月保存在 [变更记录](changelog/2026-12.md)。
