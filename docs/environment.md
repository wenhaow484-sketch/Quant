# 新数据库的运行环境

基础数据实现使用现有 Conda 环境 `pandadata`（Python 3.12），不修改 Anaconda base。研究、工作台和可选验证依赖使用各自隔离环境。先在项目根目录确认解释器，再运行命令：

```powershell
conda activate pandadata
python -c "import sys; print(sys.executable)"
python scripts/run_tests.py
python scripts/warehouse.py sample
```

`sample` 默认仅显示固定小样本计划，不登录、不联网、不创建数据输出。测试使用合成数据和项目忽略目录中的隔离临时文件；通过测试不能证明真实行情、金融口径或全市场覆盖可信。

`scripts/run_tests.py` 为合成测试创建临时配置，各用例可以指定自己的数据根。只有显式设置 `QUANT_WORKBENCH_REAL_TEST=1` 或 `QUANT_WORKFLOW_REAL_TEST=1` 时，相应的真实仓库验收才在合成测试结束后读取调用者的数据配置。

| 组件 | 已知环境与处理方式 |
| --- | --- |
| Python | 既有环境为 3.12.15，实际使用前以解释器输出为准 |
| pandas | 既有核验版本 3.0.6，用于 DataFrame 和标准化 |
| DuckDB | 既有核验版本 2.0.0，用于 Parquet 读写及独立 warehouse catalog |
| NumPy | 既有核验版本 1.26.4 |
| PandaData | 本适配器仅审阅并接受 SDK 1.0.4；其他版本停止真实认证，须重新审阅 |
| PyArrow | 既有版本 26.0.0 与当前 NumPy 存在导入冲突；本项目 Parquet 编解码使用 DuckDB，不依赖 PyArrow |
| 机器学习工具 | 冻结基线和量价实验使用XGBoost3.2.0、SciPy1.17.1，复用`.tmp/ml_baseline_deps`；2026-11-05再次核实全套版本，未安装/升级。旧A/B/C契约对照仍只读预测，无须导入XGBoost |

上述组件版本沿用既有环境核验记录，不是跨机器的依赖锁文件。不要为修复 PyArrow 而直接升级现有 NumPy。未来确有额外依赖需求时，先核对 SDK 兼容性，再评估独立研究环境。

## Windows 无法激活时

2026-11-18 在普通 Windows 进程中验证 `conda.exe --version` 返回 25.5.1，`conda.exe run -n pandadata python` 正常导入 pandas 和 DuckDB。临时 PowerShell 内的 `conda` 是外部程序，直接 `conda activate pandadata` 后 Python 仍指向 base。可用下列命令明确选环境。

```powershell
conda.exe run -n pandadata python -B -c "import duckdb,pandas,sys; print(sys.executable, duckdb.__version__, pandas.__version__)"
conda.exe run -n pandadata python -B scripts/warehouse.py sample
```

另在受限执行器复现了 `conda.exe` 的 Windows DLL 重定位错误。此时 base Python 模块仍能读取环境清单，通过该清单找到的 `pandadata` 解释器已实际运行只读采集计划。
```powershell
$envInfo = python -m conda info --envs --json | ConvertFrom-Json
$quantEnv = @($envInfo.envs | Where-Object { (Split-Path -Leaf $_) -eq 'pandadata' })
if ($quantEnv.Count -ne 1) { throw '未找到唯一的 pandadata 环境' }
$quantPython = Join-Path $quantEnv[0] 'python.exe'
& $quantPython -B -c "import duckdb,pandas,sys; print(sys.executable, sys.version.split()[0], duckdb.__version__, pandas.__version__)"
& $quantPython -B scripts/warehouse.py sample
```

第一行的 `python` 需指向装有 Conda 的 base 解释器；若当前命令指向其他环境，可指定安装目录中的 base Python。此次验证使用 Python 3.12.15、DuckDB 2.0.0、pandas 3.0.6。普通 Windows 与受限进程的结果分别记录，沿用现有 base 与 PowerShell 配置。

## 合成测试与 CI

在全新的 Python 3.12 虚拟环境一次安装研究锁与测试依赖，运行与 GitHub Actions 相同的检查。工作台选装的 Streamlit/Plotly、财报公告核对所需的 PyMuPDF、pdfplumber、requests，以及开发工具在 `pyproject.toml` 分组定义。实验使用版本锁，基础包允许兼容版本。

```powershell
python -m pip install -r requirements-research-lab.txt -e ".[workbench,filings,checks]"
python -m ruff check src scripts ui tests
python -m ruff format --check src/quant_core/security_day.py ui/security_day.py tests/test_security_day.py tests/browser_security_day.py
python -m mypy
python scripts/run_tests.py
```

静态错误扫描覆盖活动 Python 目录。格式和类型检查从新个股查询边界起步。CI 使用完整 Git 历史校验冻结实现，只运行隔离合成测试。Playwright Python 包用于合成的浏览器验收入口回归。真实浏览器联测另需 Chrome 与本机发布库。[工作流定义](../.github/workflows/offline-tests.yml)

Windows 受限会话在 Streamlit AppTest 建立 asyncio 本机 socketpair 时可能停在 `socket.accept`。本次在允许本机回环通信的普通 Windows 会话复测菜单切换和 13 个合成工作台用例，全部通过；数据仍指向隔离临时目录。

## 配置和数据边界

配置读取顺序为显式 `--config`、`QUANT_CONFIG`、被忽略的 `config/local.toml`、`config/settings.example.toml`。模板使用通用数据根目录，本机实际数据根目录由本地配置或 `QUANT_DATA_ROOT` 指定。`warehouse_v1` 是新的独立子目录；程序不扫描旧 Parquet 目录，也不把旧库当作新 catalog。

被 Git 跟踪的文档和模板使用同一份通用版本，不保留手工维护的本机替代版。已有 `config/local.toml` 保留在本地且不纳管；实际配置优先级、数据根和新 catalog 的只读查询已在[清理与配置核验报告](cleanup_report.md)中验证。旧测试库位置重建为空库不影响新 warehouse 查询。

认证信息只从`PANDA_DATA_USERNAME` / `PANDA_DATA_PASSWORD`、兼容的`DEFAULT_USERNAME` / `DEFAULT_PASSWORD`或本地配置的`[pandadata]`节读取。密码和Token不得作为CLI参数、聊天内容、日志或Git文件保存。网关配置即使被`PANDA_DATA_BASE_URL`覆盖，也必须通过官方固定域名、标准端口及无认证信息/路径/查询参数检查。

TeaJoin 中转的 Key 放在同一份本机 `config/local.toml` 的 `[teajoin]` 下，字段名为 `token`。运行 `python scripts/teajoin.py check` 可纯本地核对配置；`probe` 与 `query` 会发送真实外网请求并可能激活 Key 有效期，必须显式附带 `--write`。[连接与龙虎榜查询](lhb.md#teajoin-中转)

iFinD 开盘竞价访问凭据仅通过环境变量 `IFIND_API_ACCESS_TOKEN` / `IFIND_API_REFRESH_TOKEN` 提供，不落盘至仓库文件。个人工作区默认在 `.quant-workbench/`，可通过环境变量 `QUANT_WORKBENCH_DIR` 覆盖（`scripts/run_tests.py` 在合成测试中自动将其隔离至临时目录）。

真实小样本采集需要有效账号、接口权限及可用网关：

```powershell
python scripts/warehouse.py sample --write
```

首次调用逐个保存 Raw，后续默认重用哈希校验通过的已完成请求，实现中断恢复。`--refresh` 会重新请求并生成新批次，用于显式的历史修订；不会覆盖原始文件。真实 API 是否成功，以该次本地运行报告为准；本文不预先声明本轮采集成功。

## 官方HTTP长期权限与HTTPS模式

2026-10-25 的匿名探测未携带账号、密码或 Token：

| 地址 | 观察 |
| --- | --- |
| `https://pandadata.pandaaiquant.com` | TLS 校验失败，校验码 62，证书主机名不匹配 |
| `https://pandadatamcp.pandaaiquant.com` | TLS 校验通过；根路径 HEAD 返回 404。它是官方 OAuth MCP 入口，不能据此当成 SDK REST 网关 |
| `https://www.pandaaiquant.com` | TLS 校验通过，根路径 HEAD 返回 200 |

上表保留当时的匿名检查事实。2026-11-01用户明确授予项目长期HTTP/API权限：默认可使用官方固定HTTP origin，不再逐次确认请求次数。旧一次性HTTP开关继续兼容；当前普通命令无需额外许可参数：

```powershell
python scripts/warehouse.py sample --write
python scripts/warehouse.py sample --write --https-only
```

默认HTTP是明确的项目策略，不是发生TLS错误后的隐式回退；不改本地配置、环境变量或SDK安装。`--https-only`选择HTTPS并严格校验证书，失败正常报错，不改用HTTP或关闭证书校验。HTTP/HTTPS均只接受`pandadata.pandaaiquant.com`及对应标准端口，所有重定向均阻断，MCP入口和其他域名不能作为SDK凭据发送目标。

适配器去掉 SDK 登录请求中冗余的 Basic Authorization，避免发送可还原原密码的 Basic 头；JSON 登录仍发送用户名和密码 MD5，业务接口仍发送 Token。HTTP 下这些信息缺少传输保护，MD5 和 Token 仍有被截获、重放的风险；去掉 Basic 头不等于获得 HTTPS 保护。若服务拒绝这种登录方式，应报告失败，不能静默恢复 Basic。

网络控制依据实际接口分模块，分钟与日线各有独立的频率和流量预算，详见[分钟库额度与对账](minute_bars.md#额度与对账)。认证和其他尚未核对额度的接口沿用模板中的保守参数。跨进程账本保留失败、重试及未结请求预留，其他客户端产生的流量需要与账号后台对照。`--max-new-calls 0` 明确指定缓存重放。

此次权限调整完成317项全量离线回归及30项权限/计量专项回归，原测试保留并更新旧权限断言，新增9项测试。覆盖超过旧30/64/7000次门槛、统计跨重启、零请求重放、域名/重定向/Token保护、80%上限、未知传输预留，以及只释放旧次数门槛暂停而不放开质量/身份阻断。使用合成数据并禁止网络；实际新增业务/认证均0，1,517个既有数据文件和台账哈希未变，70个月/209任务冻结计划验证通过，SDK及本地配置未改。此结果仅验证权限和控制机制，不是新的金融数据验收。

## 查询入口

```powershell
python scripts/warehouse.py query --sql "SELECT stock_code, trade_date, close FROM candidate.daily_prices ORDER BY trade_date, stock_code LIMIT 10"
python scripts/warehouse.py query --sql "SELECT count(*) AS n FROM research.daily_prices"
```

查询命令只接受单条 SELECT，通过新 catalog 中的已登记快照建立内存查询视图。`candidate.*` 可查询通过结构门的候选数据；金融口径和覆盖率未通过验收前，`research.*` 保持空表。

接口与历史研究边界见 [PandaData 说明](pandadata_audit.md)。本地运行报告、Raw、Core、catalog 及旧数据备份均不上传 Git。

## 冻结量价实验复现环境

网页端研究任务使用独立的 `.tmp/research-lab-venv`。Python 3.12 下核验的三种算法及依赖版本见 [research-lab 依赖文件](../requirements-research-lab.txt)，安装与解释器配置见[网页研究环境](research_lab.md#研究解释器)。它与下述冻结实验环境分别运行。

2026-11-18 的研究方法验收在该研究虚拟环境补装 PyMuPDF 2.1，用于已有的合成财报 PDF 来源回归；它不是模型训练的必要依赖。页面测试使用独立工作台环境，机器学习/PDF 测试使用研究环境，未修改 Conda `pandadata` 或 Anaconda base。全套与分环境复测结果见[验收记录](research_methods_v1.md#验证与限制)。

固定季度研究和预测留档复用同一研究环境及上述隔离方式，没有安装、升级或改动PandaData、base、前端环境。新增命令及实际资源记录见[季度报告](quarterly_experiments.md)。Windows受限运行若系统临时目录拒绝访问，可把当前测试进程的`TEMP`/`TMP`设到仓库忽略的隔离临时目录；不要因此关闭测试或质量门。

在已激活`pandadata`的项目根目录设置`$env:PYTHONPATH='.tmp/ml_baseline_deps'`后运行`scripts/experiment.py`。本轮实际版本为Python3.12.15、NumPy1.26.4、pandas3.0.6、DuckDB2.0.0、XGBoost3.2.0、SciPy1.17.1。入口核对原基线版本；不一致则停止解释差异，不自动安装或降级。现有前端虚拟环境、PandaData和Anaconda base均不修改。依赖未安装的其他机器先评估独立研究环境，不将本机忽略目录当作已随仓库交付。

读取Parquet继续使用DuckDB。CPU hist固定4线程；特征按月处理，DuckDB分别限制768MB/1024MB查询内存。运行清单记录进程峰值工作集、耗时、输入文件体积和输出体积；峰值是Windows进程实际高水位，非所有机器的资源承诺。所有CLI实验操作阻断socket连接，不触发PandaData采集。设计、命令与结果见[量价实验](price_volume_experiments.md)。
