# 沪深A股2021—2026年历史证券身份与股票代码变更完整性审计报告

## 结论与审计边界

范围为2021年1月至2026年10月冻结历史选择中的沪深普通A股，包括历史退市证券。使用明确的70个月Core、普通与后复权量价、两类状态、真实市场日历、Mart及旧发布。审计结果继续保持候选。官方披露用于确认个案和反向核对，官方事件全集、完整发行人标识历史和历史简称流仍**未验证**。

- **已验证通过**。300114.SZ→302132.SZ是同一普通股连续变码，2025-02-17生效。原核验材料包括深交所法定披露原件、按月独立普通价态、后复权价态与市场状态。重新核验后仍用旧版当日有效代码，收益窗口按稳定身份连接。 [法定披露](https://disc.static.szse.cn/disc/disk03/finalpage/2025-02-15/cedb693a-f5ee-4463-9682-ea33d406b569.PDF)
- **未发现异常**。对6,939,945个候选证券日，当前选定Core有5,435个唯一代码，Mart有5,434个身份键。业务键和已映射身份日无重复。扫描没有发现身份警报、候选期内部市场日断档、或同日两码同时具有相同且正成交的普通OHLC和量额指纹。稳定身份总数包含代码默认键，不等于逐家已证实的发行人数量。
- **证据不足**。没有找到可证明穷尽覆盖沪深两市全部变码、旧简称、重新上市、代码复用及权益转换的官方事件全集。价格指纹只能筛出原值完全相同且有交易的记录。价态口径有差异、长期停牌或从未出现在候选池的代码仍可能避开此扫描。未经证实的关系保持未知。

既有50份逐月身份修订证据全部重新通过，记录历史吸收995个别名证券日，包含2023年5—7月原有61个。所选Core中旧代码995日、新代码415日，合并为同一稳定身份。末次旧码为2025-02-14，首次新码为2025-02-17。用独立市场日索引和选定Core价格逐值复算70个跨切换值，三种动量各5／10／20个，三种开盘收益各5／10／20个，全部一致且无NULL。78条来自既有月度来源的上市／摘牌事实也未发现候选区间冲突。

## 官方资料与本地双向对照

检查了沪深交易所上市和退市公告、深交所重新上市问答、上交所转板披露和上市公司法定公告。普通变码检索覆盖2021—2026年，搜索证券代码变更、转板、重新上市、终止上市、换股吸收合并和简称变更。目录提供披露入口，未获得可证明全量的结构化历史版本。下表列出完成本地对照的代表事件，日期表示变码生效、旧码摘牌或新码沪深首日，视事件类型而定。 [上交所公告目录](https://www.sse.com.cn/disclosure/announcement/listing/) · [深交所上市公司公告](https://www.szse.cn/disclosure/notice/company/) · [上交所转板披露](https://www.sse.com.cn/listing/disclosure/transfer/)

| 已确认关系 | 日期 | 分类和处理 | 主要证据 |
| --- | --- | --- | --- |
| 300114.SZ→302132.SZ | 2025-02-17 | 同一普通股有效代码更替，继续使用既有稳定身份 | [实施公告](https://disc.static.szse.cn/disc/disk03/finalpage/2025-02-15/cedb693a-f5ee-4463-9682-ea33d406b569.PDF) |
| 000765.SZ→001267.SZ | 2021-11-17 | 汇绿生态重新上市，旧码2005年已终止上市，新码在公告日期首次入池，两段沪深报价不跨退市期拼接 | [深交所旧码和退出资料](https://investor.szse.cn/warning/education/relatedtip/t20211116_589636.html) · [重新上市公告](https://www.szse.cn/www/certificate/maind/maindynamice/t20211110_589564.html) |
| 832317.BJ→688287.SH | 2022-05-25 | 观典防务转板，新码从沪深首日进入候选 | [转板报告](https://static.sse.com.cn/stock/disclosure/announcement/c/202203/832317_20220331_FXHL.pdf) · [上市公告](https://www.sse.com.cn/disclosure/announcement/listing/c/c_20220523_5702466.shtml) |
| 833874.BJ→301192.SZ | 2022-08-11 | 泰祥股份转板，北交所前史不加入沪深收益 | [转板文件](https://reportdocs.static.szse.cn/UpFiles/rasinfodisc1/202201/RAS_202201_00017DC8AA43183FB48D30D979D1D83F.pdf) · [上市公告](https://www.szse.cn/disclosure/notice/company/t20220810_595301.html) |
| 833994.BJ→301321.SZ | 2022-08-18 | 翰博高新转板，北交所前史不加入沪深收益 | [转板上市公告](https://disc.static.szse.cn/download/disc/disk03/finalpage/2022-08-17/51fce967-293a-490b-916b-60c40783b28f.PDF) |
| 600317.SH与601880.SH | 2021-01-29 | 营口港被换股吸收合并，独立旧码终止 | [摘牌公告](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20210125_80467332.shtml) · [合并披露](https://static.cninfo.com.cn/finalpage/2021-01-26/1209187730.PDF) |
| 600068.SH与601868.SH | 2021-09-13 | 葛洲坝被吸收合并。交易所技术停牌占位不能计为摘牌后在市 | [交易所业务通知](https://www.sse.com.cn/disclosure/announcement/general/c/c_20210910_5587127.shtml) · [新证券上市](https://www.sse.com.cn/disclosure/announcement/listing/ipo/c/c_20210927_83094980.shtml) |
| 000780.SZ与001289.SZ | 2022-01-24 | 平庄能源被龙源电力换股吸收合并，报价序列分开 | [摘牌公告](https://www.szse.cn/www/disclosure/notice/company/t20220120_590745.html) · [上市公告](https://www.szse.cn/disclosure/notice/company/t20220120_590746.html) |
| 002013.SZ与600372.SH | 2023-03-17 | 中航机电换股退出，需要权益换算 | [深交所终止上市公告](https://www.szse.cn/disclosure/notice/company/t20230315_599254.html) · [换股实施公告](https://disc.static.szse.cn/download/disc/disk03/finalpage/2023-03-17/5fb4fadd-a9ae-4871-a4cb-1e8b210cecc4.PDF) |
| 600837.SH与601211.SH | 2025-03-04 | 海通证券被换股吸收合并，未合并价格历史 | [摘牌公告](https://www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20250226_10773005.shtml) · [关系确认](https://www.sse.com.cn/market/sseindex/diclosure/c/c_20250206_10770824.shtml) |
| 601211.SH简称变化 | 2025-04-11 | 国泰君安改简称国泰海通，代码继续有效 | [简称实施公告](https://www.sse.com.cn/disclosure/listedinfo/announcement/c/new/2025-04-08/601211_20250408_4UTC.pdf) |
| 600811.SH摘牌 | 2025-04-30 | 东方集团摘牌，没有退市整理期。股转确权和回收独立处理 | [交易所决定](https://www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20250428_10777919.shtml) · [公司摘牌公告](https://paper.cnstock.com/html/2025-04/29/content_2060143.htm) |
| 601989.SH与600150.SH | 2025-09-05 | 中国重工换股退出，和中国船舶保持不同证券历史 | [摘牌公告](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20250829_10790128.shtml) · [关系确认](https://www.sse.com.cn/market/sseindex/diclosure/c/c_20250724_10786405.shtml) |
| 601059.SH、601198.SH与601995.SH | 2026-10-19 | 信达、东兴被中金换股吸收合并。两个旧码各按公告终止，禁止将三证券直接拼价 | [信达摘牌](https://www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20261012_10834561.shtml) · [东兴摘牌](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20261012_10834560.shtml) · [关系确认](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20260909_10831727.shtml) |

上述14组官方事件中，1组验证为可连续拼价的沪深变码，13组排除为此类映射，其中有3组跨市场转板、1组重上市、7组换股吸收合并、1组同码改简称和1组无普通股续接的摘牌。样本以外的事件数未知。地方监管材料列出2023年时已实现的三家北交所转沪深公司。北交所自身的920代码迁移也有专门对照，两端均不属于沪深池。 [证监会地方监管资料](https://www.csrc.gov.cn/xinjiang/c101493/c7431229/7431229/files/%E6%96%B0%E7%96%86%E8%BE%96%E5%8C%BA%E9%9D%9E%E4%B8%8A%E5%B8%82%E5%85%AC%E4%BC%97%E5%85%AC%E5%8F%B8%E7%9B%91%E7%AE%A1%E5%8A%A8%E6%80%81%EF%BC%88%E5%8C%97%E4%BA%A4%E6%89%80%E6%94%B9%E9%9D%A9%E4%B8%93%E5%88%8A%202023%E5%B9%B4%E7%AC%AC1%E6%9C%9F%EF%BC%89.pdf) · [北交所代码对照](https://www.bseinfo.net/service/code_mapping.html)

另保存并核对两所公开终止上市名录的13份响应，含沪市主板158行、科创板3行、深市全板块11页共212行。原名录混合研究期外记录和非普通A股，筛到研究期内普通A股后有 **212个终止上市代码、428条不重复的上市／终止日期记录**。这212个代码均出现在本地，按名录边界未发现提前入池或摘牌后仍入池。本地213个在研究期末之前停止出现的代码，由这212个名录退出及300114旧码退役逐一对上。首日出现在研究期起点之后的1,295个代码中，仍有1,219个缺少本轮汇集的上市日期或正式启用日期，未作全量首日权威验收。 [上交所终止上市名录](https://www.sse.com.cn/assortment/stock/list/delisting/) · [深交所暂停及终止上市名录](https://www.szse.cn/market/stock/suspend/)

汇总名录还对600190、600555、600614、600695保留两种历史上市日期，涉及同时发行A股和B股的主体。四家的逐份摘牌公告日期比汇总名录更早，已分别核对，实际候选末日仍早于正式摘牌日。上市字段的历史序列口径不从汇总表自动定案；这4个日期竞争项保留为待核口径，未发现第二个同类沪深连续变码。比如锦州港公告明确2025-07-25摘牌，汇总名录为07-28，本地最后候选日为07-24。修订以公告为准。 [锦州港](https://www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20250718_10785880.shtml) · [海航创新](https://www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20220706_86088375.shtml) · [鹏起科技](https://www.sse.com.cn/services/information/delisting/c/600614_20210807_2.pdf) · [绿庭投资](https://www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20220607_85645623.shtml)

## 实际修订与冻结成果影响

用19条已缓存并固定哈希的上市／摘牌公告事实反查本地。该样本未发现上市前或摘牌后候选证券日。发现13只摘牌证券的 **492 个既有NULL标签状态**需要补充官方摘牌原因，涉及 **271 个候选证券日、22个月**。按旧标签优先级，跨已知摘牌日的NULL主因为 `delisted_by_planned_exit`。同时在独立补丁保留原状态，包含计划入场停牌及窗口状态未知。绝不填补退出价格、认定经济损失或改写入场资格。已到范围右端但没有实际市场退出日的标签继续保持原边界NULL。

新生命周期修订以明确的旧Mart引用为基底，保存 `label_status_patch.parquet` 和 `revision.json`。22个月读回逐列对照，除状态原因外全部一致。Core未发布新的价格或候选池版本。旧模型训练分母、模型输入、标签数值、排名依据和既有净值无需因此复算。冻结Top4文件和模型哈希重验通过。已证实的300114/302132两个交易代码在现有测试Top4都未入选。全策略每日Top4未发现同一已知稳定身份重复出现。

现有回测台账中，东方集团自摘牌日起的15,288条卖出尝试在所有相位和情景中均未成交，原记录以无候选或行情表示。官方证据将其明确归为摘牌后锁仓，重复尝试数并非持仓笔数或成交数。审核的其他摘牌事件未形成这类旧回测卖出记录。归因可使用新证据，净值和未知终值保持原记录。未新增股转成交假设。对换股头寸的未来现金或股票交割，应在交易层独立验证，不能用被吸收方和存续方价格相除代替。

## 通用规则与重放

`security-identity-intervals-v1` 使用稳定ID、交易所、证券类型、旧新代码的半开日期区间、官方公告及其哈希、连续权益依据、切换独立Raw和来源版本。读取时重新检查原件、报价、状态、市场日期和切换尺度。无重复别名的正常切换也可核验。同日独立价态冲突、范围重叠、日期错码、裸稳定ID、派生行未绑定证据及未知身份会阻断拼接。有效期外记录需先审查，未知关系可保留在审计资料。旧单例继续使用原更严格的逐月验证，不通过通用事件覆盖。

未来月份将已审定事件清单的明确引用加入现有跨月构建入口的 `identity_resolution_references`，先对该月派生Core的当日代码、稳定身份及证据哈希逐行检查，才允许动量和收益按稳定身份连接。新发现的代码回填不会自动删行，须先用独立价态确认、隔离原键并发布新派生版本。不同身份复用同码应使用各自非重叠有效期，未审定的部分拒绝进入连续收益映射。输入仍须通过既有的相邻月份价格证据门。此次通用加载器只用于新事件的显式接入，真实历史中未发现第二个适用的双沪深连续变码需要启用。

```powershell
python scripts/identity_audit.py --acceptance $frozenHistory --acceptance-sha $historyDigest
python scripts/identity_audit.py --acceptance $frozenHistory --acceptance-sha $historyDigest --exchange-evidence $exchangeFacts --exchange-evidence-sha $exchangeDigest --existing-audit $audit --existing-audit-sha $auditDigest
python scripts/identity_audit.py --acceptance $frozenHistory --acceptance-sha $historyDigest --lifecycle-evidence $verifiedFacts --lifecycle-evidence-sha $factsDigest
```

清单与分区引用由运行结果返回。代码月份表包含代码、稳定ID、该月首末、候选日数和警报，交易所取证券代码后缀。按代码跨月聚合可得研究期间首末出现及出现月，连接生命周期事实表可读来源。逐月Core、open及Mart引用保存在清单。原始证据沿这些版本引用追溯，无需扫描其他快照。使用 `read_revised_month(settings, revision_ref, period)` 显式读取新状态视图，不覆盖旧分区。

## 后续研究准入

可以继续此前的Top4亏损归因及固定量价因子探索。应把锁仓、摘牌、现金选择权和换股交割分开归因。正式研究前仍需补充完整可审计的证券事件档案、PIT数据到达记录、开盘竞价成交条件及退市确权和回收。冻结测试区间已被查看，今后的同区间差异仍为复核。

## 运行资源

全量扫描438秒，峰值工作集472 MB。按清单核验560个Core／Mart Parquet对象，共677.6 MB，不含重验旧身份独立Raw及元数据的额外读取。按六套候选键检查，涉及41,639,670行逻辑校验；多次聚合和哈希的物理读字节未单独计量。扫描输出约810 KB。已有扫描的名录反查约1.4秒，峰值125 MB。19条公告事实的状态修订约9秒，峰值149 MB，两次生成的补丁Parquet哈希相同。三条本地审计路径均零PandaData请求，原网络及历史台账的哈希保持一致。早期两次试跑因DuckDB关系接口和未消费结果失败，在独立空运行目录保留，修正后完整扫描通过。

全量355项回归测试通过。随后新增的名录日期竞争和缺失筛查专项测试单独通过。合成验证覆盖有效期、无重复的变码、同日冲突、同码复用、同码改名、跨年窗口、证据拒绝及状态补丁重放。实际50份身份修订与22个月Mart读回是独立于合成测试的真实数据核验。
