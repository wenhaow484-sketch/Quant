"""从不可变验收及其质量证据恢复历史输入，不读取当前推荐/采集台账。"""
import pandas as pd

from .infra.hashing import fingerprint
from .config import within_root
from .infra.hashing import sha256
from .market_cache import combined_calendar
from .infra.artifacts import read_json_reference


def frozen_history_inputs(settings, acceptance):
    report = read_json_reference(settings, acceptance)
    periods = sorted(report.get('monthly', {}))
    if (report.get('kind') != 'history_completion_batch_acceptance_v1' or report.get('pass') is not True
            or not periods or periods != list(pd.period_range(periods[0], periods[-1], freq='M').astype(str))):
        raise ValueError('需要明确、连续且通过验收的历史输入')
    pairs = list(zip(periods, periods[1:]))
    if set(report['completed_open_close_boundaries']) != {':'.join(p) for p in pairs}:
        raise ValueError('冻结月份的连续边界证据不完整')
    references, qualities = {}, []
    for period in periods:
        ref = report['monthly'][period]['base_core']['quality']
        quality = read_json_reference(settings, ref)
        calendar_ref = quality.get('calendar_source', {}).get('reference')
        if quality.get('period') != period or not calendar_ref or calendar_ref.get('method') != 'get_trade_cal':
            raise ValueError(f'{period} 冻结质量报告缺少可验证的日历来源')
        # source_catalog只是当初发现位置，既不是数据来源，也不要求其仍是推荐版本。
        canonical = {k: v for k, v in calendar_ref.items() if k != 'source_catalog'}
        references[fingerprint(canonical)] = canonical
        qualities.append(ref)
    refs = list(references.values())
    calendar = combined_calendar(settings, refs, periods)
    for period in periods:
        recorded = pd.DatetimeIndex(pd.to_datetime([r['trade_date'] for r in report['monthly'][period]['daily_coverage']]))
        actual = calendar[calendar.strftime('%Y-%m') == period]
        if not recorded.equals(actual):
            raise ValueError(f'{period} 冻结日历与验收覆盖日期冲突')
    snapshot = dict(kind='frozen_history_inputs_v1', acceptance=acceptance, periods=periods,
        quality_references=qualities, calendar_references=refs,
        calendar_sha256=fingerprint(calendar.strftime('%Y%m%d').tolist()),
        calendar_origin='acceptance -> base_core.quality -> calendar_source.reference',
        current_collection_ledger_required=False)
    return report, periods, pairs, calendar, snapshot


def verify_file(settings, reference):
    path = within_root(settings.warehouse, reference['path'])
    if sha256(path) != reference['sha256']:
        raise ValueError(f'冻结文件哈希不符 {path.name}')
    return path


def read_published_comparison(settings, reference):
    """查看已保存结果只核验内容及来源，当前实现无需等于历史实现。"""
    report = read_json_reference(settings, reference)
    if (report.get('kind') != 'backtest_contract_comparison_v1' or report.get('status') != 'complete'
            or report.get('research_ready') is not False):
        raise ValueError('不是已验收发布的契约对照')
    seen = {}
    for ref in report['protected_inputs']:
        root = settings.data_root if ref.get('root') == 'data_root' else settings.warehouse
        path = within_root(root, ref['path'])
        if path in seen and seen[path] != ref['sha256']:
            raise ValueError('已发布来源存在同路径引用冲突')
        seen[path] = ref['sha256']
        if sha256(path) != ref['sha256']:
            raise ValueError(f'历史输入缺失或哈希冲突 {path.name}')
    for ref in report['outputs'].values():
        verify_file(settings, ref)
    if 'configuration.json' in report['outputs']:
        saved = read_json_reference(settings,report['outputs']['configuration.json'])
        if saved != report['configuration']:
            raise ValueError('发布清单与配置产物冲突')
    if 'input_snapshot' in report and report['input_snapshot'] != report['outputs'].get('frozen_inputs.json'):
        raise ValueError('发布清单与冻结输入描述冲突')
    return report
