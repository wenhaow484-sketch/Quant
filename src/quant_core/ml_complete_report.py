"""Validate and render an aggregate-only block from the accepted V9 verification.

No data fetch, publication, or file writes. The caller must supply the final
verify output, after its publication gates pass; local checkpoints are rejected.
"""
from collections import Counter
import csv
import json
from pathlib import Path
import re


FACTORS = {
    'size': 'Size', 'bp': 'BP', 'ep': '归母 EP', 'parent_roe_ttm': '归母 ROE',
    'revenue_yoy': '营收同比', 'leverage': '资产负债率', 'cash_profit': '现金利润比',
    'roa_ttm': '合并 ROA', 'all_eight': '八项同时有效',
}
POOLS = {'all': '全部冻结候选', 'price_volume': '量价合格池'}
KNOWN_LIMITS = {'formula_undefined', 'scope_incomparable', 'not_public'}
REQUESTS = {
    'directory_http': '官方目录 HTTP 请求', 'old_value_directory_http': '其中旧值核验目录请求',
    'pdf_http': '公告原件 HTTP 请求（含失败和重试）', 'requested_urls': '实际请求的不同原件 URL',
    'referenced_original_urls': '已引用的不同原件 URL（包括缓存）',
    'pdf_response_bytes': '原件响应字节', 'panda_http': 'PandaData HTTP 请求',
    'panda_business': '其中 PandaData 业务请求',
}


def integer(value):
    if isinstance(value, bool) or not re.fullmatch(r'\d+', str(value)):
        raise ValueError('Aggregate count must be a nonnegative integer')
    return int(value)


def validate_report_inputs(summary, monthly_rows):
    """Reconcile monthly CSV counts, official totals, stages and deduplicated limits."""
    if summary.get('stage') != 'complete' or summary.get('version') != 'ml_complete_v9':
        raise ValueError('Only accepted complete V9 verification can render a final report')
    if any(not re.fullmatch(r'[0-9a-f]{64}', str(summary.get(k, ''))) for k in ('baseline', 'panel')):
        raise ValueError('Missing immutable baseline or panel SHA-256')
    if not isinstance(summary.get('requests'), dict):
        raise ValueError('Missing final request accounting')
    coverage = {}
    for record in summary['coverage']:
        key = record['pool'], record['factor']
        if key in coverage or key[0] not in POOLS:
            raise ValueError('Duplicate or unknown coverage pool')
        coverage[key] = record
    needed = {(pool, factor) for pool in POOLS for factor in FACTORS}
    if not needed <= coverage.keys():
        raise ValueError('Incomplete eight-factor coverage')
    monthly, months, seen = Counter(), set(), set()
    for row in monthly_rows:
        month = row['month']
        if not re.fullmatch(r'20\d{2}-(0[1-9]|1[0-2])', month):
            raise ValueError('Invalid month')
        key = row['pool'], row['factor']
        if key not in coverage or (month, *key) in seen:
            raise ValueError('Duplicate or unknown monthly coverage key')
        seen.add((month, *key)); months.add(month)
        values = {k: integer(row.get(k, 0)) for k in ('before', 'after', 'added', 'exited', 'corrected', 'denominator')}
        den = values['denominator']
        if max(values['before'], values['after'], values['corrected']) > den:
            raise ValueError('Monthly count exceeds its denominator')
        if values['added'] - values['exited'] != values['after'] - values['before']:
            raise ValueError('Monthly additions and exits do not reconcile')
        if int(row['net']) != values['after'] - values['before'] or values['added'] > values['after'] or values['exited'] > values['before']:
            raise ValueError('Invalid monthly additions, exits or net change')
        for field, count in values.items():
            monthly[*key, field] += count
    if not months or len(months) != integer(summary['months']) or seen != {(m, *key) for m in months for key in coverage}:
        raise ValueError('Incomplete monthly coverage grid')
    serial = sorted(int(m[:4]) * 12 + int(m[5:]) - 1 for m in months)
    if serial != list(range(serial[0], serial[-1] + 1)):
        raise ValueError('Missing month inside the report window')
    denominators = {}
    for key, row in coverage.items():
        for field in ('before', 'after', 'added', 'exited', 'corrected', 'denominator'):
            if integer(row.get(field, 0)) != monthly[*key, field]:
                raise ValueError('Monthly and total counts differ: ' + str(key) + '/' + field)
        den, before, after = (integer(row[k]) for k in ('denominator', 'before', 'after'))
        if integer(row['added']) - integer(row['exited']) != after - before or int(row['net']) != after - before:
            raise ValueError('Total additions and exits do not reconcile')
        previous = denominators.setdefault(key[0], den)
        if previous != den:
            raise ValueError('Factors use different frozen denominators')
        for field in ('local_stage', 'after_targeted_review'):
            if field in row:
                integer(row[field])
        if ('local_stage' in row) != ('after_targeted_review' in row):
            raise ValueError('Incomplete recovery-stage classification')
        if 'local_stage' in row and row['local_stage'] + row['after_targeted_review'] != row['added']:
            raise ValueError('Recovery stages do not sum to additions')
        if key[1] == 'all_eight' and any(after > integer(coverage[key[0], factor]['after']) for factor in FACTORS if factor != 'all_eight'):
            raise ValueError('Intersection exceeds a factor count')
    if denominators['price_volume'] > denominators['all']:
        raise ValueError('Qualified denominator exceeds all candidates')
    remaining = Counter()
    for row in summary['common_remaining']:
        key = row['pool'], row['reason']
        if key in remaining or key[0] not in POOLS:
            raise ValueError('Duplicate or unknown common remaining category')
        remaining[key] = integer(row['days'])
    for pool, den in denominators.items():
        after = integer(coverage[pool, 'all_eight']['after'])
        if sum(v for (p, reason), v in remaining.items() if p == pool and reason != 'recovered') != den - after:
            raise ValueError('Deduplicated common remaining does not reconcile')
        blocked = sum(remaining[pool, reason] for reason in KNOWN_LIMITS)
        expected = dict(to_95=max(0, (95 * den + 99) // 100 - after),
                        to_99=max(0, (99 * den + 99) // 100 - after),
                        conditional_max=den-blocked, remaining_after_known_limits=den-blocked-after)
        if summary['thresholds'][pool] != expected:
            raise ValueError('Threshold or conditional ceiling differs from counts')
    for key in REQUESTS:
        if key in summary['requests']:
            integer(summary['requests'][key])
    return coverage, remaining, sorted(months)


def _rate(count, denominator):
    return f'{100*count/denominator:.2f}%' if denominator else '无合格样本'


def render_report(summary, monthly_rows):
    """Return a Chinese Markdown block, without modifying publication artifacts."""
    coverage, remaining, months = validate_report_inputs(summary, list(monthly_rows))
    lines = ['<!-- V9 accepted aggregate block -->', '',
             f"逐键核验覆盖 {months[0]} 至 {months[-1]}，共 {len(months)} 个月。表中数量均为证券日。", '',
             f"发布面板的 SHA-256 为 `{summary['panel']}`。", '']
    for pool, name in POOLS.items():
        den = integer(coverage[pool, 'all_eight']['denominator'])
        lines += [f'**{name}（{den:,} 个证券日）**', '',
                  '| 指标 | V8 有效 | V9 有效 | V8 覆盖 | V9 覆盖 | 变化（百分点） | 新增 | 退出 | 净增 | 旧有效值修正 |',
                  '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
        for factor, label in FACTORS.items():
            row = coverage[pool, factor]
            change = f"{100*(row['after']-row['before'])/den:+.2f}" if den else '无合格样本'
            lines.append(f"| {label} | {row['before']:,} | {row['after']:,} | {_rate(row['before'],den)} | "
                         f"{_rate(row['after'],den)} | {change} | {row['added']:,} | {row['exited']:,} | "
                         f"{row['net']:+,} | {row.get('corrected',0):,} |")
        stages = [coverage[pool, key] for key in FACTORS if 'local_stage' in coverage[pool, key]]
        if stages:
            lines += ['', '| 新增来源阶段 | 本地阶段 | 定向核验后新增 |', '|---|---:|---:|']
            for row in stages:
                lines.append(f"| {FACTORS[row['factor']]} | {row['local_stage']:,} | {row['after_targeted_review']:,} |")
        lines += ['']
    lines += ['**八项共同覆盖的距离与限制**', '', '有多个缺项的证券日在下表只计一次。', '',
              '| 固定候选池 | 达 95% 尚需 | 达 99% 尚需 | 已知公式限制 | 已知范围限制 | 当时尚未公开 | 排除已知限制后的理论上限 | 尚待证空间 |',
              '|---|---:|---:|---:|---:|---:|---:|---:|']
    for pool, label in POOLS.items():
        t = summary['thresholds'][pool]
        lines.append(f"| {label} | {t['to_95']:,} | {t['to_99']:,} | {remaining[pool,'formula_undefined']:,} | "
                     f"{remaining[pool,'scope_incomparable']:,} | {remaining[pool,'not_public']:,} | "
                     f"{t['conditional_max']:,} | {t['remaining_after_known_limits']:,} |")
    lines += ['', '条件上限假设现行公式、金融收入范围与公开时点限制继续适用，且其余待证金额均能通过核验。'
              '只有取得相应证据后，待证证券日才可能转为实际新增。', '',
              '**实际请求汇总**', '', '下表按冻结账本汇总。HTTP 次数包括失败和重试，原件 URL 数按地址去重。', '',
              '| 项目 | 实际数量 |', '|---|---:|']
    for key, label in REQUESTS.items():
        if key in summary['requests']:
            lines.append(f"| {label} | {summary['requests'][key]:,} |")
    lines += ['', '数据质量时间轴与因子库读取同一 V9 发布及质量索引，支持逐月、逐日查看覆盖和缺因。'
              '使用 `load_month(month, version="v9")` 读取正式面板。'
              '运行 `python scripts/ml_complete.py verify` 可只读复核发布。', '', '<!-- /V9 accepted aggregate block -->', '']
    return '\n'.join(lines)


def render_from_files(summary_path, monthly_csv_path):
    summary = json.loads(Path(summary_path).read_text(encoding='utf-8'))
    with Path(monthly_csv_path).open(encoding='utf-8', newline='') as handle:
        return render_report(summary, csv.DictReader(handle))
