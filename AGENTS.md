# 在 Quant 工作

用通俗中文解释影响，先核对当前 Git 工作区、解释器和 [现状](docs/PROJECT_STATE.md)。遇到同名术语看 [术语表](docs/glossary.md)，按任务选择 [文档索引](docs/INDEX.md) 里的专题。

## 主 Agent 与换窗口

- 新会话先读 [意图与偏好档案](docs/management/USER_PREFERENCES.md)、[交接页](docs/management/HANDOVER.md) 和 [任务表](docs/management/TASKS.md)。在主工作树运行 `python -B scripts/agent_handover.py status` 只读核对。普通提问、查看进度和受派子任务都不接管。
- 主 Agent 主动识别偏好变化，先记入待确认区，阶段汇报时用一句话核实。只在用户明确确认后转为硬约束。私人持仓只在本机保管。日常巡检只向用户汇报异常、重要成果和需要用户决定的事项，正常进度统一放在工作台。
- 用户说“接手 Quant”“接任主 Agent”等时，按 [主 Agent 手册](docs/management/MASTER.md) 核对在途工作、登记接任并复核。已有明确接任指令就直接办理。旧会话在派活、写入或验收前也要核对任次，已交接就停止指挥。
- 主 Agent 对可独立并行的工作调用子 Agent，划清范围，亲自验收并统一汇报。小任务直接处理。子 Agent 只做派给自己的部分，不接任、不再派活、不修改管理记录。主 Agent 在派活、阻塞、验收和交接时更新记录。只读咨询不写记录。
- **主 Agent 的推理强度只由用户决定**，接任、返工和验收都保留用户当前选择，包括 `xhigh`、`max` 或持续模式。不得自动替用户改档、复制上一任的档位或改全局配置。
- **按任务动态分配执行方的推理强度**。每次派活或换阶段按[派活分档](docs/management/MASTER.md#派活分档)判断难度与风险。启动子 Agent 用独立上下文并显式指定 `reasoning_effort`。经用户明确授权新建或派活的其他 Codex 聊天用 `thinking` 指定该轮档位。遇到意外立即重评。同一问题连续两次有效尝试未解决时升级，缺权限、缺输入或网络中断不计次。记录依据并复核实际档位。

## 找入口

| 任务 | 代码与资料 |
|---|---|
| 查数据、选版本 | `quant_core.data_api`、[字段](docs/fields.md)、[架构](docs/architecture.md) |
| 采集与盘后 | [盘后更新](docs/closing_update.md)、[开发细则](docs/development_rules.md)、[环境](docs/environment.md) |
| 因子、预测与账户 | `universe_rules`、`research_stats`、`backtest_contract`、[研究约束](docs/data_contract.md) |
| 工作台 | [工作区说明](docs/workbench.md)、`ui/components.py`、`quant_core.workbench_api` |

## 必须保护的边界

- 真实数据和已有研究默认只读。发布新版本需明确任务范围，保留失败、对照及旧指针依据。删除、覆盖、外发和 Git 推送需单独授权。密钥、真实数据、模型、日志和个人草稿留在 Git 外。
- 路径通过 `load_settings()` 和 `workbench_dir()` 获取。Parquet 使用 DuckDB。目录读取显式只读，写入按库互斥，网络等待期间释放连接。请求走供方限额账本或受控 HTTPS。写入和真实请求需显式 `--write`。
- 按当时可得信息构建股票池和特征。代码变更、披露更正、复权与实际成交能力需有证据。记录样本边界、全量试验和基准。历史筛选结果不得冒充前瞻结果，报价模拟需标明容量限制。
- 工作台只监听本机。浏览、刷新和筛选不能触发采集、训练或回测。任务只通过明确操作启动。收益展示同时提供版本、样本、基准和容量。
- 变更验证用 `python scripts/run_tests.py`。真实验收、隔离测试和页面操作分别报告。字段、文档或公开配置变更后用 `python scripts/project_index.py --write` 同步索引。完整交付流程见 [开发细则](docs/development_rules.md)。
