# 文档生命周期总索引（Active / Frozen / Changelog / Artifacts）

> 为兼容历史文档既有相对链接，阶段验收专题与统计生成物暂保留原路径，但通过本总索引明确生命周期状态；新会话大模型请按 [AGENTS.md](../AGENTS.md) 路由表只按需读取 **Active** 文档，严禁将 **Frozen** 历史报告当成当前口径。

## 1. Active 核心规范与活跃专题（15 篇）

| 文档 | 大小 | 角色 |
| --- | ---: | --- |
| [architecture.md](architecture.md) | 8.5 KB | 系统架构与数据流 |
| [closing_update.md](closing_update.md) | 6.1 KB | 盘后日线与选股增量说明 |
| [data_contract.md](data_contract.md) | 50.6 KB | 数据口径与时点约束 |
| [data_dictionary.md](data_dictionary.md) | 67.1 KB | 历史与核心字段说明（权威列以 `quant_core.schemas` 为准） |
| [development_rules.md](development_rules.md) | 14.1 KB | 开发、研究、安全与交付细则 |
| [environment.md](environment.md) | 12.3 KB | 环境、测试隔离与外部凭据边界 |
| [glossary.md](glossary.md) | 3.6 KB | 冷启动必读 · 术语与防歧义对照表 |
| [lhb.md](lhb.md) | 6.7 KB | 龙虎榜与 TeaJoin 专题 |
| [minute_bars.md](minute_bars.md) | 23.1 KB | 1 分钟行情专题 |
| [open_issues.md](open_issues.md) | 15.5 KB | 未决风险清单 |
| [opening_auction.md](opening_auction.md) | 36.7 KB | 开盘集合竞价专题 |
| [PROJECT_STATE.md](PROJECT_STATE.md) | 6.1 KB | 冷启动必读 · 覆盖式现状快照 |
| [research_lab.md](research_lab.md) | 11.5 KB | 实验配置与任务执行说明 |
| [ROADMAP.md](ROADMAP.md) | 5.7 KB | 长期能力路线图 |
| [workbench.md](workbench.md) | 11.5 KB | 本地研究工作台说明 |

## 2. Changelog 过程流水归档

- [docs/changelog/2026-11_12.md](changelog/2026-11_12.md) — 原 `PROJECT_STATE.md` 顶部逐日流水归档
- [project_state_history.md](project_state_history.md) — 更早阶段项目状态历史

## 3. Frozen / Historical 阶段验收与历史研究专题（92 篇，仅追溯用）

`annual_recovery_v1.md`, `backtest_contract_correction.md`, `bulk_api_review.md`, `bulk_capacity_plan.md`, `bulk_capacity_results.md`, `bulk_download_plan.md`, `bulk_month_executor.md`, `bulk_stage1.md`, `cleanup_report.md`, `cross_month_pilot.md`, `csmar_financial.md`, `csmar_financial_source_plan.md`, `csmar_four_age_experiment.md`, `csmar_indicator_history.md`, `csmar_indicator_library.md`, `csmar_sector_statements.md`, `daily_factor_top4.md`, `december_mart_and_continuous_history.md`, `deletion_review.md`, `early_financial_inputs.md`, `early_history_extension.md`, `early_quote_conflict_review.md`, `factor_mining.md`, `financial_balance_scope.md`, `financial_continuity.md`, `financial_cutoff_audit.md`, `financial_data_admission.md`, `financial_expansion_design.md`, `financial_exploration.md`, `financial_field_versions.md`, `financial_fields.md`, `financial_repair_v2.md`, `financial_review.md`, `financial_source_comparison_20261109.md`, `financial_warehouse.md`, `forward_selection.md`, `github_preupload_check.md`, `github_upload_manifest.md`, `historical_replay.md`, `history_boundary_collection.md`, `history_continuity_and_identity_returns.md`, `history_month_manifest.md`, `history_scheduler_and_labels_v2.md`, `history_security_identity_audit.md`, `identity_alias_recovery.md`, `june_collection_acceptance.md`, `layout_restore.md`, `market_factor_history.md`, `market_formula_top4.md`, `may_july_collection_acceptance.md`, `migration.md`, `ml_complete_v9.md`, `ml_coverage_v7.md`, `ml_disclosure_v8.md`, `ml_finance_v4.md`, `ml_parent_v6.md`, `ml_profit_v5.md`, `pandadata_audit.md`, `pandadata_interface_review.md`, `post_open_returns.md`, `prediction_archive.md`, `price_volume_experiment_design.md`, `price_volume_experiment_tables.md`, `price_volume_experiments.md`, `profit_pilot_v1.md`, `project_state_history.md`, `quarterly_experiment_design.md`, `quarterly_experiment_tables.md`, `quarterly_experiments.md`, `quarterly_implementation_notes.md`, `rank_exit_history.md`, `rebuild_safety.md`, `representative_pilots_acceptance.md`, `research_methods_v1.md`, `research_reference_data.md`, `research_reference_results.md`, `research_workflow.md`, `review_delivery.md`, `security_attribution.md`, `selection_increment_v1.md`, `selection_style_v1.md`, `shsz_research_dataset.md`, `single_factor_gate.md`, `style_cap_v2.md`, `style_characteristics.md`, `style_coverage_v3.md`, `target_recovery_v1.md`, `top4_economic_review.md`, `top4_loss_attribution.md`, `validation_report.md`, `warehouse_architecture_reference.md`, `xgboost_open20_baseline.md`

## 4. Machine-Generated Artifacts（37 份统计 CSV/JSON/PNG，只读归档）

`ml_finance_v4_monthly.csv` (263KB), `quarterly_experiment_summary.json` (257KB), `research_reference_comparison.png` (253KB), `style_coverage_v3_monthly.csv` (171KB), `ml_complete_v9_monthly.csv` (157KB), `ml_complete_v9_local_monthly.csv` (125KB), `ml_coverage_v7_monthly.csv` (105KB), `ml_parent_v6_monthly.csv` (94KB), `ml_profit_v5_monthly.csv` (93KB), `csmar_sector_coverage.csv` (89KB), `style_characteristics_results_v1.json` (87KB), `ml_disclosure_v8_monthly.csv` (75KB), `profit_pilot_v1_monthly.csv` (73KB), `annual_recovery_monthly.csv` (63KB), `ml_finance_v4_summary.json` (62KB), `target_recovery_monthly.csv` (61KB), `style_coverage_v3_summary.json` (53KB), `research_reference_summary.json` (40KB), `profit_pilot_v1_summary.json` (36KB), `price_volume_experiment_summary.json` (32KB), `ml_complete_v9_summary.json` (31KB), `annual_recovery_summary.json` (28KB), `ml_complete_v9_local_summary.json` (22KB), `financial_continuity_monthly.csv` (22KB), `ml_coverage_v7_summary.json` (21KB), `style_cap_v2_monthly.csv` (21KB), `ml_disclosure_v8_summary.json` (19KB), `target_recovery_audit.json` (12KB), `financial_field_coverage_monthly.csv` (11KB), `financial_continuity_reasons.csv` (10KB), `research_methods_v1_summary.json` (9KB), `financial_exploration_monthly.csv` (8KB), `financial_repair_monthly_v2.csv` (8KB), `ml_parent_v6_summary.json` (8KB), `ml_profit_v5_summary.json` (5KB), `profit_pilot_evidence_gaps.json` (5KB), `target_recovery_summary.json` (3KB)
