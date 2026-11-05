# 追加式预测留档

入口为`scripts/prediction_archive.py`，实现位于`src/quant_core/prediction_archive.py`。服务路线阶段4的记录基础，不采集行情、不调度、不下单。**真实前瞻未启动**：现有冻结批次不是决策前验收的增量快照。下一项独立工作是增量输入和准时质量门，不能通过修改本页或快照状态把历史重放升级为前瞻。

## 时间与来源

每次预测记录实际生成UTC及Asia/Shanghai时间、数据截止/实际获取时间、输入快照与内容哈希、完整候选键/原分数/排名、模型字节与训练截止、配置哈希、计算代码摘要、计划决策时间、数据年龄与质量缺口。模型历史模拟拟合时间和本次实际拟合时间分别保存。

公开请求只有`schema_version`、`snapshot`和`mode`三个字段；不接受调用方填写`generated_at`。分类如下：

| 类别 | 含义与条件 |
| --- | --- |
| `historical_replay` | 今天按冻结历史输入重算，用于检查复现；记录今天实际时刻 |
| `late_generated` | 实际生成已经晚于原计划决策，明确标记迟生成 |
| `prospective` | 必须在计划决策之前；实际拟合、获取和输入可用时间均已发生，且存在通过验收的增量快照、无质量缺口 |

当前`replay`命令只构造历史快照，拒绝`prospective`选项。通用`capture`还检查模型有效区间、下一市场日开盘、候选完整性、来源哈希、具名特征、有限分数和依赖版本。留档模块的时间门不等于增量数据生产者已经验收；生产者及未来模型发布须单独完成。

历史快照的Raw获取时间来自已哈希校验的实际采集清单；无法证明时保留NULL。历史15:01可用是假设，不标成已经验证的PIT事实。窗口特征来源可能包含同月以后记录，但实际矩阵只保留指定信号日及已验收的向后窗口，不读取未来标签作为预测输入。

## 写入与成熟评价

数据仅写入配置数据根的`reports/prediction_archive_v1/`：独立UUID快照/批次、Parquet完整分数、JSON记录、顺序事件。独占创建写锁；批次完成并验证来源后才追加事件，事件引用上条事件哈希。失败目录不进入已提交链，不自动覆盖、清理或修复。未知遗留写锁要求先查明进程状态。

`inspect`逐一核验序号、前项哈希、记录及输出/来源哈希；评价必须引用此前已提交预测。收益成熟后用`evaluate`追加独立评价：通过相同业务键连接、严格检查实际评价时点成熟条件，未来或无效标签保持NULL，不把缺失当零收益。RankIC使用原分数的平均秩。评价保存自己的标签来源及哈希；同一预测可以追加新的成熟/修订评价，原预测及旧评价不被改写。评价调用者须提供已验收标签分区，不能将任意收益文件当作原标签契约的证据。

这是应用层追加和内容校验：能够发现被引用文件变化、链中间缺失或替换；**不等于外部可信时间戳、WORM存储或抵抗管理员重写整个目录的承诺**，也不能单靠本地链证明末尾没有被全部删除。预测事件引用应另行保留；需要外部时间证明时另立部署方案。

## 命令

使用项目现有研究环境和本地配置；路径均由`load_settings()`解析，不把真实分数、模型或快照提交Git。

```powershell
$env:PYTHONPATH = 'src;.tmp/ml_baseline_deps'
$warehouse = python -c "from quant_core.config import load_settings; print(load_settings().warehouse)"
$report = Get-Content docs/quarterly_experiment_summary.json -Raw | ConvertFrom-Json
$run = $report.experiment_reference

# 历史重放：新建快照与追加预测，实际生成时间为现在。
python scripts/prediction_archive.py replay --experiment (Join-Path $warehouse $run.path) --experiment-sha $run.sha256 --cell M1_expanding_quarterly --signal-date 2026-09-01 --mode historical_replay

# 只读校验整条本地事件链。
python scripts/prediction_archive.py inspect

# 已有验收快照的追加预测。请求不允许提供生成时间。
python scripts/prediction_archive.py capture --request <本地请求JSON>

# 标签来源及事件引用均须给出SHA-256；新增评价不覆盖原记录。
python scripts/prediction_archive.py evaluate --prediction-event <事件JSON> --prediction-sha <SHA256> --labels <已验收标签Parquet> --labels-sha <SHA256>
```

复现实验的已发布引用、实际历史留档验收和资源统计见[季度研究报告](quarterly_experiments.md)及[结构化摘要](quarterly_experiment_summary.json)。
