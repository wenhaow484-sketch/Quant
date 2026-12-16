# 系统架构

工作台和命令行共用本地 Python 服务。数据落在独立仓库，入口按 [环境说明](environment.md) 解析。登录凭据和个人偏好留在本机。

## 一次读取经过哪些层

1. 调用者从 `quant_core.data_api` 选择数据域、时间、证券和版本。选定研究快照时，缺少数据域会报错。
2. `datasets/` 解析相对清单，校验 SHA-256，按日或月份裁剪。日线先确定增量绑定的历史版本，再检查月度归档是否匹配，否则读取对应日分区。研究面板剔除收益标签，股票池在完整横截面上确定。
3. `infra/` 提供路径、锁、哈希、文件、DuckDB 和发布原语。数据库读连接默认只读。持久库以绝对库路径互斥，写事务只涵盖登记步骤。内存查询有资源上限。
4. `ui/` 负责今日决策、因子研究、实验与回测、数据与运维四个工作区。筛选与任务提交分开。页面用查询服务和证据组件显示版本与限制。

## 版本和目录

| 数据 | 原始依据 | 查询策略 |
|---|---|---|
| 日线 | 历史月发布、盘后日清单、月度归档 | `read_daily` 跨边界，`read_research_panel` 增加上市年龄与流动性 |
| 分钟 | 日分区与独立的推算后复权版本 | 按日读取，长窗口通过 `iter_minute_batches` |
| 竞价 | 日清单、补充报价依据 | 默认仅核准。单日直读，多日可用按月核对过的副本 |
| 龙虎榜 | 月清单，事件、席位、覆盖三张表 | 源回执与行号给出唯一身份，保留占位及未匹配记录 |
| 财务 | 已发布补缺链及核验，V10 逐月等价物化 | `latest` 先验上游。显式旧版本按指定版本读取 |
| 同花顺 | 目录、行情、金额补充、宽度和两种成分回执 | 保留实际取件时间与覆盖范围，按年查询副本可重建 |

Raw 保存原始回执，Core 保留校验和身份映射，Mart 发布研究表与标签。根目录 `catalog.duckdb` 仅是样本库。各业务目录是定位工具，重定位时以相对路径和哈希为准。目录库分类和隔离迁移见 [恢复演练](recovery.md)。

## 冻结和重建

```powershell
python scripts/dataset_tools.py status
python scripts/dataset_tools.py freeze --output .quant-workbench/inputs.json --write
python scripts/dataset_tools.py verify --snapshot .quant-workbench/inputs.json
python scripts/dataset_tools.py compact --domain opening_auction --period 2026-11 --write
```

```python
from quant_core import data_api as api

snap = api.load_snapshot(".quant-workbench/inputs.json")
prices = api.read_daily(day_from="2026-10-30", day_to="2026-11-02", snapshot=snap)
quotes = api.read_auction(day_from="2026-11-02", day_to="2026-11-02", snapshot=snap)
```

冻结只记录引用，保存时拒绝覆盖其他快照。跨域冻结前后两次选择必须一致，交易日期仍须逐域对齐。严格模式依赖交易日历，缺少日历依据时不能判定完整。覆盖结果分别列出缺失交易日 `missing_days` 和异常多出的分区 `unexpected_days`，任一非空都会阻断严格查询。实时日历由数据服务和工作台共用，冻结读取不回退到最新日历。`symbols=[]` 返回空选择，`None` 表示不筛证券。带上限的查询会报告匹配行数和截断情况。

压实副本和原发布隔离，重建先逐行双向比较，版本或文件校验不符时回到原始清单。财务上游变化须重新验收，禁止混用过期月份。

## 模块与证据

[盘后更新](closing_update.md) · [分钟与额度](minute_bars.md) · [竞价核准](opening_auction.md) · [龙虎榜](lhb.md) · [指数](ths_indices.md) · [工作台](workbench.md) · [研究实验](research_lab.md) · [历史架构依据](warehouse_architecture_reference.md)
