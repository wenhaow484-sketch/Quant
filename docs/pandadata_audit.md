# PandaData 小样本审计

审计代码用于有限样本接口验证、字段解释、历史时点检查和原始响应的离线重放。供应商原始数据、真实账号、认证结果和本机运行目录不随代码提供。现有检查不证明全市场覆盖、价格准确性或策略有效。

## 文件职责

- `scripts/data_audit/audit_pandadata.py`：默认只显示计划；显式 `--write` 创建新报告。
- `src/quant_core/data_sources/pandadata.py`：延迟导入 SDK、读取凭据、限制调用、归类错误和保护凭据。
- `src/quant_core/data_quality/checks.py`：结构、主键、日期代码、数值、上市摘牌、ST、停复牌和股票池交叉检查。
- `src/quant_core/data_quality/pandadata_audit.py`：有限计划、逐调用保存、重试、重放和报告。
- `config/pandadata_schema.example.json`：审阅过的字段和值映射；未知语义不猜测。
- `config/pandadata_reference.json`：公开公告事实、来源链接与定位，独立于供应商响应。
- `tests/data_audit/test_pandadata_audit.py`：合成数据和假客户端测试。

## 使用

在已验证的 Python 环境、仓库根目录运行：

```powershell
python scripts/data_audit/audit_pandadata.py
python scripts/run_tests.py
```

默认不查询网络、不创建报告目录。`--write` 单独保存未验证的检查计划；真实有界采样须显式使用 `--live --write`，并先确认账号、配额、网关与研究范围。交互终端可用 `--prompt-credentials --live --write` 不回显输入凭据，不将密码作为命令参数。

凭据来自环境变量 `PANDA_DATA_USERNAME/PANDA_DATA_PASSWORD`、SDK 兼容的 `DEFAULT_USERNAME/DEFAULT_PASSWORD`，或被忽略的 `config/local.toml` 的 `[pandadata]` 节。`PANDA_DATA_BASE_URL` 可覆盖网关，应使用供应商确认且证书有效的 HTTPS 地址。适配器不会修改本地配置。

SDK 1.0.4 的默认认证会持久化 `user.json`；适配器在调用期间禁用该隐式写入并捕获日志。如已有 SDK 凭据缓存则停止认证，不覆盖缓存。此防护依赖已审阅版本，其他版本停止真实认证，须重新核验内部实现。

## 报告与重放

输出目录由 `load_settings().pandadata_reports` 决定。每次写入创建独立目录并拒绝覆盖，包含必要脱敏后的 DataFrame 原始响应、汇总报告、字段映射、引用和哈希清单。异常原文和认证响应不写入报告。所有报告原始数据仅本地保存，不纳入 Git。

```powershell
python scripts/data_audit/audit_pandadata.py --write --replay '<原报告绝对目录>'
```

重放必须与原运行日期范围一致，并先验证 raw 文件 SHA-256。经审阅的 `--schema` 可改变解释规则，不修改原响应。`--retry-errors` 需与 `--replay --write` 同用，会重新认证并仅重试失败调用；成功响应不重复下载。退出码 0 只表示流程完成，还须看检查状态；退出码 2 表示配置、输出、未恢复的 API 或分析错误。

## 解释边界

PASS 仅表示特定范围有证据支持，FAIL 表示与要求或公开公告基准不符，UNVERIFIED 表示证据不足，ERROR 表示执行失败。

历史股票池须区分全部在市与当日可交易，不用当前名称和状态回填历史。ST 同时受实施日和公开可见日约束，撤销某一风险维度不等于整体恢复正常。停牌不能只由缺行、零成交或固定价格定义。上市日、最后交易日和摘牌日不得混淆。历史基本信息字段、未知状态枚举、复权和量额单位需要独立验证。

研究尚需独立历史证券主表、退市清单、交易日历和价格对账；全市场历史分母、ST 撤销与叠加风险、历史可得性及成交限制不能由单一小样本外推。
