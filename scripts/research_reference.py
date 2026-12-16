"""研究基础数据受控入口；不训练、不修改原实验。"""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))

from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.reference_data import audit_tasks, collect
from quant_core.reference_build import build_reference, load_reference_plan, read_reference
from quant_core.reference_diagnostics import diagnose
from quant_core.infra.hashing import fingerprint
from quant_core.infra.artifacts import file_reference
from quant_core.replay_inputs import FrozenReader
from quant_core.infra.resources import peak_working_set


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['audit', 'build', 'catalog', 'inspect', 'diagnose', 'results'])
    parser.add_argument('--config')
    parser.add_argument('--plan', default='config/research_reference_v1.json')
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--https-only', action='store_true')
    parser.add_argument('--domain', help='能力目录的明确数据域名称')
    args = parser.parse_args()
    if args.command == 'results':
        root=Path(__file__).resolve().parents[1]
        summary=json.loads((root/'docs/research_reference_summary.json').read_text(encoding='utf-8'))
        reader=FrozenReader(load_settings(args.config))
        report=reader.json(summary['diagnostic'])
        dataset=reader.json(report['design']['dataset'])
        if dataset['plan']!=load_reference_plan(args.plan):parser.error('该方案没有此已发布诊断')
        if report['kind']!='research_reference_diagnostic_v1' or report['status']!='complete':parser.error('未完成的诊断')
        for ref in [*report['outputs'].values(),*report['protection']['inputs']]:
            reader.file(ref, data_root=ref.get('root') == 'data_root')
        print(json.dumps(dict(reference=summary['diagnostic'],benchmarks=report['benchmark_summary'],
            exposures=report['exposure_summary'],industry=report['industry']),ensure_ascii=False,indent=2))
        return
    if args.command == 'catalog':
        catalog=json.loads((Path(__file__).resolve().parents[1]/'config/pandadata_capabilities_v1.json').read_text(encoding='utf-8'))
        domains=catalog['domains']
        if args.domain:
            domains=[x for x in domains if x['domain']==args.domain]
            if not domains:parser.error('未知数据域')
        print(json.dumps(domains,ensure_ascii=False,indent=2))
        return
    if args.command in ('inspect','diagnose'):
        settings=load_settings(args.config)
        plan=load_reference_plan(args.plan)
        manifest=settings.core/'research_reference_v1'/fingerprint(plan)/'manifest.json'
        if not manifest.is_file():parser.error('该方案尚未完整发布，不能替代为其他版本')
        ref=file_reference(settings,manifest)
        if args.command=='diagnose':
            print(json.dumps(diagnose(settings,ref,peak_memory=peak_working_set) if args.write else
                dict(action='read published M0-M3; publish independent diagnostic',dataset=ref,requires_write=True),ensure_ascii=False,indent=2))
        else:
            report=read_reference(settings,ref)
            if report['plan']!=plan:parser.error('发布清单与所选方案不符')
            print(json.dumps(dict(reference=ref,status=report['status'],coverage=report['coverage'],
                resources=report['resources'],known_limits=report['known_limits']),ensure_ascii=False,indent=2))
        return
    if args.command == 'build':
        print(json.dumps(build_reference(load_settings(args.config), args.plan, write=args.write,
            allow_http=not args.https_only, peak_memory=peak_working_set), ensure_ascii=False, indent=2))
        return
    tasks = audit_tasks()
    if not args.write:
        print(json.dumps(tasks, ensure_ascii=False, indent=2))
        return
    print(collect(load_settings(args.config), tasks, allow_http=not args.https_only))


if __name__ == '__main__':
    main()
