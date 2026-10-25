# 2026-10-25 安全备份及旧项目处理

本页记录最初重建阶段：先盘点、复制并验证恢复，再整理代码。该阶段永久删除为 0，未执行 DROP、删除原行情、移动原数据库、Git 提交或远程推送。随后用户明确授权的旧测试库及指定 QMT Parquet 清理已完成，最新状态见[清理报告](cleanup_report.md)，不将本页历史状态当作当前待办。

## 已验证备份

成功备份位于项目本地 `archive/rebuild_20261025_e7933747/`，被 Git 忽略。它包含本地专用配置及历史供应商数据，不能上传或作为普通代码附件分享。

| 内容 | 备份及验证 |
| --- | --- |
| 活动项目 65 个文件 | project/，逐文件 SHA-256 和大小校验，包含任务开始时全部 7 个本地差异 |
| 原数据根 256 个文件，17,898,477 字节 | data/ 完整复制；哈希、大小及原文件未变化检查 |
| 原 DuckDB | data/db/quant.duckdb；无非空 WAL 时复制；原文件哈希未变化 |
| 数据库恢复演练 | restore_test/ 独立复制；仅在恢复副本中重建外部 Parquet 视图指向备份文件 |
| 对象计数 | main.daily_price = 0；main.prices_daily = 243；恢复副本与原库一致 |
| 旧 Parquet | 1 个文件成功读回 243 行，哈希与原件一致 |
| Git 发布及本地旧历史 | history.bundle；git bundle verify 成功；原 main 和仅本地旧历史引用均保留 |

manifest.json 保存文件清单、哈希、数据库对象定义及验证结果；它含本机路径，仅本地保存。备份仍在同一物理盘，能够覆盖本轮整理回滚，不能代替异盘灾备。

实施结束再核对原 256 个文件的 SHA-256、大小和修改时间，均与备份前清单一致；原库对象仍为 0 / 243 行。恢复验证器又在 `.tmp/legacy-restore-694bdfbda5a547fb8a95c5cdaa705c89` 中恢复数据库、导入 Git bundle 并通过 `git fsck`。新 warehouse 的文件不属于原清单，也未覆盖任何原文件。

可重复执行恢复核验：

```powershell
python scripts/verify_legacy_backup.py --manifest archive/rebuild_20261025_e7933747/manifest.json
```

核验不覆盖备份或原件；数据库恢复只在 `.tmp` 的独立目录进行。需要回滚代码时先停止运行、另行保存当前改动，再从 project/ 或 retired/ 选择性恢复。不要直接覆盖现有数据库：先复制到新的恢复目录、校验对象和外部文件，再单独批准切换。本地 history.bundle 可在隔离目录 clone 验证，禁止把本地旧备份引用推送远程。

## 已执行的可逆整理

| 原位置 | 处理 |
| --- | --- |
| src/quant_core、scripts、tests | 原实现整体移至成功备份 retired/ 对应目录；在原位置从零实现新链路 |
| research/xgb_stock_selection | 旧 5 个 notebook 及说明移至 retired/；新目录只保留研究前置约束说明 |
| config/pandadata_reference.json、pandadata_schema.example.json | 原文件移至 retired/config/，避免旧字段/状态映射误用；公开参考链接保留于新文档 |
| 原数据库与旧 QMT/PTrade CSV、Parquet、原始审计 | 原地保留，不纳入新 warehouse 显式文件清单，不再由活动程序读取 |
| 历史审计结论 | 提炼保留在 pandadata_audit.md、data_contract.md；原始证据留本地备份 |

任务开始的 7 个本地差异为 `.gitignore`、`AGENTS.md`、`README.md`、`config/settings.example.toml`、`docs/environment.md`、`docs/pandadata_audit.md`、`research/xgb_stock_selection/README.md`。原件均已复制；本轮更新这些活动文件以反映新系统并移除本机路径。本机数据根保存在被忽略的 config/local.toml，原凭据保留，模板可移植。后续正常提交应逐文件审查，不执行 git add -f，不把本地配置、归档、原始数据或报告原文提交。

## 原库依赖和隔离

`main.prices_daily` 的 SQL 引用旧 `parquet/market/daily` 文件；`main.daily_price` 为空。旧脚本及教学入口曾引用这些对象，现均已退出活动代码。新查询只使用新 catalog 登记的 Core 文件，不读取旧库，也不从数据根使用通配扫描。因此可以保留旧原件而不污染新系统。

当时提出的具体对象、文件及回滚前提见 [清理范围记录](deletion_review.md)。上述备份原件继续保留；后续执行结果和新的操作前备份见清理报告。
