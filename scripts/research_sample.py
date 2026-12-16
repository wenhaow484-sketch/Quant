"""默认只说明计划；离线构建与真实采集分开，查询使用显式候选清单。"""
import json
from pathlib import Path
import _bootstrap

from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.infra.artifacts import json_new, utc_now
from quant_core.research_cache import build_cached_research
from quant_core.research_sample import collect_research_sample, research_requests
from quant_core.research_storage import query_research_snapshot, write_research_snapshot
from quant_core.request_control import add_transport_arguments


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument('--config')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('plan')
    collect = sub.add_parser('collect')
    collect.add_argument('--write', action='store_true')
    add_transport_arguments(collect)
    build = sub.add_parser('build')
    build.add_argument('--legacy-run', required=True)
    build.add_argument('--write', action='store_true')
    query = sub.add_parser('query')
    query.add_argument('--manifest', type=Path, required=True)
    query.add_argument('--sql', required=True)
    args = parser.parse_args()
    if args.command == 'plan' or (args.command == 'collect' and not args.write):
        print(json.dumps({'dry_run': True, 'network': False, 'requests': research_requests()}, ensure_ascii=False, indent=2))
        return
    settings = load_settings(args.config)
    if args.command == 'collect':
        print(json.dumps(collect_research_sample(settings, allow_http=args.allow_http_this_run), ensure_ascii=False, indent=2))
    elif args.command == 'query':
        print(query_research_snapshot(settings, args.manifest, args.sql).to_string(index=False))
    else:
        tables, report = build_cached_research(settings, args.legacy_run)
        if args.write:
            report['snapshot'] = write_research_snapshot(settings, tables, report['inputs'])
            output = settings.reports / ('research_sample_' + utc_now().replace(':', '').replace('+', '_') + '.json')
            json_new(output, report)
            report['report_path'] = str(output)
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
