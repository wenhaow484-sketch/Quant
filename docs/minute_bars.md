# 沪深 A 股历史 1 分钟行情

工作台启动后，在「数据与运维」的「1 分钟线」一行选月份、交易日，再点「查看当日数据明细」，即可查看当日全市场预览或输入股票代码。也可以[直接打开分钟行情](http://127.0.0.1:8501/?page=%E6%95%B0%E6%8D%AE%E4%B8%8E%E8%BF%90%E7%BB%B4&view=minute)。

## 运行状态和版本保护

`python scripts/minute_bars.py status` 只读展示历史计划、已完成日期及最后一次状态。历史计划与之后的盘后增量分开统计。`paused` 表示上一次运行已停止，计划仍存在。续跑先对照计划、日清单和检查点，跳过已验收日期。

`python scripts/minute_bars.py preflight` 只读预演已冻结计划的日期选择。默认按历史任务的自动修补范围核对，`--retry-failed` 可预演手动重试。输出 `skipped`、`pending`、`next_day` 和 `retrying_indexed` 分别是跳过数、待处理数、首个日期和将重试的已登记天数。该操作不建计划、不写状态、不登录，不判断当时额度或盘后放行条件，也不替代数据文件逐行核验。缺少计划、检查点与登记冲突或读取期间版本改变时返回非零。

分钟清单及检查点保留真正的生成代码指纹。已核对的同一质检版本可跨导入路径和换行差异续跑。遇到未知实现、来源不符或需要替换手工开盘复核时，任务以 `needs_review` 暂停并返回非零状态。补缺不得减少已核准的证券、交易行数或已核实的股数及金额单位，数量相同也要逐证券核对。遇到阻断先核对清单和来源，禁止靠改写指纹消除冲突。历史修复实例见 [分钟恢复记录](refactor_delivery.md#分钟补库处置)。

## 限定补证与重复请求

从项目入口使用 `scripts/minute_post_repair.py`、`scripts/minute_intraday.py` 和 `scripts/minute_crosscheck.py`。写入或真实请求须显式传 `--write`。在 Python 中只通过 `quant_core.minute_review_api` 调用相应方法，写入标志仅接受布尔值。旧版校验引擎的文件哈希属于已有回放依据，直接调内部 `run` 仍可能把字符串当作真值，不能用作写入入口。

`python -B scripts/minute_post_repair.py --local-only` 只读复核已有原报。写入分支先在锁内核对回执与历史尝试。曾有不确定请求时即使接收字节为零也不重发。只有明确在发出前等待盘后或额度的占位才可再次计划。2024-06-26 的独立候选为 14 只、3,360 行，另有 2 只停牌，原正式分区保留。

## 新增历史分区的独立复查

Q-056 只适用于已冻结的 3,375 日历史任务。旧 673 日的最早日期为 2024-03-08，其中 12 日位于原计划终点之后。新增段以旧最早日的前一计划交易日 2024-03-07 为终点。开始日按需选择，但中间必须逐日登记、有原件、有相应检查点。登记后检查点仍在写入时稍后重查。不能把原件样本或整天缺失计为核验通过。

- `python -B scripts/minute_history_review.py plan` 只读核定本次起始日、终点、日数和 `plan_sha256`。可用 `--from YYYY-MM-DD` 缩小首批范围。该命令不读取整段分钟行情。
- 首次发布或扩充使用 `python -B scripts/minute_history_review.py run --from YYYY-MM-DD --plan-sha256 <本次计划摘要> --write`。仅写独立的 `history_checks_v1` 报告、差异及其自身指针。先复核原件与当日日线名单，从原始回执在内存重算两种口径，核对已登记逐根值、交易时段、量额空缺、冲突和差额。单侧标准量额缺失、非预期交易日、部分取件或覆盖不一致时拒绝发布。
- `python -B scripts/minute_history_review.py status` 读最新已发布汇总，并核对程序、冻结范围、目录引用和检查点摘要。较早的新增日期单列。无实时逐根重算。使用 `python -B scripts/minute_history_review.py verify --receipt-sha256 <回执摘要>` 只读重放整段，凭据与程序须相符。
- 运行和验证都要读完整选定范围。建议按批扩展，不随每个交易日重复启动。相同输入复核无误后复用旧版。规则升级时必须重算，旧版保留，禁止悄悄缩小已复核的范围。这里只确认原报与入库记录能否对应，不能证明源数据一定真实或可供模拟成交。参见[阶段报告](management/PHASE_ONE.md)。

首段 122 日的日线和分钟证据分别由 `minute_resolution.py` 与 `minute_intraday.py` 核对。`minute_history_extremes.py` 单独核对百万元差额，`minute_history_evidence.py` 通过原件和证券日清单关联范围。工作台只读已固定的综合回执。[独立普通分钟观察版](management/PHASE_ONE.md#独立普通分钟观察版本)已发布并按清单核验。只供查错，保留原始量额和空值，不并入正式行情。见[首段核对及复算入口](management/PHASE_ONE.md#新增-122-日与原-673-日的交叉核验)。

## 常用查询

在 Conda `pandadata` 环境、项目根目录运行。历史回补计划的首个市场交易日是 2013-01-04，末日是 2026-11-27。共 167 个月、3,375 个交易日，逐日冻结名单合计 13,123,823 个证券日。每只证券按当时上市身份、当日状态参加核对，保留历史退市身份。已登记的日期可在工作台查看，并可切换价格口径。

```powershell
python scripts/minute_bars.py preflight
python scripts/minute_bars.py status --billing
python scripts/minute_bars.py status --inventory
python scripts/minute_bars.py verify --from 2026-11-02 --through 2026-11-27
python scripts/minute_bars.py query --from 2026-11-27 --through 2026-11-27 --adjustment plain --symbol 000001.SZ --limit 3
python scripts/minute_bars.py query --from 2026-11-27 --through 2026-11-27 --adjustment post --symbol 000001.SZ --limit 3
python scripts/minute_bars.py query --from 2026-11-27 --through 2026-11-27 --adjustment coverage --symbol 000001.SZ
python scripts/minute_bars.py query --from 2026-09-01 --through 2026-09-01 --adjustment post --symbol 000006.SZ --limit 3
```

研究时通过 `quant_core.data_api` 读取已发布的分区。单日 `read_minute(day_from=day, day_to=day)` 默认返回匹配的全部行。显式传入 `limit=20` 时，`frame.attrs` 给出 `returned_rows`、`total_rows`、`truncated` 和各交易日的发布指纹 `release_sha256_by_day`。工作台预览和 CLI 查询均显示已返回行数与匹配总行数。筛选股票后，分母也随股票条件变化。

跨日研究可使用 `iter_minute_batches(day_from=start, day_to=end, adjustment="plain")` 逐批处理。调用时一次固定区间内的已发布分区；每批最多 16,384 行，附交易日和该日发布指纹。普通与后复权价格表只包括按该口径验收的分钟线；查停牌或未通过的原因可选 `adjustment="coverage"`。

对有限区间执行盘后回补时，可运行 `python scripts/minute_bars.py run --from 2026-11-30 --through 2026-12-02 --write --require-complete`。只补一天时，起止日期相同。程序跳过已经逐股通过的交易日，检查两个 PandaData 原生口径、每只股票的 240 根行情、普通分钟量额和停牌名单。输出的 `published_days` 是已登记天数，`verified_days` 是通过全部要求的天数。仍有缺口时返回退出码 2，`pending_days` 和逐日 `adjustments` 给出日期、原因和股票代码样例。`plan` 可先只读核对交易日范围。

## 分区和版本

以下路径相对于配置的数据仓库。正式原始回包、分区、台账和运行资料都保存在本机数据根内。

| 位置 | 可查内容 |
| --- | --- |
| `raw/stock_minute_v1/<方法>/<YYYYMM>/<请求哈希>/receipt.json` | 官方 HTTPS 业务路径、SDK 版本与实现哈希、完整业务入参、接收时间、共享请求编号、字节数、原始响应文件及 SHA-256。Parquet 回包直接保存原始字节。 |
| `core/stock_minute_v1/<YYYY-MM>/<日期>/<版本>/manifest.json` | 当日冻结股票池、普通与后复权回包清单、后复权日线对照、合格价格和逐证券覆盖表的路径与哈希。 |
| `state/stock_minute_v1.duckdb` | `minute_partitions` 登记每个交易日的可查版本。`minute_plain`、`minute_post`、`minute_coverage` 分别读取绑定版本的普通价格、后复权价格及覆盖记录。 |
| `core/stock_minute_post_derived_v1/<YYYY-MM>/<日期>/<版本>/manifest.json` | 推算后复权分钟价格、逐价上下界与标记。独立视图 `minute_post_derived` 只读取与当前普通分钟及日线输入版本相符的推算分区。 |
| `reports/stock_minute_v1/jobs/2013-01-01_2026-11-27_b512/` | `plan.json` 固定日历和输入版本，`days/` 保存逐日检查点和次一市场交易日的后复权收盘收益对照。`attempts/`、`events.jsonl` 和 `run.json` 记录失败、配额等待和当前步骤，`capacity.json` 指向按实收样本估算的容量。 |

每天、每种价格口径各有一个按证券身份和分钟排序的 ZSTD Parquet。较小的行组让单股跨日查询可跳过无关数据，按日读全市场时只需一个价格文件。DuckDB 视图按月组织，登记明确文件名。新增版本先读回检查，再用事务切换索引。通过 `duckdb.connect(str(settings.state / "stock_minute_v1.duckdb"), read_only=True)` 可直接查询，`settings` 由 `quant_core.config.load_settings()` 取得。

```sql
SELECT trade_date, bar_time, open, high, low, close, volume_shares
FROM minute_plain
WHERE stock_code = '000001.SZ' AND trade_date BETWEEN DATE '2026-11-23' AND DATE '2026-11-27'
ORDER BY trade_date, bar_time;

SELECT adjustment, status, count(*) AS securities
FROM minute_coverage WHERE trade_date = DATE '2026-11-27'
GROUP BY adjustment, status ORDER BY adjustment, status;
```

## 字段与验收

| 字段 | 含义和使用条件 |
| --- | --- |
| `security_id`、`stock_code` | 当日冻结的稳定身份和带市场后缀的股票代码。跨期连接用稳定身份。 |
| `trade_date`、`bar_time`、`frequency` | 交易日、供应商返回的北京时间、固定 `1m`。核对原始 `date`、六位 `minute` 和含秒的 `datetime` 后排序。 |
| `adjustment`、`version` | `plain` 对应 `get_stock_min`，`post` 对应 `get_stock_min_post`。版本随当日冻结来源、原件与质量规则确定。 |
| `open/high/low/close` | 该分钟按所选价格口径的开高低收。对完整日分别取首开、最高、最低、末收，逐项核对。普通与冻结普通日线的允许误差为 0.000001。后复权与供应商日线的允许误差为 0.000051，另核冻结后复权开、收。日线有只保留四位小数的日期，也有保留更多位数的日期，原始价格按其实际精度保留。 |
| `volume_native`、`amount_native`、`num_trades` | 原始分钟量、额和成交笔数。后复权量可有小数。后复权量额保留供应商数值。 |
| `volume_shares`、`amount_cny` | 仅对普通分钟开放，两个字段独立验收。逐分钟量为整数且全日合计与已验日线股数相符，才写股数。全日分钟金额之和与已验日线人民币金额相差不超过 1 元，才写人民币元。未证实的单位留空。 |

合格价格须有 240 个互异的整分钟标签，上午 09:31–11:30、下午 13:01–15:00。逐条核对日期、证券、OHLC 边界、有限非负量额和整数笔数。开盘竞价的量价如何分配到首根、收盘竞价如何拆分，仍需更细的成交证据。历史提前收市、临时停牌等可能产生短日，按缺口保留。

覆盖表对当日名单中的每只证券、每种口径各留一行。`accepted` 表示价格通过，可在价格表查到分钟线。`suspended_zero_bars`、`suspended_no_rows` 使用独立冻结的停牌状态。`vendor_no_rows`、`request_failed`、`incomplete_session`、`daily_price_difference` 和身份异常分别说明缺口。可查 `m_open…m_close`、`ref_open…ref_close`、`price_error`、`volume_error`、`amount_error` 复算。后复权的 `open_to_frozen_post` 和 `close_to_frozen_post` 是分钟汇总相对冻结后复权日线的比值。相邻市场交易日按相同稳定身份另比两套收盘收益，异常单列。

整日零成交且没有冻结停牌证据时，标为 `zero_activity_unconfirmed`，保留原件。上市前或摘牌后已在当日冻结池外的证券，当日无应到分钟行。可以对照[退市海润摘牌前后的逐日名单](early_quote_conflict_review.md)复核这种边界。

### 9 月 1 日官方后复权分钟线修复

2026-11-29 按 9 月 1 日原名单重查 12 批，后复权分钟接口当时均返回零行。11 月 30 日重发同一组请求，收到 5,213 只股票共 1,251,120 行。5,206 只各有 240 个唯一交易分钟，汇总开、高、低、收均在后复权日线核验容差内。另 7 只停牌，全天成交量、成交额和笔数均为零。

正式表 `minute_post` 已收录官方数据 1,249,440 根。逐根读回，四价、供应商原始量额及成交笔数与本次回包全部一致。正式普通分钟线也与原版本逐行一致。修复证据入口为 `reports/stock_minute_v1/rechecks/2026-09-01/current.json`，其中登记了新旧分区、旧复查记录和原推算清单。[工作台查看 9 月 1 日官方后复权](http://127.0.0.1:8501/?page=%E6%95%B0%E6%8D%AE%E8%B4%A8%E9%87%8F&view=minute&minute_day=2026-09-01&minute_adjustment=post)

8 月 31 日对 1,249,200 根供应商后复权分钟线作对照，仅用日收盘价比值时，59.30% 的分钟线四价均吻合。以日线四价共同约束因子并优先选相容的短小数，四价吻合率提高到 97.20%，最大单价差为 0.0001 元。9 月 2 日日线精度较高，用原始收盘比值可将 1,249,680 根的四价全部还原到 0.00000001 元以内。逐股结果在本机 `reports/stock_minute_v1/factor_reconstruction/`。[复现对照试验](../research/minute_factor_validation/run.py)

### 历史超时请求的逐股复查

2026-11-29 的 14 次超时可按原始请求号还原股票名单。同一日和口径内，把拆批、重试涉及的同一只股票计一次。逐股追到超时之后的成功回包，再比对 240 个分钟时点的开高低收、成交量、成交额和笔数。停牌状态另与冻结日线核对。

| 交易日 | 口径 | 超时请求 | 涉及股票 | 价格通过 | 停牌 | 单股复查 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 2026-08-11 | 普通 | 4 | 512 | 511 | 0 | 1 |
| 2026-08-11 | 后复权 | 3 | 512 | 511 | 1 | 0 |
| 2026-08-10 | 普通 | 6 | 512 | 512 | 0 | 0 |
| 2026-07-23 | 后复权 | 1 | 16 | 14 | 2 | 0 |

8 月 11 日普通线有一只股票最早三分钟均无成交，显示昨收价。单股重取的 240 根与原批次逐行相同，首个有成交分钟的开盘价与日线一致。首次验收以首根分钟线核对日开盘，复查表 `minute_rechecked_bars` 保存当时的质量标记、原价、回执摘要和逐分钟成交标记 `has_trades`。随后经 iFinD 核对，这只股票已列入下述普通分钟线正式版本。[在工作台查看这 240 根](http://127.0.0.1:8501/?page=%E6%95%B0%E6%8D%AE%E8%B4%A8%E9%87%8F&view=minute&minute_day=2026-08-11&minute_adjustment=plain&minute_symbol=002694.SZ)

本机仓库 `reports/stock_minute_v1/timeout_coverage/2026-11-29/` 存有 14 次请求汇总与逐股回执索引。运行 `python research/minute_timeout_coverage/run.py` 可用本机原件核对，首次使用 `--write` 时会登记核验结果并复用已有的单股回包。复查表与日分区版本绑定。[复查程序](../research/minute_timeout_coverage/run.py)

### 首个有成交分钟的独立核对

本次名单来自已入库的 135 个交易日。133 个股票交易日符合初筛条件，即开头有零成交分钟，按首笔成交所在分钟重算后，日线四价、量额和成交笔数都能对上。逐一向 iFinD 查询同日的不复权分钟线、日线和日成交笔数，再与 PandaData 原件对齐。125 个通过，涉及 42 只股票、66 个交易日，普通分钟正式表增加 30,000 根。其余 8 个均在有成交的分钟出现价格差异，逐股保留在覆盖表和核对报告中。

两家必须在全部 240 个时点的成交状态和成交股数上相符。有成交的分钟逐项核对开、高、低、收。开头几个空分钟允许两家显示不同的占位价，同时要求量额为零；首次成交以后的空分钟也核对显示价格。全天开盘取首个有成交分钟的开盘，最高、最低及收盘取有成交分钟的最高、最低及末收，再与日线核对。入库的 240 根一律取 PandaData 原值。

125 个通过项中，64 个的逐分钟金额精确到分相同。另有 52 个的累计金额按元就近取整后相同，9 个的累计金额取整数元后相同。每个股票交易日都要用同一种规则重现全部 240 个累计值，并单独核对全天成交额。成交笔数先逐分钟核对 PandaData 普通线和后复权线，再与 iFinD 的日成交笔数 `ths_trans_num_stock` 核对全天合计。此次 iFinD 分钟接口提供四价、量和额，笔数的独立证据到日为止。

正式覆盖表的 `opening_check=first_traded_minute` 标记此次通过的证券日。`first_traded_at` 是首个有成交分钟的时间，`leading_empty_minutes` 是此前的零成交分钟数，`ifind_daily_trades` 是 iFinD 全天笔数，`ifind_amount_basis` 记录成交额核对方法。原覆盖记录的 `m_open`、`ref_open` 和 `price_error` 保留首次验收值，历史版本可按清单追溯。本机核对报告位于 `reports/stock_minute_v1/opening_review/ifind/readback/`。[逐项比对程序](../research/minute_opening_review/ifind_compare.py) · [正式视图读回程序](../research/minute_opening_review/verify_official.py)

### 八个剩余证券日的分钟价差

对上轮 8 项留存 PandaData 和 iFinD 各 240 根原始分钟报价，标明首次空分钟显示价差、至少一方有成交时的首次价差、成交股数首差和原始成交额首差。两家日线四价及各自分钟合成的日线按证券日列出。工作台在「分钟价与日线四价对照」中提供逐股明细及全天两家的 CSV 下载。

其中 2 项仅首个成交分钟存在成交价差。用该分钟结束前 iFinD 快照中的日开、当时日高、日低、最新价和累计成交股数核实，价格落在 PandaData 原值上，新增 480 根正式普通分钟线。1 项另有整日快照证据，覆盖表 `ifind_amount_basis=snapshot_cumulative_within_half_yuan` 表示 240 个分钟终点的累计股数逐点相同、累计成交额逐点最多差半元且收盘总额完全一致，原始成交额保留供应商整元精度。收盘集合竞价以 15:00 快照计入末根。原 133 项中累计通过 127 项。

其余 6 项在相邻分钟间存在成交量归属差异。2 项的争议成交在分钟终点前已见于 iFinD 快照，另 4 项超出本次账号的三个月快照历史范围。日线四价及全天总量无法确定这些成交落在哪一分钟。版本化明细在本机 `reports/stock_minute_v1/opening_review/ifind/readback/<版本>/8个股票交易日逐项对照.md`。[逐分钟复算程序](../research/minute_opening_review/disputed_minutes.py) · [正式表读回和逐股明细](../research/minute_opening_review/dispute_report.py)

### 六项按指定来源收录

上述 6 个股票交易日已进入普通分钟正式表。每个交易日的 240 根均采用 iFinD 不复权开高低收、成交股数和人民币成交额。逐分钟笔数留在 PandaData 原报的分钟上。六项共 1,440 根，每天笔数合计都等于 iFinD 日成交笔数。全名单 133 项现均能从普通分钟表读回，原有 127 项保留原口径。

正式行的 `quote_source=iFinD`、`num_trades_source=PandaData` 标明分字段来源。`num_trades_timing_diff=true` 标记两家的分钟成交股数有差异，共 16 根，其中 6 根连该分钟有无成交的判断也不同。在这 16 根，使用 iFinD 成交量判断该分钟有无成交，PandaData 笔数按原时点展示。其余 1,424 根成交股数一致。老版本缺少来源列时，普通价和笔数均来自 PandaData。覆盖表的 `opening_check=ifind_quotes_panda_trades` 标明本次收录，原始对账列保留首次验收数值。来源清单保留两份原件、上一版本和原差异原因。

[查看一项分时差异](http://127.0.0.1:8501/?page=%E6%95%B0%E6%8D%AE%E8%B4%A8%E9%87%8F&view=minute&minute_day=2026-11-04&minute_adjustment=plain&minute_symbol=688622.SH) · [从正式表核对两家原件](../research/minute_opening_review/verify_official.py)

### 普通分钟线随机抽样

2026-11-29 对已登记的 135 个交易日做独立分层抽样。样本框为 2026-05-14 至 2026-11-27 有成交、有完整分钟记录的沪深普通 A 股，排除前述 133 项后共 702,185 个股票交易日。预先固定每天上海、深圳各两只的名单，共 540 项、514 只股票、129,600 根分钟线。比较时从两家原始回包读取，独立核对 09:25 至 09:31 的 iFinD 短窗口。

iFinD 单列 09:30 的开盘记录。直接比同名分钟时，533/540 项的四价或股数有差异。把开盘记录与 iFinD 的 09:31 合成同一区间后，剩 11/540 项、90/129,600 根。样本的证券日比例为 2.04%，按各日沪深实际证券日数加权估计为 1.81%，近似 95% 区间为 0.74% 至 2.88%。将单分钟金额差超过 1 元也纳入后，为 13/540 项、262/129,600 根。该归并只用于抽样对账。开盘异常组按同一标准有 8/133 项四价或股数不同，其中 6 项有成交股数的分钟归属差异。

工作台在「数据质量 → 分钟行情 → PandaData 与 iFinD 的抽样差异」展示分母、金额比较口径和逐项下载。本地版本报告在 `reports/stock_minute_v1/ifind_random_sample/v1/`。[抽样和原件](../research/minute_opening_review/sample_sources.py) · [逐分钟及分层统计](../research/minute_opening_review/sample_comparison.py)

### 推算后复权

2026-09-01 的旧分区曾按上述四价法补入独立的「推算后复权」口径。逐股用普通和后复权日线的开、高、低、收找出所有相容的乘数，在最多六位小数的候选中优先选小数位最少的，同精度优先取靠近区间中点的。普通分钟价与当日某个普通日线价相等时，直接采用该日线价对应的后复权价。因子用到收盘后的完整日线，历史盘中策略须遵守这个可得时间。

| 可查字段 | 含义 |
| --- | --- |
| `adjustment`、`price_source`、`version` | 值分别为 `post_derived`、「推算后复权」和推算版本。输入清单绑定普通分钟、两套日线、供应商缺口复查、逐股因子及计算程序。 |
| `open`、`high`、`low`、`close` | 各自选定的后复权价格，保留四位小数。每只股票的 `adjustment_factor` 单独保存。 |
| 各价的 `_lower`、`_upper`、`_is_unique` | 同一股票当天共用一个正乘数、就近取四位小数时的价格范围。计算范围时允许所有相容乘数及半格两种取舍。上下界相等标「可唯一确定」，否则标「估算」。 |

旧版验收独立读回了全部 5,206 只股票、1,249,440 根线。4,997,760 个价格中有 3,257,893 个可唯一确定，另有 1,739,867 个各有两个相差 0.0001 元的候选值。逐价与冻结的试验程序复算一致，5,206 只的分钟汇总均吻合后复权日线四价。另有 7 只当日停牌。[当时的逐价验收程序](../research/minute_factor_validation/verify_derived.py)

需重现旧研究时，用本次修复记录中的 `archived_derived` 引用读取冻结的推算清单。本机旧版验收记录位于 `reports/stock_minute_v1/derived_post/2026-09-01/<版本>/验收记录.md`。当前查询该日后复权行情请选 `post`。

后复权日线的四位小数会影响按收盘价计算的收益，价格越小越明显。首批连续 42 个交易日中，已通过价格核对的相邻证券日共有 213,624 对，其中一对收益相差约 1.50 个基点。两天收盘的差值均在四位小数舍入范围内。跨日计算应明确使用哪套收盘价。逐日核对可从作业目录的 `days/` 找到。

冻结日线已经提供普通 OHLC 和后复权开、收。为给后复权最高、最低也建立对照，作业按当月历史名单分批复用或补取 `get_stock_daily_post` 的四个日价。两个分钟接口均使用完整日内窗口。前复权、实时分钟和其他分钟频率见[开发细则中的供应商参考库入口](development_rules.md#pandadata-资料按需检索)。

## 续跑与度量

```powershell
python scripts/minute_bars.py plan --from 2013-01-01 --through 2026-11-27
python scripts/minute_bars.py run --from 2013-01-01 --through 2026-11-27 --write --wait
python scripts/minute_bars.py capacity
```

`plan`、`status`、`query` 和默认的 `capacity` 仅读取本机。启动作业使用 `run --write`，同一路径的第二个写入实例会让出锁。每次按一个交易日、一组代码请求两种口径，先处理最近日期。中断后重用请求哈希和校验通过的回执，仅补缺失部分。`--max-days 1` 可用于小规模执行。`--from` 和 `--through` 可指定其他有冻结日线的区间。

### 额度与对账

每日盘后更新优先。用 `python -B scripts/after_close_status.py` 看严格质量结论，用 `python -B scripts/minute_bars.py status` 看历史下载本身的 `transfer_admission`、`worker` 和 `next_unindexed_day`。两者各按自己的时钟和证据判断。交易日北京时间 20:20 至 20:40、22:20 至 22:40 主动避让盘后，20:30 前按上个到期交易日检查。日历、日线、2026-11-30 起的增量、请求和原件须满足 [传输检查](../src/quant_core/after_close_priority.py)。独立隔离且逐只回验过的价格冲突可以保留，仍计入严格验收失败。不得以此作为研究许可。

历史任务在分钟写锁外等候，跨零点或进入盘后窗口重新核对。按[进程协调实现](../src/quant_core/minute_supervisor.py)分开识别停等额度、服务错误、其他进程占锁及待人工复核。可恢复的服务故障按 15 分钟、1 小时、6 小时的阶梯等待，重启也要延续已有等待。原 00:08 的恢复触发沿用同一检查，先读进度，禁止并发另起同一补库。版本和分母见[首轮核验](management/PHASE_ONE.md)。

独立证据按日线重算、同分钟双源匹配、快照时钟、量额区间分开登记。普通分钟用成交股数乘原始最低价和最高价确定金额范围。单位待核保留空值，金额超界逐分列差。后复权价格不与原金额直接相乘。成交前展示价、真实成交价与累计快照是不同字段。价量超界、同源报价或时钟合流均不能给出实际可成交证明。

分钟线按照实际调用的接口记账，普通、前复权、后复权共用 A 股分钟模块。作业为核对价格调用的后复权日线归到 A 股日线模块。2026-12-01 的账户权益截图显示每日 5 G、每分钟 300 次。请求同时检查模块与全账户的流量和频率，计入认证及其他产品。日线盘后作业持锁时，涉及日线对账的请求需要让行。[账户额度核验](lhb.md#pandadata-额度)

用量估算使用本机读到的 HTTP 响应正文，涵盖成功、失败和重试。以后台反馈的次数及两位小数用量与本地回包校准，当前显示换算为 1 GiB = 2³⁰ 字节。每个请求发送前预留一次最大响应（64 MiB 加一个越界检测字节）。分钟请求正常结束或在网络超时后关闭时，按已读取的正文结算。读到一部分后断开也计入已读部分，失败类别和请求次数保留。进程崩溃、正传输或缺少终态记录的请求保留原预留。工作台「数据质量 → 分钟行情」显示实收流量、未结请求笔数及预留量、已结算超时笔数和可用额度。供应商的实际计费以账号后台为准。

历史未结请求可按北京时间账期逐笔核对。在项目根目录运行下面第一条命令查看明细，第二条只结算已经同时匹配本地计量账本、单笔失败记录和作业终态事件的请求。结算清单保存原预留、实收、接口、交易日、请求编号和证据摘要。重复执行只处理仍未结算的请求。日额度等待期间，每分钟复核同一准入条件，已有余额足够发出下一次请求时即可从断点接续。供应商限频则遵守原冷却时间。

```powershell
python scripts/minute_bars.py settle-timeouts --billing-day 2026-11-29
python scripts/minute_bars.py settle-timeouts --billing-day 2026-11-29 --write
```

历史请求可凭同一编号、请求和响应字节追溯到回执或失败记录。`reconcile-billing --billing-day YYYY-MM-DD --reported-g G --reported-calls N --write` 会补登记模块、对照给定日期当时的后台累计数并把结果保存在数据仓库的 `reports/stock_minute_v1/quota_reconciliation/`。在其他客户端空闲、且本次数据采集暂停时对账，可避免取数过程中两个读数的时间差。尚未查明归属的旧业务请求在该日各模块准入检查中继续预留。旧账本、历史回执和价格分区仍可追溯。连续业务故障和重复无进展会记入台账。存在请求失败的日分区可在同一计划上使用 `run --write --wait --retry-failed`，新一轮重试另存记录。

如果 SDK 读取已收到的 Parquet 失败，作业可用独立 DuckDB 连接读取同一份完整回包，核对 HTTP 状态、压缩方式、长度（如有）、字段、日期与证券，再走逐股价格验收。仍然失败会保留错误记录及可辨认的 Parquet 原件。单批失败先有限重试、拆小批隔离，同一口径连续三个独立批次完全不可用会中断并留证。全期首遍结束后，作业会自动再补一轮有请求失败或缺少后复权日线请求的日期。这轮补查也有独立清单和检查点。分钟汇总与日线实测不符的证券日继续在覆盖表中逐项列出。

本机任务「Quant-PandaData-Minute-20130101-20261127」在独立进程中执行。关闭聊天或锁屏后可继续运行。电脑睡眠或关机会暂停，唤醒后继续，重启后在本机用户登录时恢复。登录会话中的每日 00:08 触发器可恢复意外退出的进程，已运行的实例会忽略重复触发。认证、权益或证书被拒会留待核原因，修正配置或明确重试后再取数。容量按样本回包字节和历史逐日股票数估算，再按分钟模块的每日容量折算额度日。可运行 `capacity --write` 保存估算及其依据。

全期 3,375 日均有检查点后，作业复核发布版本、原始回执、文件哈希和逐日覆盖，再从已发布的分钟文件独立汇总 OHLC、检查唯一键和普通量额单位。作业目录的 `completion/current.json` 指向可打开的 HTML 完成报告，其中列明价格通过、停牌、其他缺口及普通量额核验情况，并附全期读回结果。全期还有缺口时，标题会写明。达到这个终态后，作业提交一次本机通知并退出。
