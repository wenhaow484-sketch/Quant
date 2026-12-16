"""Reproduce the limited balance-source review. Only probe/originals contact external services."""
import argparse
from datetime import datetime
import json
from zoneinfo import ZoneInfo

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command
from quant_core.config import PROJECT_ROOT,load_settings
from quant_core.financial_balance_facts import close_asof
from quant_core.financial_balance_probe import probe
from quant_core.financial_filing_subjects import read
from quant_core.infra.artifacts import file_reference
from quant_core.replay_inputs import FrozenReader


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('step',choices=['probe','originals','publish','verify','field'])
    parser.add_argument('--config')
    parser.add_argument('--security'); parser.add_argument('--period')
    parser.add_argument('--at',help='ISO decision timestamp including UTC offset')
    args=parse_command(parser, read_only=('field', 'verify'), action='step');settings=load_settings(args.config);reader=FrozenReader(settings)
    if args.step=='probe':
        result=file_reference(settings,probe(settings))
    elif args.step=='originals':
        from quant_core.financial_balance_originals import originals
        result=file_reference(settings,originals(settings))
    else:
        refs=read(PROJECT_ROOT/'config/financial_balance_scope_release_v1.json')
        if args.step=='publish':
            from quant_core.financial_balance_scope import publish
            result=file_reference(settings,publish(settings,reader.file(refs['probe']),reader.file(refs['originals'])))
            if result!=refs['scope']: raise ValueError('replay is not the registered release')
        else:
            report=reader.json(refs['scope'])
            if args.step=='verify':
                for child in report['outputs'].values(): reader.file(child)
                result=dict(route=report['scope']['route'],actual_abc=report['actual_abc'],impact=report['impact'])
            else:
                if not all((args.security,args.period,args.at)): parser.error('field needs --security, --period and --at')
                t=datetime.fromisoformat(args.at)
                if t.tzinfo is None: parser.error('--at requires a timezone')
                day=t.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
                facts=[f for f in reader.json(report['outputs']['field_sources'])
                       if (f['security_id'],f['period'])==(args.security,args.period)]
                import duckdb
                with duckdb.connect() as con:
                    native=con.execute("""SELECT day::VARCHAR AS supplier_day,native_value,supplier_flags,
                        supplier_versions,retrieved_at::VARCHAR AS retrieved_at,field_guard FROM read_parquet(?)
                        WHERE security_id=? AND report_period=? AND day<?::DATE ORDER BY day""",
                        [str(reader.file(report['outputs']['supplier_versions'])),args.security,args.period,day])
                    names=[d[0] for d in native.description]
                    versions=[dict(zip(names,row)) for row in native.fetchall()]
                result=dict(official_close=close_asof(facts,day),visible_source_facts=[f for f in facts if f['day']<day],
                            supplier_history=versions,supplier_column_origin='unconfirmed',
                            time_evidence='historical reconstruction',usage='source diagnostics only')
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
