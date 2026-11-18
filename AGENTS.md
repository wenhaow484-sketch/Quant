# Codex 项目工作规范

本项目是以 Python 为主的个人 A 股量化研究系统，方向包括历史数据工程、因子研究、XGBoost 选股和策略回测。采用简单、模块化、可维护的架构，不为未明确的未来需求过度设计。

当前策略投资范围为沪深普通 A 股，保留相关历史退市证券；北交所不在当前研究范围。

以本 Git 仓库为唯一主要代码目录，真实行情、DuckDB 和 Parquet 保存在独立数据目录；数据根通过本地配置或环境变量确定，不把个人电脑的绝对路径作为通用默认值。保留 src、scripts、config、tests、research、docs、archive 标准结构。

## 项目接续与文档

新聊天以本仓库磁盘文件为持久上下文，不假定继承其他聊天记录。先阅读 README、[长期路线](docs/ROADMAP.md)、[当前状态](docs/PROJECT_STATE.md)和有关代码、测试、文档，检查实际目录、Git 工作区、分支、提交及 Python；独立工作树另核对所需本地修改，不假定配置、凭据或内容同步。明确本次服务阶段、范围、输入、输出和验收标准；重要架构调整先分析依赖、影响和迁移方案。不扩大用户范围；发现明显错误的金融逻辑应指出并说明影响。任务结束更新真实状态，不把计划或部分检查写成已完成。

| 文档 | 职责 |
| --- | --- |
| [AGENTS.md](AGENTS.md) | 简洁的长期开发规则，不堆放一次性授权和运行结果 |
| [README.md](README.md) | 项目介绍、实际目录、环境及运行方式 |
| [docs/architecture.md](docs/architecture.md) | 系统架构、存储、流程和模块边界 |
| [docs/data_contract.md](docs/data_contract.md) | 字段及金融口径契约；详细逐列映射见配套数据字典 |
| [docs/open_issues.md](docs/open_issues.md) | 重要未解决问题及限制 |

架构或字段语义变动须同步更新对应文档，详细证据放专题记录。当前 PandaData/Parquet/DuckDB 的实现状态和研究准入范围以文档及实际质量报告为准；旧 QMT/PTrade 不作为活动依赖，不恢复兼容接口，既有研究结论保留在 [PandaData 记录](docs/pandadata_audit.md)。

## 环境和命令

优先复用 Conda `pandadata`、Python 3.12，不擅自修改 Anaconda base。依赖冲突先诊断，再提出必要的环境方案；具体版本、SDK 限制和安装状态见 [环境说明](docs/environment.md)，使用前核实，不将历史核验版本当作永久现状。

```powershell
conda activate pandadata
python -c "import sys; print(sys.executable)"
python scripts/run_tests.py
python scripts/warehouse.py sample
```

使用 `quant_core.config.load_settings()` 获取路径；显式配置、`QUANT_CONFIG`、`config/local.toml`、模板依次选择，`QUANT_DATA_ROOT` 覆盖数据根。活动代码不写死数据绝对路径，不混扫旧数据、备份或不同快照。写入边界和真实调用参数以当前 CLI 及 README 为准。

## 数据、研究与工作台

工作前按改动范围阅读[完整执行细则](docs/development_rules.md)，其中各项原规则继续适用。

- 保持 Raw 原值、批次和接收时间，Core 明确单位与稳定身份，Mart 使用时点可得的财务和交易信息。复用已登记接口，新接口先核实官方文档、本机 SDK 和候选方法。冻结版本、失败记录、报告期修订、原件和未判定字段均须可追溯。[Python 与数据工程](docs/development_rules.md#python-与数据工程)
- 因子、训练、标签、信号、订单、撮合、估值和诊断各自遵守决策时钟。前瞻证据按真实接收和预测提交时间形成。停牌、退市和未经证实的回收按契约保留，收益报告包括费用、滑点和失败成交。[金融研究正确性](docs/development_rules.md#金融研究正确性)
- 页面仅读取绑定版本，监听 127.0.0.1，个人状态写入忽略目录。交付可展示的结果须同步工作台，验证真实页面和关键交互。[工作台细则](docs/development_rules.md#前端与交互式研究工作台)

## 数据库、账号与网络安全

现有数据优先只读。破坏性修改先核实范围、备份和恢复。PandaData 项目授权限已核验的官方固定域名和已登记的研究用途，当前客户端上限为每分钟 240 次、每日 4 GB，认证、失败与重试均计数。沿用统一节流、可恢复写入及质量门。凭据、真实数据、模型和运行日志留在 Git 外。[授权范围、传输、账号与写入边界](docs/development_rules.md#数据库账号与网络安全)

## 测试与交付

以合成和临时数据跑相关测试，真实数据只读核验；如实说明受阻检查、证据限制与发布状态。交付前查看文件、暂存区、其他任务状态、工作树和远端差异。每项独立功能单独提交，用户授权后正常推送，核对远端提交 ID。保留来源未明的并行工作。交付报告列明数据库变化、测试、提交、推送及剩余工作。[测试细则](docs/development_rules.md#测试与交付) · [版本交付与协作](docs/development_rules.md#git-与协作)
