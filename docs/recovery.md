# 数据迁移、核验和恢复演练

先核实数据根、发布清单和预期版本。迁移使用新的空目录，保留旧根与历史库，直到业务验收和独立备份恢复都完成。以下示例在仓库根目录运行，`python` 指项目 Python 3.12 环境。脚本默认不联网。

## 先决定保留什么

| 类别 | 保留内容 | 可重建范围 |
|---|---|---|
| 根目录样本库 | 样本快照选择、原始来源和审计记录 | 只能用于样本验证 |
| 七个活动域库 | 请求与额度、盘后报价、分钟、竞价、龙虎榜、同花顺、前瞻回执 | 有完整清单的查询视图可按相对路径重绑 |
| 月度市场、跨月桥接、历史调度 | 请求次数、失败重试、批次、预算和断点 | 按原账本续跑，无法从行情行数推回请求史 |
| 跨月 Mart | 当前选择、历次发布和质量证据 | 依赖完整时可重建投影视图。原始发布决策需保留 |
| 其他历史专项 | 证据库、试点账本及独立回执 | 只供追溯。缺证或无法打开的文件默认保留 |
| 财务物化、查询副本、研究总索引 | 版本清单和输入输出指纹 | 可从已验收上游重算。仍被旧快照引用的物化文件要留存 |
| 正式实验 | `reports/research_registry_v1/accepted`、各族发布、模型、源码、失败尝试与依赖输入 | 可重建索引，缺失的原始数据、旧源码和个人状态无法从索引推回 |

## 只读盘点

```powershell
python scripts/warehouse_recovery.py inventory
python scripts/warehouse_recovery.py duplicates
python scripts/research_registry.py verify
```

`inventory` 对样本库和 `state/**/*.duckdb` 用 `read_only=True` 读取表行数和视图定义，不执行旧视图。出现无法打开的库时仍列出其余结果，最终返回非零退出码。正在写入的库应在任务结束后另行核验。

`duplicates` 只考察 Core、Mart、models 下的 Parquet。按同大小候选计算完整 SHA-256，按设备号和文件身份排除硬链接。只报告逻辑字节上界。相同字节仍可能被多个不同版本指向。任何删除或替换前，需要逐路径反向核对所有清单、外部脚本及备份，列出可恢复副本、预计实际收益和失败风险，另行确认。脚本不提供删除操作。

## 生成和验证快照

```powershell
python scripts/dataset_tools.py freeze --output .tmp/input.json --write
python scripts/dataset_tools.py verify --snapshot .tmp/input.json
python scripts/warehouse_recovery.py drill --snapshot .tmp/input.json --output .tmp/restore-test --write
```

- `freeze` 只写清单。省略 `--output` 时，按内容指纹保存至 `reports/research_snapshot_v1/<sha256>.json`。已有文件仅接受指纹完全相同的重试。持续更新中两次读取若不一致，本次冻结作废。
- `verify` 可附加 `--sha256` 校验预期版本。逐一核对选定发布的直接查询输入，避开临时副本。这一步会读取较多数据。它不递归验证所有采集回执，也不判断交易是否能成交。
- `drill` 需要含六域的快照，输出位置必须不存在且与数据根分离。源文件和复制后的文件均核对哈希。程序重建所选龙虎榜全部月绑定，在新根读回三张表，比较样例证券。其余五域对日线、分钟、竞价、财务和指数目录分别比对代表性样本。演练目录只包含本次选择和抽样，不能用作完整生产库或全库备份。
- 失败时保留演练目录查因，下一轮选新的输出位置。原数据根不会被改写。

## 实际迁盘时

1. 先保存原始数据与 `reports`、`state`、`models`、项目外冻结依赖和个人工作区的独立备份。停止对应写任务后再做一致性副本，保存库与配套日志。凭据单独保管。原样本库的旧恢复方法见 [原库恢复说明](rebuild_safety.md)。
2. 先用上面的演练确认相对清单可用。完整复制后，在新进程用 `QUANT_DATA_ROOT` 指向新根，保持仓库子目录与相对布局，复核两端的文件清单与摘要。
3. 在新根验证固定快照、`dataset_tools.py status`、`research_registry.py verify` 和两个股票池的旧榜单。业务查询使用 `data_api`，不要盲目替换历史库中的盘符。旧 SQL 工具需要单独核验。
4. 正式实验索引丢失时，`python scripts/research_registry.py rebuild --write` 从验收回执重建。它不重训、不回测，不恢复个人命名及草稿。数据库中旧完成记录只有首次导入才使用 `import-existing --write`。
5. 若结果不一致，停止新根写入、恢复原进程配置并查明差异。所有写入切换和旧根清理分开决策。

## 分钟补库临时版本

2026-12-12 的 117 天临时产物在原发布复位后已移出活动目录。清理仅覆盖该次任务生成的 468 个文件、116 份仅引用临时版本的相邻日核对，以及只供排障的中间快照 `2304772e…3424d7`。原始行情、人工复核、两份正式对照快照、其他历史独立副本及调度保留。历史处置见[分钟补库处置](refactor_delivery.md#分钟补库处置)。

恢复目录相对 `load_settings().warehouse` 位于 `reports/stock_minute_v1/recovery/20261212-210132/superseded-117/`。其中 `completed.json` 是清理凭据，`plan.json` 是清单。迁盘时须同时保留该目录和差分依赖的原始父版本。相邻目录中的指针修复备份用途不同。

在仓库根目录用 Python 3.12 和 PowerShell 核验。默认仅在内存中重建并核对 585 个文件的大小和 SHA-256，不写数据。脚本本身也须先与下方记录核对。

```powershell
$warehouse = python -B -c "import sys; sys.path.insert(0,'src'); from quant_core.config import load_settings; print(load_settings().warehouse)"
$recovery = Join-Path $warehouse 'reports/stock_minute_v1/recovery/20261212-210132/superseded-117'
$script = Join-Path $recovery 'restore_copy.py'
if ((Get-FileHash -LiteralPath $script).Hash -ne 'e08625f28a41ff98b6e47ba1f04724967d9846789aee0e9d7aa1bd58396f4027') { throw '恢复脚本指纹不符' }
$zip = Join-Path $recovery 'minute-delta.zip'
$hash = '216623ca5bc0deb09a54c33d9385e21eeb347981e42573832eaa76ff0060ac4d'
python -B $script --archive $zip --sha256 $hash --warehouse $warehouse
```

需要提取时，在最后一行追加 `--write --output <仓库外尚不存在的绝对目录>`，预留至少 6.1 GB。重建副本只用于审查。不要将临时版本写回生产目录、替换现有指针或改动原定时计划。

## 旧工具定位

五个旧版界面模块归入 `legacy_ui/`。历史报告命令继续从原脚本调用，实际归档映射见 [legacy_campaigns](../src/quant_core/legacy_campaigns/__init__.py)。其他带历史前缀的模块可能仍提供在用数据、校验源码摘要或参与调度，不能按前缀批量移动。
