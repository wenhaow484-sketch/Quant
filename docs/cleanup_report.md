# 通用文件统一与旧数据库清理报告

日期：2026-10-25。用户本轮明确授权在确认废弃、完成备份恢复验证和连接检查后清理旧测试库及旧 QMT Parquet；Git 提交与推送仍等待最后确认。本轮没有修改业务 Python 代码、AGENTS.md 长期规范或本地凭据。

## 七个历史差异文件

通过 GitHub 连接器只读核对了仓库 `wenhaow484-sketch/Quant`：仍为 Private，远程 main 为 `9e6e684a8ed6e0bbffc8b9799885f53c0838c0f2`。七个远程文件的 blob 均与本地 HEAD 对应版本一致；当前工作区不同是尚未发布的新架构、规范及说明变更，不能直接用远程旧内容覆盖。

| 文件 | 处理及当前状态 |
| --- | --- |
| `.gitignore` | 通用规则；补回历史本机记录忽略项，不再仅依赖本机 `.git/info/exclude`；仍排除 local.toml、数据、归档及日志 |
| `AGENTS.md` | 完整保留本轮开始时最新规范，包括“任务完成后的版本交付流程”；与操作前备份 SHA-256 相同 |
| `README.md` | 共用通用版本，明确单一本地配置及新旧数据库位置的不同职责 |
| `config/settings.example.toml` | 默认 `~/quant_database`，无真实凭据及个人绝对路径；提示已有 local.toml 不可覆盖 |
| `docs/environment.md` | 通用环境、配置优先级及安全边界；不保存本机真实路径 |
| `docs/pandadata_audit.md` | 保留历史金融研究约束和有限验证边界，无需本机替代版本 |
| `research/xgb_stock_selection/README.md` | 保留通用研究前置条件，无 QMT/PTrade 活动依赖 |

本机数据根及必要凭据已在被忽略的 `config/local.toml` 中；此次复核确认本地配置内容未改变，无需重复迁移或覆盖。没有使用 assume-unchanged、skip-worktree、clean/smudge filter 或其他方式隐藏已跟踪文件差异。历史原件只作被忽略的备份，不作为另一套活动文档。

七个文件仍会显示正常的待提交开发差异；本轮没有执行提交推送，因此不声称当前工作区已与 GitHub 同步。用户确认后按正常提交/推送发布这份通用版本，之后无需把本机文档“还原”成私人版本。首次克隆仍须独立建立 local.toml。

## 废弃对象检查

旧测试库逻辑路径 `db/quant.duckdb`：仅有 `main.daily_price` 空表和 `main.prices_daily` 视图，视图读取旧 QMT Parquet 共 243 行。不存在其他用户表、视图、自定义函数或序列，没有发现 PandaData 数据或新系统管理信息。新系统代码及 catalog 视图均不引用该库或目标旧 Parquet。

PandaData catalog 位于独立 `warehouse_v1/catalog.duckdb`；其输入批次、快照与 Core 数据均保留。旧库不是新系统 catalog，重建空库不代表重新创建或迁移了 PandaData 数据库。

## 备份、恢复和执行结果

操作前备份：项目本地 `archive/cleanup_20261025_ce8341de/`，被 Git 忽略，包含本机配置和供应商数据，不能上传。

| 内容 | 备份及核验 |
| --- | --- |
| 活动项目及本地配置 | project/ 共 44 个文件，逐文件 SHA-256 校验，保留最新 AGENTS.md 和全部七个历史差异文件 |
| 旧测试库 | data/db/quant.duckdb，274,432 字节，文件哈希与操作前一致 |
| 指定旧 Parquet | data/parquet/market/daily/600000_SH_2025.parquet，13,809 字节，可读 243 行 |
| 恢复演练 | restore_test/quant.duckdb；仅在恢复副本将视图指向备份 Parquet，查询行数恢复为 0 / 243 |
| 操作证据 | manifest.json、execution.json、post_checks.json，仅本地保存，记录完整路径、哈希、依赖及结果 |

变更前及变更时均验证文件独占访问。实际操作同时持有两个目标的 Windows 无共享句柄，活动文件连接会使清理停止；没有强制结束进程。[Microsoft 文件共享规则](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)及[句柄删除标记](https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_disposition_info)是该检查和操作的依据。

已执行范围仅为：

1. 删除备份已验证的旧 `db/quant.duckdb`，在同位置发布预先创建并验证的新空库，大小 12,288 字节；用户表和用户视图均为 0，旧 daily_price/prices_daily 均不存在。
2. 删除指定 `parquet/market/daily/600000_SH_2025.parquet`；没有递归删除目录，也没有删除其他 Parquet。

操作前数据根共 300 个文件；除这两个目标外，其余 **298 个文件的 SHA-256、大小及修改时间均未变化**，包括 PandaData warehouse 全部文件。旧 CSV、原始审计、数据根旧 scripts 和其他历史数据保留。没有删除整个数据目录，早先备份也全部保留。

## 回滚方法

需要回滚时先停止相关连接，将当前空库另存为新备份，再从本次 data/ 副本恢复旧数据库及指定 Parquet到原相对路径；校验文件哈希和原库 0 / 243 行。不能只恢复旧库而遗漏它依赖的 Parquet。恢复演练副本的视图指向备份目录，不应直接当作原库覆盖。回滚范围仅这两个文件，不触碰 warehouse；实际覆盖或切换另按明确授权执行。

备份与原件同盘，适合本轮回滚，不代替异盘灾备。

## 配置、测试与安全检查

- 默认 load_settings() 选择被忽略的 local.toml；在清除配置相关环境覆盖后，仍解析到既有本机数据根和独立 warehouse。
- 通用模板、QUANT_DATA_ROOT、显式配置与 QUANT_CONFIG 的优先级共四组核验通过；未把实际 E 盘路径写入被跟踪文件。
- 用实际配置只读查询新 Core：日线 27 行、27 个唯一业务键，正式 research 日线 0 行，快照保持 `d1983568d7bd46ca93b986ce181aa891`。
- `python scripts/run_tests.py`：58 项全部通过，耗时 13.552 秒。另用合成文件验证了活动句柄阻止独占访问、持锁时阻止新访问和删除后关闭行为。
- 本轮没有调用 PandaData API，没有沿用之前的 HTTP 临时认证授权。量额、复权和历史状态未知项仍未变，候选数据继续为 UNVERIFIED。
- 提交候选文件、暂存区、路径和凭据检查结果及实际 Git 文件清单见下节；本地配置、归档、数据库及行情均不在候选清单中。

## Git 待交付清单

以下是相对当前 HEAD 的累计待交付文件，包括此前重建与规范维护的未提交内容；不把它们误报为本轮新增的业务实现。本轮主要更新通用配置说明、旧库清理状态及忽略规则，并新增本报告。AGENTS.md 原内容未改。清单中的“删除”表示旧代码退出活动项目，原物理文件已在更早的归档中保留。

<!-- generated-git-manifest -->

累计文件数：新增 22、修改 17、删除 29。本轮未暂存、未提交、未推送；本地 HEAD 仍为 `9e6e684`。

当前可纳管活动文件共 44 个；安全扫描未发现已知实际凭据、本机绝对路径、数据库或真实供应商数据文件。通用规则命中仅为合成测试中的虚构凭据和拒绝非法URL用例。暂存区无变更；索引隐藏标记为0。

### 新增

- `config/sample_plan.json`
- `docs/architecture.md`
- `docs/bulk_download_plan.md`
- `docs/cleanup_report.md`
- `docs/data_dictionary.md`
- `docs/deletion_review.md`
- `docs/rebuild_safety.md`
- `docs/validation_report.md`
- `scripts/verify_legacy_backup.py`
- `scripts/warehouse.py`
- `src/quant_core/codec.py`
- `src/quant_core/lake.py`
- `src/quant_core/maintenance.py`
- `src/quant_core/normalize.py`
- `src/quant_core/pipeline.py`
- `src/quant_core/provider.py`
- `tests/test_lake.py`
- `tests/test_maintenance.py`
- `tests/test_normalize.py`
- `tests/test_pipeline.py`
- `tests/test_provider.py`
- `tests/test_security.py`

### 修改

- `.env.example`
- `.gitignore`
- `AGENTS.md`
- `README.md`
- `config/settings.example.toml`
- `docs/data_contract.md`
- `docs/environment.md`
- `docs/open_issues.md`
- `docs/pandadata_audit.md`
- `pyproject.toml`
- `requirements.txt`
- `research/xgb_stock_selection/README.md`
- `scripts/_bootstrap.py`
- `scripts/run_tests.py`
- `src/quant_core/__init__.py`
- `src/quant_core/config.py`
- `src/quant_core/quality.py`

### 删除

- `config/pandadata_reference.json`
- `config/pandadata_schema.example.json`
- `research/xgb_stock_selection/notebooks/01_构建动态股票池.ipynb`
- `research/xgb_stock_selection/notebooks/02_获取行情计算因子.ipynb`
- `research/xgb_stock_selection/notebooks/03_检查清洗数据.ipynb`
- `research/xgb_stock_selection/notebooks/04_训练与验证模型.ipynb`
- `research/xgb_stock_selection/notebooks/05_策略回测.ipynb`
- `scripts/audit_sources.py`
- `scripts/create_view.py`
- `scripts/csv_to_parquet.py`
- `scripts/data_audit/audit_pandadata.py`
- `scripts/lesson01.py`
- `scripts/lesson02.py`
- `scripts/qmt_data.py`
- `src/quant_core/data_quality/__init__.py`
- `src/quant_core/data_quality/checks.py`
- `src/quant_core/data_quality/pandadata_audit.py`
- `src/quant_core/data_sources/__init__.py`
- `src/quant_core/data_sources/pandadata.py`
- `src/quant_core/datasets.py`
- `src/quant_core/dates.py`
- `src/quant_core/factors.py`
- `src/quant_core/market.py`
- `src/quant_core/qmt.py`
- `src/quant_core/storage.py`
- `tests/data_audit/__init__.py`
- `tests/data_audit/test_pandadata_audit.py`
- `tests/test_core.py`
- `tests/test_entrypoints.py`
