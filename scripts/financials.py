"""历史三表独立版本入口；显式 --write 才采集或发布。"""

from datetime import date
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import PROJECT_ROOT, load_settings, within_root
from quant_core.financial_collection import (
    HistoricalScope,
    KEYS,
    bind_collection,
    bulk_tasks,
    check_pilot,
    collection_frames,
    multiset,
    pilot_tasks,
)
from quant_core.experiment_inputs import json_values
from quant_core.financial_factors import FACTORS
from quant_core.financial_fields import NATIVE
from quant_core.financial_mart import build_mart, query, read_mart
from quant_core.financial_warehouse import build_core, read_core
from quant_core.infra.artifacts import json_new
from quant_core.infra.artifacts import file_reference
from quant_core.reference_data import collect


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument(
        'command',
        choices=[
            'pilot',
            'collect',
            'build',
            'factors',
            'query',
            'diagnose',
            'verify',
            'inspect',
            'audit-versions',
            'compare',
            'extend-evidence',
            'coverage',
            'coverage-table',
            'filing-subjects',
            'match-fields',
            'field-versions',
        ],
    )
    parser.add_argument('--cutoff', type=date.fromisoformat)
    parser.add_argument('--config')
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--https-only', action='store_true')
    parser.add_argument('--first', default='2018q1')
    parser.add_argument('--batch-size', type=int, default=24)
    parser.add_argument('--collection', help='financial_collection.json，相对数据仓库根目录')
    parser.add_argument('--evidence', help='原公告逐列对账输入，相对仓库数据根')
    parser.add_argument('--core')
    parser.add_argument('--previous-core', help='上次独立财务 Core 清单，用于只读对照')
    parser.add_argument('--mart')
    parser.add_argument('--campaign', type=Path, default=PROJECT_ROOT / 'config/financial_expansion_v2.json')
    parser.add_argument('--acceptance')
    parser.add_argument('--coverage', help='覆盖报告清单')
    parser.add_argument('--table', choices=('monthly', 'reasons', 'comparison'), default='monthly')
    parser.add_argument('--release', type=Path, help='显式选择已冻结发布，如 config/financial_release_v1.json')
    parser.add_argument('--security')
    parser.add_argument('--at', help='带时区的决策时间')
    parser.add_argument('--factor-only', action='store_true', help='时点查询只返回六项因子及其来源')
    parser.add_argument('--period', help='字段版本查询的报告期')
    parser.add_argument('--field', choices=sorted(NATIVE))
    parser.add_argument('--start', type=date.fromisoformat)
    parser.add_argument('--end', type=date.fromisoformat)
    parser.add_argument('--research-id')
    args = parser.parse_args()
    settings = load_settings(args.config)

    from quant_core.replay_inputs import FrozenReader

    def source(name):
        value = getattr(args, name)
        release = args.release
        if release is None:
            candidates = (PROJECT_ROOT / f'config/financial_release_v{n}.json' for n in (3, 2, 1))
            release = next((path for path in candidates if path.is_file()), None)
        if not value and name in ('core', 'mart', 'acceptance', 'coverage') and release and release.is_file():
            ref = json.loads(release.read_text(encoding='utf-8')).get(name)
            if ref is None:
                parser.error(f'所选发布没有 {name} 清单，请选择相应发布或指定 --{name}')
            return FrozenReader(settings).file(ref)
        if not value:
            parser.error(f'缺少 --{name} 的明确来源')
        path = Path(value)
        if path.is_absolute():
            path = path.resolve().relative_to(settings.warehouse)
        return within_root(settings.warehouse, path)

    if args.command in ('filing-subjects', 'match-fields'):
        from quant_core.financial_filing_subjects import subjects
        from quant_core.financial_field_facts import build_field_core
        action = subjects if args.command == 'filing-subjects' else build_field_core
        print(action(settings) if args.write else '复用冻结的 64 家原件。--write 独立发布，不调用供应商。')
        return
    if args.command == 'field-versions':
        from quant_core.financial_field_query import field_versions
        if not all((args.security,args.period,args.field,args.at)):
            parser.error('field-versions 需要 --security --period --field --at')
        print(json.dumps(field_versions(settings,source('core'),args.security,args.period,args.field,args.at),
                         ensure_ascii=False,allow_nan=False))
        return
    if args.command == 'extend-evidence':
        from quant_core.financial_evidence_core import extend_core

        baseline = json.loads(args.campaign.read_text(encoding='utf8'))['baseline_release']
        base_release = json.loads(within_root(PROJECT_ROOT, baseline).read_text(encoding='utf8'))
        base = FrozenReader(settings).file(base_release['core'])
        print(extend_core(settings, base, source('evidence')) if args.write else '复用冻结分区，以新公告证据发布独立Core')
        return
    if args.command == 'coverage':
        from quant_core.financial_coverage import coverage

        print(coverage(settings, args.campaign, source('mart'), source('acceptance'))
              if args.write else '全研究期原候选日覆盖，不读取标签')
        return
    if args.command == 'coverage-table':
        from quant_core.financial_coverage import public_table

        manifest = source('coverage')
        if args.table == 'comparison' and json.loads(manifest.read_text(encoding='utf8'))['kind'] != 'frozen_financial_coverage_v3':
            parser.error('新旧字段覆盖对照表需要 v3 发布')
        table = public_table(settings, manifest, args.table)
        if args.table == 'comparison':
            monthly = public_table(settings, manifest, 'monthly').set_index('month')
            columns = ['daily_mean_profit', 'daily_mean_cash', 'daily_p10_profit', 'daily_p10_cash',
                       'common_original_rows', 'common_joint_valid', 'common_daily_mean_joint',
                       'common_daily_p10_joint']
            table = table.join(monthly[columns], on='month', validate='one_to_one')
        print(table.to_csv(index=False, float_format='%.8f', lineterminator='\n'), end='')
        return

    if args.command == 'build':
        receipt, evidence = source('collection'), source('evidence')
        print(
            build_core(settings, receipt, evidence)
            if args.write
            else '已选定财报采集和公告证据，--write 发布独立 Core'
        )
        return
    if args.command == 'factors':
        path = source('core')
        print(build_mart(settings, path) if args.write else list(FACTORS))
        return
    if args.command == 'inspect':
        meta = read_mart(settings, source('mart'))[0] if args.mart else read_core(settings, source('core'))[0]
        print(json.dumps(meta, ensure_ascii=False))
        return
    if args.command == 'compare':
        from quant_core.financial_revisions import compare_snapshots

        print(
            json.dumps(
                compare_snapshots(settings, source('previous_core'), source('core')), ensure_ascii=False
            )
        )
        return
    if args.command == 'verify':
        from quant_core.financial_acceptance import verify_financial

        print(
            verify_financial(settings, source('mart'))
            if args.write
            else '独立单季、TTM、同比、平均资产及真实重述复算'
        )
        return
    if args.command == 'audit-versions':
        from quant_core.financial_collection import audit_versions

        if args.write:
            print(audit_versions(settings, allow_http=not args.https_only))
        else:
            print('核对全列/投影、具名更正前后及旧文档同日重复案例。')
        return
    if args.command == 'query':
        if not args.security or not args.at:
            parser.error('query 需要 --security 和 --at')
        result = query(settings, source('mart'), args.security, args.at, factor_only=args.factor_only)
        # Parquet 中使用 JSON 文本保存可变长来源；命令行提供可直接遍历的来源列表。
        for factor in FACTORS:
            column = factor + '_sources'
            encoded = result['factors'][column]
            result['factors'][column] = json.loads(encoded) if isinstance(encoded, str) else []
        print(json.dumps(json_values(result), ensure_ascii=False, allow_nan=False))
        return
    if args.command == 'diagnose':
        from quant_core.factor_diagnostics import run_diagnostic
        from quant_core.financial_diagnostics import financial_request
        from quant_core.research_workflow import WorkflowStore
        from quant_core.locking import exclusive_file_lock

        if not args.start or not args.end:
            parser.error('diagnose 需要固定 --start 和 --end')
        request = financial_request(settings, source('mart'), str(args.start), str(args.end))
        if not args.write:
            print(json.dumps(request, ensure_ascii=False))
            return
        store = WorkflowStore(PROJECT_ROOT, settings.data_root)
        research_id = args.research_id
        if research_id is None:
            proposal = dict(
                schema_version=1,
                question='原公告核准的六项财务因子在指定历史披露窗口覆盖多少候选？',
                hypothesis='已披露的盈利、获现和负债特征可能与未来报价收益有关。',
                mechanism='合并范围匹配的每单位资产利润和经营现金反映不同的会计信息。',
                horizon=20,
                origin='codex',
                sources=[],
                data_requirements=['原公告逐字段B级证据与冻结历史证券日'],
                factor_ids=list(FACTORS),
                evaluations=['single_factor'],
                evidence=[],
                next_step='仅在同一既有算法、相同候选与标签下做少量财务因子的固定增量比较。',
            )
            with exclusive_file_lock(store.root / 'financial_proposal.lock'):
                existing = [t['research_id'] for t in store.tasks() if t['proposal'] == proposal]
                research_id = existing[0] if existing else store.save(proposal)
        job = run_diagnostic(settings, store, research_id, request, progress=print)
        print(research_id, job['job_id'], job['state'], store.diagnostic_dir(job['job_id']))
        if job['state'] != 'complete':
            raise ValueError(job['reason'])
        return
    if args.cutoff is None:
        parser.error('采集需要显式 --cutoff')
    cutoff = args.cutoff.isoformat()
    scope = HistoricalScope(settings)
    pilot = pilot_tasks(cutoff)
    tasks = bulk_tasks(scope.codes, args.first, cutoff, args.batch_size)
    print(f'{len(scope.codes)} historical codes, {len(pilot)} pilot / {len(tasks)} bulk requests')
    if not args.write:
        return

    def fetch(requests):
        return collect(settings, requests, allow_http=not args.https_only)

    evidence = fetch(pilot)
    print(check_pilot(settings, evidence, cutoff))
    if args.command == 'pilot':
        print(evidence)
        return
    capacity = fetch(tasks[:3])
    samples = [frame for _, frame in collection_frames(settings, capacity, tasks[:3])]
    if multiset(samples[0], KEYS) != multiset(samples[1], KEYS) + multiset(samples[2], KEYS):
        raise ValueError('容量样本发现截断或分拆差异，缩小批次后恢复')
    path = fetch(tasks)
    result = json.loads(path.read_text(encoding='utf-8'))
    if any(x['status'] not in ('OK', 'EMPTY') for x in result['results']):
        raise ValueError(f'财报采集有未完成请求；恢复时复用成功Raw。详见 {path}')
    output = path.with_name('financial_collection.json')
    json_new(
        output,
        dict(
            kind='financial_collection_v1',
            inputs=scope.inputs,
            first=args.first,
            cutoff=cutoff,
            batch_size=args.batch_size,
            scope_codes=len(scope.codes),
            pilot=file_reference(settings, evidence),
            capacity=file_reference(settings, capacity),
            collection=file_reference(settings, path),
        ),
    )
    print(bind_collection(settings, output))


if __name__ == '__main__':
    main()
