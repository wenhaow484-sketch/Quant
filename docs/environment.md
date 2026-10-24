# Windows 与现有 Conda 环境

2026-10-24 实查 pandadata 环境中的 `python`，未修改 Anaconda base 或 pandadata 的任何包。

| 项目 | 观察结果 |
| --- | --- |
| Python | 3.12.15 |
| pandas | 3.0.6，可导入并运行 |
| duckdb | 2.0.0，可只读打开旧库，完成临时库与 Parquet 测试 |
| numpy | 1.26.4，可运行 |
| panda_data | 发行元数据版本 1.0.4；本次没有登录或调用 SDK |
| pyarrow | 发行元数据版本 26.0.0，但导入失败：要求 NumPy 2.0+，实际 1.26.4 |
| xgboost / scikit-learn / xtquant / pytest / ipykernel | 本次环境发行包列表未发现；在线/模型研究不可据此宣称已跑通 |

优先在 Anaconda Prompt 激活 pandadata。Codex 本次直接调用环境 python.exe，未改系统 PATH 或 conda 配置。该工具会话中直接启动 `conda.exe` 曾报 Windows DLL 重定位错误，不等于用户交互式 Anaconda Prompt 必然同样故障。

PyArrow 问题是包依赖不兼容，追加 DLL 搜索路径后仍得到同样的 NumPy 版本要求。不要为它直接升级现有 NumPy，以免影响 PandaData SDK。核心流程使用 DuckDB 读写 Parquet，不依赖 PyArrow。若未来必须用 `pandas.to_parquet` 或研究扩展包，应先确认 PandaData 支持的版本，再选择相容组合或建立独立研究环境；需由后续任务明确授权。

`pyproject.toml` 的 research/dev extras 是依赖建议范围，不是已验证的锁定环境。当前机器的观察版本也不是跨机器通用锁文件。完整在线采集需要另行验证 API、认证、配额、终端连接和字段口径。

离线测试使用标准库 unittest，无需安装 pytest。测试入口将临时目录设置为项目内被忽略的 `.tmp/tests`，避开本会话 Windows 沙箱系统临时目录的写入限制。
