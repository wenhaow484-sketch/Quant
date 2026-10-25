# 新数据库的运行环境

新实现使用现有 Conda 环境 `pandadata`（Python 3.12），本轮不安装、升级依赖，也不修改 Anaconda base。先在项目根目录确认解释器，再运行命令：

```powershell
conda activate pandadata
python -c "import sys; print(sys.executable)"
python scripts/run_tests.py
python scripts/warehouse.py sample
```

`sample` 默认仅显示固定小样本计划，不登录、不联网、不创建数据输出。测试使用合成数据和项目忽略目录中的隔离临时文件；通过测试不能证明真实行情、金融口径或全市场覆盖可信。

| 组件 | 已知环境与处理方式 |
| --- | --- |
| Python | 既有环境为 3.12.15，实际使用前以解释器输出为准 |
| pandas | 既有核验版本 3.0.6，用于 DataFrame 和标准化 |
| DuckDB | 既有核验版本 2.0.0，用于 Parquet 读写及独立 warehouse catalog |
| NumPy | 既有核验版本 1.26.4 |
| PandaData | 本适配器仅审阅并接受 SDK 1.0.4；其他版本停止真实认证，须重新审阅 |
| PyArrow | 既有版本 26.0.0 与当前 NumPy 存在导入冲突；本项目 Parquet 编解码使用 DuckDB，不依赖 PyArrow |
| 机器学习工具 | 本阶段不训练 XGBoost，也不安装研究扩展依赖 |

上述组件版本沿用既有环境核验记录，不是跨机器的依赖锁文件。不要为修复 PyArrow 而直接升级现有 NumPy。未来确有额外依赖需求时，先核对 SDK 兼容性，再评估独立研究环境。

## 配置和数据边界

配置读取顺序为显式 `--config`、`QUANT_CONFIG`、被忽略的 `config/local.toml`、`config/settings.example.toml`。模板使用通用数据根目录，本机实际数据根目录由本地配置或 `QUANT_DATA_ROOT` 指定。`warehouse_v1` 是新的独立子目录；程序不扫描旧 Parquet 目录，也不把旧库当作新 catalog。

被 Git 跟踪的文档和模板使用同一份通用版本，不保留手工维护的本机替代版。已有 `config/local.toml` 保留在本地且不纳管；实际配置优先级、数据根和新 catalog 的只读查询已在[清理与配置核验报告](cleanup_report.md)中验证。旧测试库位置重建为空库不影响新 warehouse 查询。

认证信息只从 `PANDA_DATA_USERNAME` / `PANDA_DATA_PASSWORD`、兼容的 `DEFAULT_USERNAME` / `DEFAULT_PASSWORD` 或本地配置的 `[pandadata]` 节读取。密码和 Token 不得作为 CLI 参数、聊天内容、日志或 Git 文件保存。`PANDA_DATA_BASE_URL` 可以覆盖网关，但默认及长期配置应使用供应商确认、证书有效的 HTTPS 地址。

真实小样本采集需要有效账号、接口权限及可用网关：

```powershell
python scripts/warehouse.py sample --write
```

首次调用逐个保存 Raw，后续默认重用哈希校验通过的已完成请求，实现中断恢复。`--refresh` 会重新请求并生成新批次，用于显式的历史修订；不会覆盖原始文件。真实 API 是否成功，以该次本地运行报告为准；本文不预先声明本轮采集成功。

## HTTPS 检查与一次性 HTTP 授权

2026-10-25 的匿名探测未携带账号、密码或 Token：

| 地址 | 观察 |
| --- | --- |
| `https://pandadata.pandaaiquant.com` | TLS 校验失败，校验码 62，证书主机名不匹配 |
| `https://pandadatamcp.pandaaiquant.com` | TLS 校验通过；根路径 HEAD 返回 404。它是官方 OAuth MCP 入口，不能据此当成 SDK REST 网关 |
| `https://www.pandaaiquant.com` | TLS 校验通过，根路径 HEAD 返回 200 |

没有因上述失败关闭 TLS 校验或自动降级。用户仅授权了本次两只股票、12 个有限业务请求使用官方 HTTP 网关；在此授权内的命令是：

```powershell
python scripts/warehouse.py sample --write --allow-http-once
```

该开关仅影响本次 Provider，会临时选用官方固定 HTTP origin，不改本地配置、环境变量或 SDK 安装文件。不能将本次授权当作以后运行的默认许可，也不要把 HTTP 地址永久写入配置。

适配器去掉 SDK 登录请求中冗余的 Basic Authorization，避免发送可还原原密码的 Basic 头；JSON 登录仍发送用户名和密码 MD5，业务接口仍发送 Token。HTTP 下这些信息缺少传输保护，MD5 和 Token 仍有被截获、重放的风险；去掉 Basic 头不等于获得 HTTPS 保护。若服务拒绝这种登录方式，应报告失败，不能静默恢复 Basic。

## 查询入口

```powershell
python scripts/warehouse.py query --sql "SELECT stock_code, trade_date, close FROM candidate.daily_prices ORDER BY trade_date, stock_code LIMIT 10"
python scripts/warehouse.py query --sql "SELECT count(*) AS n FROM research.daily_prices"
```

查询命令只接受单条 SELECT，通过新 catalog 中的已登记快照建立内存查询视图。`candidate.*` 可查询通过结构门的候选数据；金融口径和覆盖率未通过验收前，`research.*` 保持空表。

接口与历史研究边界见 [PandaData 说明](pandadata_audit.md)。本地运行报告、Raw、Core、catalog 及旧数据备份均不上传 Git。
