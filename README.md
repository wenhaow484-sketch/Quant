# A 股量化研究项目

本仓库管理量化研究代码、配置模板、离线测试和必要说明。行情、数据库、模型、凭据及审计原始响应保存在独立的数据目录，不随代码提交。当前完整模型训练和历史成交回测尚未验证，工程测试通过不代表数据可信或策略有效。

## 目录

```text
src/quant_core/              配置、只读存储、行情标准化、因子和数据质量
scripts/                     CLI 薄入口、只读审计和测试入口
research/xgb_stock_selection/ PTrade notebook 和研究约束
research/                    其它独立研究位置
config/                      可提交模板；local.toml 仅本地
tests/                       unittest 合成数据与假客户端测试
docs/                        数据口径、环境、审计用法和待办
```

## 环境与运行

使用 Python 3.12，优先复用已有 pandadata 环境，先核对 `sys.executable`。运行脚本不要求安装本项目；不自动修改 Anaconda base 或升级依赖。已检查的环境和限制见 [环境说明](docs/environment.md)。

从仓库根目录运行：

```powershell
python -c "import sys; print(sys.executable)"
python scripts/run_tests.py
python scripts/lesson01.py
python scripts/lesson02.py
python scripts/create_view.py --limit 5
python scripts/csv_to_parquet.py
python scripts/qmt_data.py
python scripts/data_audit/audit_pandadata.py
```

`lesson01` 仅连接已有库并列出对象；`lesson02` 只使用内存合成数据；`create_view` 只在内存预览；转换默认 dry-run；QMT 默认不调用 API；PandaData 审计默认只显示计划。首次运行真实数据入口之前，应先准备本地数据和配置。

## 数据位置与凭据

配置优先级：显式配置文件 → `QUANT_CONFIG` → 被忽略的 `config/local.toml` → `config/settings.example.toml`；`QUANT_DATA_ROOT` 最后覆盖数据根目录。

上传模板采用可移植默认值 `~/quant_database`，由 `load_settings()` 展开为当前用户的数据根目录。本机既有数据应通过本地配置或 `QUANT_DATA_ROOT` 指向原位置；不要移动原数据来适配模板。

```powershell
Copy-Item config/settings.example.toml config/local.toml
# 编辑被忽略的 local.toml，将 paths.data_root 设置为已有数据根目录的绝对路径。
```

数据根目录下的相对约定：`db/quant.duckdb`、`raw/`、`parquet/market/daily/`、`parquet/qmt/unverified/daily/`、`research/`、`audit/` 和 `reports/pandadata/`。子路径禁止越界。现有数据库默认只读；派生结果仅在显式 `--write` 后写新文件，拒绝覆盖。

PandaData 凭据从 `PANDA_DATA_USERNAME`、`PANDA_DATA_PASSWORD` 或被忽略的本地配置读取。`.env.example` 只解释变量，不会自动加载。不要把密码或 Token 写入代码、命令参数、notebook 输出、日志或 Git。供应商接入和报告约束见 [PandaData 审计说明](docs/pandadata_audit.md)。

## 研究边界

- [数据口径](docs/data_contract.md)：代码、日期、复权、量额单位、停牌及来源未经核实的字段保持 unknown。
- [XGBoost 研究](research/xgb_stock_selection/README.md)：采集依赖 PTrade 平台函数，真实年度快照及训练依赖尚未齐备。notebook 默认阻止 API 和写出；04/05 仍为占位。
- [待办与风险](docs/open_issues.md)：历史股票池、ST/退市、未来可得信息、标签边界、交易执行和公司行为需要继续验证。

`scripts/audit_sources.py` 保留用于本机迁移原件完整性核验，其默认迁移 JSON 清单和 archive 原件仅在原机保留，不随远程克隆提供。远程克隆可运行合成数据测试；需要核验真实原件时，必须另行取得本地证据并显式配置。

## 协作与 Git

遵循 [AGENTS.md](AGENTS.md)。新会话先核对 Git 根目录、分支、工作区和解释器，不假定其它会话状态。原始数据不可随意修改，供应商原始记录与口径必须保留；完整回测需处理历史成分、停复牌、退市、标签隔离和成交费用。

Git 仅管理代码、模板、测试和必要文档。本机迁移记录、审计原始输出、参考附件、归档、凭据、数据库及模型均不上传。任何远程推送须由用户明确授权；不得上传全部本地引用或覆盖远程已有内容。
