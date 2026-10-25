# 小样本验收记录：2026-10-25

本轮真实完成两只股票、12 个有界业务请求的 PandaData → Raw Parquet → Core Parquet → DuckDB 查询 → 质量检查。结构门通过，金融口径仍为 **UNVERIFIED**；`research_ready=false`，五个正式研究视图均为零行。本结果不能证明全市场历史数据可信，也不能用于宣称回测或模型有效。

## 执行范围与证据

计划为 `config/sample_plan.json`：普通上市样本 `000001.SZ` 与历史 ST、已退市样本 `002411.SZ`。日线分别覆盖三个短窗口：2022-06-29 至 2022-07-05、2023-05-04 至 2023-05-10、2023-07-10 至 2023-07-14。证券详情请求日为 2022-07-01；特殊处理事件请求为 2022-06-01 至 2023-07-14；日历仅请求 SH 的三个相同窗口。

| 业务接口 | 请求数 | 保存的 Raw 行数 |
| --- | ---: | ---: |
| `get_stock_daily` | 6 | 27 |
| `get_stock_detail` | 2 | 2 |
| `get_stock_status_change` | 1 | 2 |
| `get_trade_cal` | 3 | 19 |
| 合计 | 12 | 50 |

这里的 12 次指业务数据调用，认证请求单独发生。Raw 是 SDK 返回的 DataFrame，而非 HTTP 响应原始字节；SDK 本身的过滤和解析限制见 [PandaData 说明](pandadata_audit.md)。原字段、原值和行序保存在本地 Raw；本报告只记录必要聚合与日期证据，不复制供应商行情文件或认证信息。

首次运行完成全部 12 次 API 数据调用后，在标准化证券详情时发现 `de_listed_date="0000-00-00"`。该原值并非有效日期，现将已知空日期哨兵转换为 Core 的未知日期，Raw 保持原值，并增加回归测试；其他非法的非空日期仍须失败。随后完全复用已保存的 12 个 Raw 批次完成标准化，没有再次调用 API。

成功运行证据保存在本地逻辑路径 `warehouse_v1/reports/run_0d724dda7b124027aeb51fc15b4fbf5e.json`；候选快照为 `d1983568d7bd46ca93b986ce181aa891`。原失败报告亦保留在本地，成功处理没有覆盖它。时间戳使用 UTC，本文日期按 Asia/Shanghai 表达。

再次独立运行复用全部 12 个请求，`downloaded=0`、`created_snapshot=false`，快照 ID 保持相同；前后 40 个 Raw/Core 文件的清单及 SHA-256 全部相同。该次报告为 `warehouse_v1/reports/run_e95c9522d1d04a61818d9bc152840a1e.json`。每次独立运行仍会新增运行报告，这是有意保留的审计记录。

## Parquet、查询和主键结果

| Core 数据集 | 候选行数 | 正式研究行数 | 本轮检查 |
| --- | ---: | ---: | --- |
| `daily_prices` | 27 | 0 | 27 个不同的 `(stock_code, trade_date)`，无重复键 |
| `security_observations` | 2 | 0 | 每只股票一个批次观察，历史字段验证均为 false |
| `status_events` | 2 | 0 | 事件标识唯一，公告日与实施日分别保存 |
| `calendar` | 19 | 0 | SH 的 19 个自然日，其中 15 个为交易日 |
| `universe` | 30 | 0 | 两只已观察股票 × 15 个已观察行情日期 |

结构质量报告的 `structural_findings=[]`；同批次相同行去重统计均为 0。候选日线中 `000001.SZ` 有 15 行，`002411.SZ` 有 12 行。DuckDB 从 manifest 显式列出的新 Parquet 查询，结果与标准化内存表计数一致；不扫描旧库、备份或旧 QMT Parquet。

只读复核可运行：

```powershell
python scripts/warehouse.py query --sql "SELECT stock_code, count(*) AS rows, min(trade_date) AS first_date, max(trade_date) AS last_date FROM candidate.daily_prices GROUP BY stock_code ORDER BY stock_code"
python scripts/warehouse.py query --sql "SELECT count(*) AS rows, count(DISTINCT (stock_code, trade_date)) AS unique_keys FROM candidate.daily_prices"
python scripts/warehouse.py query --sql "SELECT * FROM candidate.universe WHERE NOT bar_present ORDER BY stock_code, trade_date"
python scripts/warehouse.py query --sql "SELECT count(*) AS rows FROM research.daily_prices"
```

## 日期、交易状态和时点风险

以下为本轮响应的有限观察，不将供应商观察直接升级为全历史事实。

- 日线原始状态 `0` 共 20 行、`1` 共 7 行。`002411.SZ` 的 7 行状态 `1` 同时为零成交量：2022 年 6 月窗口 2 行，2023 年 5 月窗口 5 行。Core 的 `is_suspended` 仍全部为 NULL；原始 0/1 枚举尚未获得可推广的金融映射。
- `002411.SZ` 在 2023 年 7 月窗口只返回 7 月 10 日及 11 日行情。7 月 12、13、14 日在样本网格中为 `bar_present=false`，停牌与可新开仓状态仍为 NULL；不能由缺行认定停牌。
- 证券详情请求日是 2022-07-01，但 `002411.SZ` 响应含 2023-07-12 摘牌日期。该字段在请求历史日之后，说明详情行不能直接作为当时可得的完整历史证券主表。`000001.SZ` 的空摘牌哨兵现为 NULL，并不等于已经独立证明“永不退市”。
- 两条事件观察分别为：公告 2022-06-30、实施 2022-07-01 的 `*ST`；公告 2023-06-10、实施 2023-06-19 的退市整理期。`available_at` 使用公告日加一个自然日的保守规则，并非已核实的发布时间或下一交易日。尚未建立完整 ST 状态机及研究起点前种子。
- 网格的 `listed_asof`、`is_st`、`is_suspended`、`tradable_for_new_entry` 均为 30 个 NULL；`keep_existing_position` 全部为 true，用于避免缺行情或停牌筛除时静默丢失已有持仓。它不代表已经实现退市退出或现金结算。
- SH 日历窗口与两只 SZ 股票的已返回日期可作有限交叉观察；本轮未核验完整 SZ/BJ 历史日历，也未取得完整历史证券分母。

## 尚未通过的金融准入

质量报告明确保留六类未知：价格复权及量额单位；日线停复牌枚举；证券基础字段的历史有效性；ST 撤销、叠加及事件覆盖；沪深北日历覆盖；全市场、退市覆盖和成交约束。量额使用 `volume_native`、`amount_native`，对应单位与 `price_adjustment` 均保持 `unknown`。不按数量级猜单位，不用当前名称或名单还原历史池。

Raw 及 Core 的结构检查和哈希验证通过只证明本次保存、映射和查询链路的有限结果。当前代码没有正式研究发布入口；未知项通过前，不应将候选快照接入策略评估、因子训练或回测。

## 自动化验证与安全边界

最终执行 `python scripts/run_tests.py`：**58 项全部通过，耗时 14.816 秒**。使用隔离临时目录中的合成数据与 Mock SDK，覆盖 Raw 原值/索引往返、空响应、混合值、哈希篡改、拒绝覆盖及越界路径、月度跨股票分区、只读查询、缓存复用、失败恢复、修订快照、同批次冲突、响应代码/日期范围、OHLC 异常、未知状态和日期哨兵，以及适配器的认证落盘与网关约束。还验证了旧备份实际恢复、字节秘密脱敏和子路径链接解析边界。链接边界使用模拟路径解析，没有实际创建 Windows junction。离线测试不代替上述真实 API 记录。

对活动版本可纳管的 43 个文件执行只读安全扫描，未发现实际已知账号/密码/密码 MD5、私人绝对路径、大型文件或供应商数据文件；通用规则命中仅位于合成测试的虚构凭据、虚构邮箱和拒绝非法 URL 用例，已逐项检查。本地配置、备份及临时报告确认被 Git 忽略。另解码扫描新仓库 27 个 Parquet 及 Raw manifest，未发现已知秘密；SDK 未留下 user.json 凭据缓存。这些是本轮扫描范围，不是对任意未知秘密的绝对保证。

本轮发现默认 REST HTTPS 网关证书主机名不匹配后，用户仅授权两只股票的这一次 HTTP 实测。没有关闭 TLS 校验；临时 HTTP 开关没有持久化。登录冗余 Basic 头被移除，但 HTTP 的密码 MD5 和 Token 仍存在被截获重放风险，该例外不能自动用于下一轮下载。后续新增在线采集先解决有效 HTTPS 入口；本地缓存查询不需要重新认证。

旧数据库、原行情与原始 Git 历史未被本验收流程删除。备份、原件核验及待确认删除对象见 [安全整理记录](rebuild_safety.md) 与 [删除审阅清单](deletion_review.md)。本轮未推送 GitHub。
