"""显式的首批 CSMAR 面板生成、诊断和只读验收入口。"""
import argparse
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.csmar_indicator_history import build


def report(settings,args):
    import duckdb
    from quant_core.csmar_financial import read
    from quant_core.csmar_indicator_study import RELEASE
    from quant_core.replay_inputs import FrozenReader
    reader=FrozenReader(settings)
    refs=read(RELEASE)
    quality=reader.json(refs['quality'])
    diag=reader.json(refs['diagnostic'])
    if quality['dependencies']['panel']!=refs['panel'] or diag['dependencies']['quality']!=refs['quality']:
        raise ValueError('报告与发布清单不一致')
    source=diag if args.table in ('summary','strata_summary','price_volume_summary') else quality
    with duckdb.connect() as con:
        table=con.read_parquet(str(reader.file(source['outputs'][args.table])))
        clauses,values=[],[]
        for key,val in [('stage',args.stage),('month',args.month),('year',args.year)]:
            if key in table.columns:
                clauses.append(key+'=?')
                values.append(val)
        table.create_view('published')
        where=' WHERE '+' AND '.join(clauses) if clauses else ''
        print(con.execute('SELECT * FROM published'+where+' ORDER BY ALL',values).df().to_string(index=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command',required=True)
    for name in ('pilot','build','quality','diagnose','verify'):
        commands.add_parser(name)
    query = commands.add_parser('read')
    query.add_argument('--month',required=True)
    query.add_argument('--security',required=True)
    query.add_argument('--indicator',required=True)
    show=commands.add_parser('report',help='只读显示已发布的聚合表')
    show.add_argument('--table',choices=['coverage','coverage_rates','reasons','redundancy','summary',
                                        'strata_summary','price_volume_summary'],required=True)
    show.add_argument('--stage',default='diagnostic',choices=['train','validation','diagnostic','outside','all_evaluated'])
    show.add_argument('--month',default='all')
    show.add_argument('--year',default='all')
    args = parse_command(parser, read_only=('verify', 'read', 'report'), action='command')
    settings = load_settings()
    if args.command in ('pilot','build'):
        print(build(settings,pilot=args.command=='pilot'),flush=True)
    elif args.command=='report':
        report(settings,args)
    else:
        from quant_core.csmar_indicator_study import run
        print(run(settings,args),flush=True)


if __name__=='__main__':
    main()
