# 项目工作规范（AI 编码代理与协作红线）

本项目是以 Python 为主的个人 A 股量化研究系统（沪深普通 A 股，保留历史退市，不含北交所），核心栈为 **Python 3.12 + 不可变 Parquet + DuckDB + 本地 Streamlit 工作台**。保持简单、模块化、可维护，不为未明确需求过度设计。

## 一、新会话冷启动（≤ 20 KiB，严禁跳过）

不假定继承任何历史聊天记录。新会话启动时只需先读这 **3 份精简入口文档** 并核查 Git 工作区与解释器：
1. 本文件 [AGENTS.md](AGENTS.md)（硬红线与路由表）
2. [当前状态快照](docs/PROJECT_STATE.md)（覆盖式实时现状与待办）
3. [术语与防歧义对照表](docs/glossary.md)（防止同名黑话误读，如回测 A/B/C ≠ 财务 A/B/C）

其余长文档**按任务域按需加载**，不要一次性通读全部文档耗尽上下文：

| 任务领域 | 按需必读文档 | 唯一推荐代码入口 |
| --- | --- | --- |
| 读取任意已发布数据 | [数据字典](docs/data_dictionary.md)（查列） | `quant_core.data_api` + `quant_core.schemas` |
| 因子研究 / 回测 / 组合 | [开发细则·金融研究](docs/development_rules.md#金融研究正确性)、[数据契约](docs/data_contract.md) | `universe_rules`、`research_stats`、`backtest_contract` |
| 采集 / 外部 API / 并发锁 | [开发细则·安全与数据](docs/development_rules.md#数据库账号与网络安全)、[环境说明](docs/environment.md) | `provider`、`request_control`、`http_guard`、`locking.exclusive_catalog_lock` |
| 本地研究工作台 (`ui/`) | [开发细则·工作台](docs/development_rules.md#前端与交互式研究工作台)、[工作台说明](docs/workbench.md) | `ui/components.py` + `quant_core.data_api` |
| 分钟 / 竞价 / 龙虎榜专题 | 对应专题：`docs/minute_bars.md` / `docs/opening_auction.md` / `docs/lhb.md` | `minute_catalog` / `opening_auction` / `lhb_catalog` |

## 二、代码与存储硬红线（已由 CI `tests/test_repo_guardrails.py` 强制门禁）

1. **唯一读门面**：新代码统一通过 `quant_core.data_api` 读取收盘日线、分钟、竞价（默认 `verified_only=True`）、财务（`version='latest'`）与龙虎榜；严禁误调空表 `lake.research.*` 或旧默认 `v4` 的 `ml_finance_data.load_month`。
2. **路径与隔离**：统一经 `quant_core.config.load_settings()` 与 `workbench_dir()` 解析路径，禁止活动代码出现硬编码个人盘符；合成测试经 `scripts/run_tests.py` 强制隔离 `QUANT_CONFIG` 与 `QUANT_WORKBENCH_DIR`。
3. **并发锁按库绑定**：凡写入 DuckDB 目录库，必须在短事务外使用 `locking.exclusive_catalog_lock(db_path)`，严禁业务层各自发明互不互斥的锁名。
4. **禁止 PyArrow 回潮**：`pandadata` 环境 NumPy 为 1.26.4 与 PyArrow 冲突，活动代码（`src/`、`scripts/`）读写 Parquet 统一使用 DuckDB，禁止新增 `import pyarrow`。
5. **外部网络守卫与 `--write` 门禁**：PandaData 沿用 `provider.py` + `request_control.py`（账户合计 300 次/分、5 GiB/日，分钟/日线/市场交易与资金分账）；其他外部源必须经 `quant_core.http_guard`（HTTPS 域名白名单、`trust_env=False`、禁重定向、响应体上限与凭据回显阻断）；凡触发真实外网请求或写盘的 CLI 子命令必须要求 `--write`。
6. **UI 严格只读与防误导**：`ui/` 仅监听 `127.0.0.1`，禁止新增 `duckdb` 直连或目录扫描；展示回测收益须通过 `ui/components.py` 在首屏不可折叠地并列呈现版本、容量评级、样本边界与基准提示。

## 三、研究正确性与文档纪律

- **防过拟合与可交易性**：新量价公式须通过 `research_stats.validate_economic_formula()`（阻断复权价 × 未复权股数混算与未复权价跨日滚动）；新股票池统一用 `universe_rules.eligible_universe()`（显式剔除 ST、停牌、次新股与极低流动性）；单因子评价须报告市值中性化残差 IC、Newey-West t-stat 与累计试验账本 FDR；违背物理成交容量的模拟必须标注 `UNTRADABLE_QUOTE_ONLY`。
- **禁止顶部追加日记**：更新 [PROJECT_STATE.md](docs/PROJECT_STATE.md) 须原地覆盖最新快照，过程流水按月写入 `docs/changelog/YYYY-MM.md`；修改核心表结构须同步更新 `quant_core.schemas`（CI 自动校验）。

## 四、环境、测试与 Git 交付

```powershell
# 优先复用 pandadata (Python 3.12)；离线静态检查与全量测试见 .tmp/review-ci-py312
python scripts/run_tests.py
python scripts/warehouse.py sample
```

- 现有真实数据默认只读；破坏性修改先核实范围、备份与恢复方案并获授权。
- 凭据、真实数据、模型和日志留在 Git 外；交付前核对 `git status`、diff、未提交并行工作与测试结果。每项独立功能单独提交，**未经明确授权不执行 `git push` 或 `reset`/`checkout` 覆盖他人/并行改动**。详细规则见 [完整执行细则](docs/development_rules.md)。
