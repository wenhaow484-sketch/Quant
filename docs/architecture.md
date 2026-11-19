# 量化研究系统架构

数据沿 Raw、Core、Mart、研究发布四个环节流转。研究输入由清单中的相对路径与 SHA-256 唯一确定。实时前瞻另存真实接收时间、决策截止与追加事件。工作台读取登记版本。仓库保存代码、无秘密模板、合成测试与必要文档，真实行情、财报、模型和账本位于配置的数据根。

| 环节 | 输入与职责 | 消费方 |
| --- | --- | --- |
| 采集 | 统一限流和请求台账，每次请求保留参数、批次、接收时间与 Raw 内容。手工财务导出按 DES 和原件哈希登记。 | 历史质量门、实时回执、证据复查 |
| Core | 对齐沪深历史身份、名单、交易日、行情单位及普通/后复权开盘价。按报告期保存财报版本和可用日期。 | 跨月接缝、月度财务面板 |
| Mart | 用信号时已知的数据生成候选、特征，记录标签实现日及有效性。财报修订按公司、报告期和科目生效。 | 单因子研究、季度模型与同池对照 |
| 研究运行 | 冻结候选、训练边界、特征、成本、调仓参数、代码与版本；训练只用已成熟标签。 | 全池预测、订单、持仓、每日净值与分项归因 |
| 前瞻模拟 | 保留决策前输入、原分数与意向。独立行情回执支持模拟成交、费用、估值和逾期退出。 | 开盘前准时率、收盘对账与到期评价 |
| 工作台 | 仅绑定本地服务。任务通过显式入口启动；页面筛选和浏览只读已发布数据，草稿和命名存于独立本地工作区。 | 研究者复核和下一轮预登记 |

## 模块与证据

`market_factor_sources` 核验早期和冻结 Core，`market_factor_store` 发布独立的月度特征、覆盖率和版本索引。`market_formula_store` 将登记表达式绑定解释器和行情输入。`market_factor_diagnostics` 按稳定身份接入单独验收的开盘标签。财务覆盖、冻结训练和前瞻模拟各自沿用其登记版本。[来源与运行方式](market_factor_history.md)

`market_seams` 在两个相邻月的 Core 均通过后，核对覆盖整个月对的独立复权开收盘报价，按原始请求批次登记证明。`reports/market_seams_v1` 的当前指针随每条通过的接缝原子更新。行情因子发布绑定其中一个不可变版本，历史批处理也可复用相同凭据。`market_seam_audit` 将固定候选池的前后差异、缺失原因及逐股复算结果写入 `reports/market_factor_seam_audit_v1`，工作台按所选月分区查找匹配的审计。

`early_monthly_acceptance` 跟随早期行情验收，登记新增月份在接缝补齐前的实际版本。行情发布任务消费通过的接缝。收益窗口的前后交易日与独立报价齐全后，`early_window` 从本地凭证生成多期限标签。窗口合并到最新行情检查点时，会再次核对每个依赖月的 Core 和标签分区。任务状态与失败记录位于 `reports/market_monthly_acceptance_v1`。[后台任务与月份验收](market_factor_history.md)

2011 年 12 月的前序行情由独立月度计划验收，通过 `early_warmup` 绑定早期计划、接缝证据和补齐前的行情版。行情因子发布在 `context_months` 中绑定该月，供滚动窗口与标签验收读取。研究时间轴及月度回补分母沿用 2012 年起的正式月份。

- 路径来自 `quant_core.config.load_settings`。数据根下的 `warehouse_v1` 管理 Raw、Core、Mart、模型、报告和状态库。DuckDB 只按清单读取 Parquet，锁和不可变发布控制并行及重试。月度行情和跨月任务使用各自的版本与核验收据。[仓库实现和分区细节](warehouse_architecture_reference.md) · [数据字典](data_dictionary.md)
- 训练与标签边界由 `lab_data`、`lab_training` 和研究契约组织。连续账户通过 `lab_account` 和组合撮合实现，按前收盘权益分别核算持仓、仓位、费用和拒单。因子与行业暴露以及应计增量均单独发布。[连续账户](selection_increment_v1.md) · [逐股账本](security_attribution.md) · [风格归因](selection_style_v1.md) · [财务对照](financial_review.md)
- `forward_campaign`、`forward_selection_campaign` 和 `forward_shadow` 分别组织三动量档案、五因子同池评分与模拟账户。归档保存模型或规则、预测截止日和发布快照，晚到或缺失的输入保留原状态。[三动量事件](prediction_archive.md) · [五因子登记和对账](forward_selection.md)
- `ui/` 使用发布读取器核对版本并裁剪查询。单股透视从当前选中实验追到同一证券日的原始输入和订单。[工作台入口、交互和只读边界](workbench.md)
