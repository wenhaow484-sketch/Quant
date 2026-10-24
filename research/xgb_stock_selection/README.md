# XGBoost 选股研究

5 个 notebook 来自桌面旧项目。01 为 PTrade 动态股票池，02 为 PTrade 行情/因子采集和本地合并清洗，03 包含清洗训练与评分，04/05 原本为空白占位。共享逻辑已提取到 quant_core，后续修改公共模块即可。

当前不能完成端到端训练：实际股票池和 2021—2026 年度快照 CSV 未找到，本地缺 xgboost/ipykernel，采集单元还依赖 PTrade 平台提供的函数。notebook 旧保存输出已清理，原输出在 archive 原件中。不要使用“Run All”验证迁移。

## 本地运行准备

1. 使用已验证的研究环境。要导入 quant_core，可在启动 notebook 前在 PowerShell 设置 `$env:PYTHONPATH = (Join-Path (Get-Location).Path 'src')`，或采用 README 中的 editable 安装方式。当前仓库脚本不需要此步骤。
2. 核实输入后，将股票池、年度快照、处理结果和模型分别放到数据根目录的 research/xgb_stock_selection 的 universe、snapshots、processed 和 models 子目录下；本次没有创建这些输出或补造缺失数据。
3. 准备好输入与环境后，显式设置 `$env:QUANT_ALLOW_LEGACY_NOTEBOOK = '1'`，再启动 notebook。默认保护会阻止调用 API 和创建输出。
4. 01 和 02 的采集单元只适用于已提供 PTrade API 的环境；不要在 pandadata 中伪造同名函数。PTrade 主机如不是本机，还须配置当地路径并提供 quant_core；尚未验证该平台能安装或导入本模块。可继续使用保留原件在原平台导出，再在本地处理，但后续采集代码变更以本仓库为准。
5. 若已取得年度 CSV，执行 02 的初始化和最后合并单元，跳过 PTrade 采集；然后执行 03。新结果拒绝覆盖，重跑需显式选择新输出名。02 的年度采集保留断点续采逻辑，但会校验旧记录完整性。

## 研究假设

因子在 t 日收盘后可得，标签采用 t+1 与 t+21 的开盘价，沿用原稿的后复权理论收益口径；这不是实际成交回测。FEATURES 仅列出 10 个过去价格/量额因子，future_return 不进入特征。

训练集要求退出日在训练截止之前。验证候选不按未来标签过滤；只在计算验证指标时使用 evaluation_label_ok，且不得把该标签掩码用于选股。停牌和涨跌停时的成交约束、历史退市、复权和未来可得信息仍需后续验证。
