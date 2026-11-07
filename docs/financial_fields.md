# 历史财报字段映射与准入覆盖

`bs_total_assets` 可映射为供应商总资产金额，但对于年度 `total_assets`，供应商整行版本不能识别合并年末、正式重述年末和次年调整后期初。此限制不影响严格 v3 已独立核对的字段；当前两项资产分母因子停止供应商全市场扩围。[实查、适用范围及原页位置](financial_balance_scope.md)

下表为首版冻结计数。连续证据版优先核对 `net_profit`、`operating_cashflow`、`total_assets`，另以 `total_liabilities` 和 `total_equity` 复核资产恒等式。新版来源还区分同一文件明确披露的编制基础和由本公司较早年报佐证的法定季报格式，保留所引年报的摘要和日期。财务事件的三个 `*_current_verified` 布尔列表示当时最新报告期的逐字段核准状态。[新增核准范围与月度覆盖](financial_continuity.md)

本表对应[本次财务发布](../config/financial_release_v1.json)。供方返回的金额原样保存在 Raw。Core 的候选单位、币种和合并范围只在明细有原公告证据时确认。B 级字段记录为人民币元。明细保留公告原单位、合并范围、格式、准则、来源页、当期/比较列及披露日；元、千元、万元、百万元的换算倍数依次是1、1,000、10,000、1,000,000。未核对的非空值为 C 级，仅可归档或作受限现况分析。

供方非空数以 481,323 条来源行计数，包含重发。B 列以不同“字段＋来源版本”计数，括号为发行人个数。未匹配的独立对账记录列在最后一栏，同一字段可既有已核准版本又有被隔离的版本。缺报、表中未列示、核对金额不同及格式不适用分别保留。

## 利润及补充披露

范围为合并报表，期间为年初至期末累计。扣非归母净利润另从发行人财务指标摘要交叉核对。

| 科目 | 供方字段 | 标准字段 | 供方非空行 | B 级版本（发行人） | 未通过的原公告对账记录 |
| --- | --- | --- | ---: | ---: | --- |
| 营业收入 | `is_revenue` | `revenue` | 480,598 | 76（30） | — |
| 营业总收入 | `is_total_revenue` | `total_revenue` | 480,721 | 74（29） | — |
| 营业成本 | `is_oper_cost` | `operating_cost` | 467,059 | 74（29） | — |
| 营业利润 | `is_operate_profit` | `operating_profit` | 480,353 | 78（31） | — |
| 利润总额 | `is_total_profit` | `pretax_profit` | 480,372 | 78（31） | — |
| 合并净利润 | `is_n_income` | `net_profit` | 480,465 | 78（31） | — |
| 归母净利润 | `is_n_income_attr_p` | `parent_profit` | 480,532 | 76（30） | — |
| 扣非归母净利润 | `is_net_after_nr` | `adjusted_parent_profit` | 472,177 | 1（1） | — |
| 所得税费用 | `is_income_tax` | `income_tax` | 470,211 | 68（26） | 金额不同 4 |
| 销售费用 | `is_sell_exp` | `selling_expense` | 459,638 | 72（28） | — |
| 管理费用 | `is_admin_exp` | `admin_expense` | 467,157 | 72（28） | — |
| 研发费用 | `is_rd_exp` | `rd_expense` | 425,602 | 68（26） | — |
| 财务费用 | `is_fin_exp` | `finance_expense` | 467,011 | 72（28） | — |
| 信用减值损失（带符号） | `is_adj_credit_impair` | `credit_impairment` | 396,042 | 56（20） | 供方缺值 2 |
| 资产减值损失（带符号） | `is_adj_asset_impair` | `asset_impairment` | 353,310 | 34（17） | — |

## 资产负债

范围为合并报表，期间为期末时点。

| 科目 | 供方字段 | 标准字段 | 供方非空行 | B 级版本（发行人） | 未通过的原公告对账记录 |
| --- | --- | --- | ---: | ---: | --- |
| 总资产 | `bs_total_assets` | `total_assets` | 475,920 | 73（29） | 金额不同 1 |
| 总负债 | `bs_total_liab` | `total_liabilities` | 475,420 | 75（30） | 金额不同 1 |
| 所有者权益合计 | `bs_total_hldr_eqy_inc_min_int` | `total_equity` | 475,825 | 65（26） | 金额不同 1 |
| 归母股东权益 | `bs_total_hldr_eqy_exc_min_int` | `parent_equity` | 474,753 | 59（25） | 金额不同 1 |
| 流动资产 | `bs_total_cur_assets` | `current_assets` | 463,474 | 72（28） | — |
| 流动负债 | `bs_total_cur_liab` | `current_liabilities` | 463,463 | 72（28） | — |
| 货币资金 | `bs_money_cap` | `cash` | 472,575 | 72（28） | — |
| 应收账款 | `bs_net_accts_receive` | `accounts_receivable` | 460,358 | 66（28） | 供方缺值 1、金额不同 1 |
| 应收票据 | `bs_notes_receive` | `notes_receivable` | 339,547 | 37（16） | 供方缺值 3、金额不同 2 |
| 应收款项融资 | `bs_receiv_financing` | `receivables_financing` | 248,003 | 32（16） | — |
| 存货 | `bs_inventory` | `inventory` | 456,958 | 68（26） | — |
| 合同资产 | `bs_contract_assets` | `contract_assets` | 132,120 | 16（8） | — |
| 合同负债 | `bs_contract_liab` | `contract_liabilities` | 361,478 | 68（26） | — |
| 预付款项 | `bs_prepayment` | `prepayments` | 461,997 | 70（27） | — |
| 应付账款 | `bs_acct_payable` | `accounts_payable` | 447,798 | 72（28） | — |
| 应付票据 | `bs_notes_payable` | `notes_payable` | 314,229 | 26（13） | — |
| 短期借款 | `bs_st_borr` | `short_borrowings` | 359,816 | 28（14） | — |
| 长期借款 | `bs_lt_borr` | `long_borrowings` | 259,522 | 26（13） | — |
| 一年内到期的非流动负债 | `bs_ncl_due_1y` | `noncurrent_liabilities_due_within_one_year` | 355,256 | 66（25） | — |
| 应付债券 | `bs_bond_payable` | `bonds_payable` | 87,018 | 6（3） | — |
| 租赁负债 | `bs_lease_liab` | `lease_liabilities` | 263,037 | 70（27） | — |
| 固定资产（报表列示合计） | `bs_total_fix_assets` | `fixed_assets` | 472,544 | 74（29） | — |
| 在建工程（报表列示合计） | `bs_cip_total` | `construction_in_progress` | 407,219 | 58（21） | — |
| 无形资产 | `bs_intan_assets` | `intangible_assets` | 469,139 | 74（29） | — |
| 商誉 | `bs_goodwill` | `goodwill` | 233,942 | 34（17） | — |

## 现金流

范围为合并报表，期间为年初至期末累计。

| 科目 | 供方字段 | 标准字段 | 供方非空行 | B 级版本（发行人） | 未通过的原公告对账记录 |
| --- | --- | --- | ---: | ---: | --- |
| 经营活动现金流量净额 | `cfs_net_cash_operating` | `operating_cashflow` | 480,093 | 76（30） | — |
| 销售商品、提供劳务收到的现金 | `cfs_cash_received_sales` | `cash_from_sales` | 467,007 | 74（29） | — |
| 购建固定资产、无形资产和其他长期资产支付的现金 | `cfs_cash_paid_asset` | `capex_paid` | 474,360 | 68（29） | 金额不同 2 |
| 投资活动现金流量净额 | `cfs_net_cash_investing` | `investing_cashflow` | 478,301 | 78（31） | — |
| 筹资活动现金流量净额 | `cfs_net_cash_financing` | `financing_cashflow` | 470,234 | 78（31） | — |
| 现金及现金等价物净增加额 | `cfs_net_inc_cash_equiv` | `cash_equivalents_change` | 478,302 | 74（29） | — |

## 口径边界

- 营业收入与营业总收入各用独立原列。净利润包括少数股东损益，归母净利润只归属于母公司股东。扣非归母的准入要求发行人原文明确标示非经常性损益扣除口径。
- 应收账款采用报表列示的净额。应收票据、应收款项融资和合同资产分列。固定资产和在建工程取资产负债表对应合计，不能再与其内部明细重复加总。
- 一年内到期的非流动负债可以包含长期借款、债券、租赁等项目的流动部分。报表中长期项目按期末列示保留；另行拼接附注到期结构会产生重复计数风险。本版只存分项。
- 信用及资产减值项目保留报表带符号金额。工业企业与银行、保险的列示格式可能不同，有符号差异的具体版本保持 C。特定报表缺少营业成本或流动/非流动划分时不推算；工业毛利公式对已识别金融报表返回不适用。
- 独立证据保存在发布清单绑定的 disclosure_checks 分区。每笔可按代码、报告期、公告日、字段追至原PDF、页号、来源版本、对账状态及用途。

## 财务历史字段版本

v3 沿用本页的标准字段和单位映射。逐字段事实区分 `supplier_with_filing` 和 `official_filing`。后者的 `supplier_version_id` 与供方原额为空，可由 PDF 哈希、物理页、列角色、原单位及取得或复查时间追溯。需要辨别舍入时保留可唯一确认的印刷末位 `display_step_cny`。所有本轮可用事实均属于有披露证据的 B 类历史重建。[字段历史与查询方法](financial_field_versions.md)
