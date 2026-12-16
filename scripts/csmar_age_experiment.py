"""显式执行或只读查看四项指标年龄实验。"""
import argparse
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.csmar_age_panel import registration,build


def main():
    p=argparse.ArgumentParser(description=__doc__)
    commands=p.add_subparsers(dest='command',required=True)
    for name in ('register','build','accept','run','compare','verify'):
        commands.add_parser(name)
    report=commands.add_parser('report')
    from quant_core.csmar_age_read import TABLES
    report.add_argument('--table',choices=sorted(TABLES),required=True)
    report.add_argument('--pool',choices=['all_frozen','price_volume_valid'],default='all_frozen')
    args=parse_command(p, read_only=('report', 'verify'), action='command')
    settings=load_settings()
    if args.command=='register':
        result=registration(settings,create=True)[0]
    elif args.command=='build':
        result=build(settings)
    elif args.command=='accept':
        from quant_core.csmar_age_quality import accept
        result=accept(settings)
    elif args.command=='run':
        from quant_core.csmar_age_models import run
        from quant_core.infra.resources import peak_working_set
        result=run(settings,peak_memory=peak_working_set)
    elif args.command=='report':
        from quant_core.csmar_age_read import summary
        digest,frame=summary(settings,args.table,pool=args.pool)
        result=digest+'\n'+frame.to_string(index=False)
    else:
        from quant_core.csmar_age_results import review
        result=review(settings,args)
    print(result,flush=True)


if __name__=='__main__':
    main()
