# Codex 项目工作规范

本项目唯一主要代码根目录为 `<project_root>`，数据根目录默认为 `<data_root>`。所有任务以用户明确范围为准，不擅自扩展策略、供应商或工程复杂度。

用户已选择恢复标准工程目录：src、scripts、config、tests、research、docs、archive。后续沿用这套结构，中文说明写入文档，不自动重命名工程目录或恢复中文菜单。工程目录与运行方式见 README。

## 项目接续与架构

新聊天以本仓库磁盘文件为持久上下文，不假定继承其它聊天的完整记录。首次进入项目时阅读 README 中的目录、运行环境与核心命令，再按任务读取有关代码和文档；先检查实际工作目录、Git 工作区和所用 Python。若是独立工作树，核对分支、提交及是否包含所需本地修改，不假定与 `<project_root>` 内容实时同步。

| 位置 | 职责 |
| --- | --- |
| `src/quant_core` | 配置、数据标准化、日期和质量检查、只读存储、可复用因子与快照处理 |
| `scripts` | CLI 薄入口、只读审计、测试入口；旧数据目录 scripts 不再作为维护入口 |
| `research/xgb_stock_selection` | 现有 notebook 与研究说明；采集依赖 PTrade，完整训练尚未验证 |
| `research/factors`、`industry_momentum`、`leader_agent`、`order_flow` | 独立研究位置，按实际任务逐步实现 |
| `config`、`tests`、`docs` | 配置模板、自动测试、工程及研究记录 |

默认数据位置由 `config/settings.example.toml` 声明：`db/quant.duckdb` 为现有库，`raw` 保存供应商原始行情，`parquet/market/daily` 为旧派生数据；`parquet/qmt/unverified/daily`、`research` 和 `audit` 为按需创建的新输出目录。这些路径均位于 `<data_root>`。代码归档在仓库 `archive/originals`，被 Git 忽略且不作为数据库备份。

使用 `quant_core.config.load_settings()`：显式配置路径优先于 QUANT_CONFIG，其次 config/local.toml 和模板；QUANT_DATA_ROOT 覆盖数据根目录。不要在活动代码中写死数据绝对路径。临时环境变量、被忽略的本地配置和凭据不保证随新聊天或新工作树继承；外部数据目录权限以当次会话为准。

## 环境与核心命令

优先复用 Conda 环境 `pandadata`，解释器 `已验证环境中的 python`，Python 3.12。新聊天先核对 `sys.executable`，不假定 conda 已自动激活。2026-10-24 实查 pandas 3.0.6、duckdb 2.0.0、numpy 1.26.4、panda_data 1.0.4；PyArrow 26.0.0 与 NumPy 存在导入冲突，核心 Parquet 读写使用 DuckDB。

从 `<project_root>` 运行以下命令；若终端没有激活环境，用上述解释器的绝对路径代替 python：

```powershell
conda activate pandadata
python -c "import sys; print(sys.executable)"
python scripts/run_tests.py
python scripts/audit_sources.py --archived-copies --profile-market
python scripts/lesson01.py
python scripts/lesson02.py
python scripts/create_view.py --limit 5
python scripts/csv_to_parquet.py
python scripts/qmt_data.py
python scripts/data_audit/audit_pandadata.py
```

测试使用隔离的临时数据，可在授权任务内直接执行。`audit_sources --archived-copies` 只读核验项目保存的原件副本；省略该参数时核验初始化的历史源路径，桌面旧 Quant 目录当前不存在会如实报 missing。市场扫描随数据规模增长需评估成本。转换默认 dry-run，QMT 默认不调用 API，教学 SQL 仅在内存运行。真实写新派生文件须显式使用 `--write`，并拒绝覆盖已有目标。

xgboost、scikit-learn、ipykernel 和真实年度快照当前缺失。不要把离线测试通过说成完整研究或在线采集成功。PandaData 适配与审计代码已保留，实际接口验证进展及限制见 `docs/pandadata_audit.md`；依赖细节见 `docs/environment.md`，当前问题见 `docs/open_issues.md`。

## 代码与操作规则

1. Python 尽量模块化，公共功能放在 `src/quant_core`，关键逻辑使用中文注释；脚本只组织参数和调用。
2. 修改之前先阅读相关文件、README 和现有测试，搜索已有实现，避免重复开发。桌面旧项目和数据目录的旧 scripts 仅为历史原件，后续只维护本仓库。
3. 修改后执行与变更匹配的必要测试。优先 `pandadata` 环境和标准库 unittest；网络/API 测试必须明确区分真实执行、离线测试和未测试。
4. 现有数据库默认只读。未经用户确认，禁止删除表、替换视图、覆盖历史数据或移动数据库。高风险操作必须先列出影响、停止写入与连接、制定并验证备份和回滚方案。
5. 原始行情不可随意修改；保留供应商原始记录与来源。派生数据写新文件，不覆盖已有文件。测试只使用合成数据、只读真实数据或临时目录。
6. 不同供应商接入必须先明确证券代码、交易日、时区、复权方式、成交量/额单位、停牌填充、历史成分和可用时间，再标准化。未知口径标为 unknown，未经审计不得宣称可用于回测。
7. 历史回测必须考虑幸存者偏差、未来函数、停复牌和退市；股票池、ST、上市时间及行业归属须使用历史时点信息。标签不能进入特征，训练边界须排除尚未实现的标签；验证候选不能依赖未来标签是否有效。另须明确涨跌停、成交约束、费用与公司行为。
8. API 凭据从环境变量或被忽略的本地配置读取，不能写入代码、notebook 输出、日志或 Git。提交前检查暂存区；大型行情、库文件、模型和归档原件不纳管。
9. 每次完成任务说明修改文件、执行结果、测试范围及尚未解决的问题，不把合成测试通过表述为历史数据或策略有效。
10. 不擅自删除旧文件，不为了整齐移动数据，不擅自扩大任务。正常可逆代码修改和必要测试在已授权范围内直接完成。
11. 优先复用 `pandadata`（Python 3.12），禁止擅自修改 Anaconda base。依赖冲突先诊断并提出独立环境方案；不得把 QMT/PTrade 平台函数假装成本地可用 SDK。
12. 使用 `quant_core.config.load_settings()` 获取路径，禁止在活动代码中写死桌面目录、旧 scripts 目录或数据绝对路径；默认路径只在配置模板中声明。
13. 不自动推送远程仓库，需用户明确指示。结束时用实际 Git 输出报告未暂存、已暂存、未跟踪文件，以及未合并分支、冲突和额外工作树；不要将被忽略的 archive 或缓存误报为未合并工作。
14. 多个聊天共享本地目录时避免同时改同一文件；创建独立工作树前先明确任务需要。工作树中的改动是否进入主目录，必须以实际分支/提交/检出状态核实，不能只依据聊天已结束。

常用测试：`python scripts/run_tests.py`。审计记录在 `docs/audit`，运行方式见 README。
