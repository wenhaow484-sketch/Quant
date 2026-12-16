"""Enroll and capture a dated live three-momentum research signal."""
import argparse
import json
from pathlib import Path
from traceback import extract_tb
import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.forward_campaign import (campaign_status,close_available,collect_day,enroll,publish_status,registered)
from quant_core.prediction_archive import actual_now,aware
from quant_core.infra.publication import PublicationReader


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['enroll','status','preflight','run-due','evaluate-due'])
    args=parse_command(parser, read_only=('status',))
    settings=load_settings()
    if args.action=='enroll':
        result=enroll(settings)
    elif args.action=='status':
        result=campaign_status(settings)
    elif args.action=='preflight':
        _,_,days=registered(settings,PublicationReader(settings))
        now=aware(actual_now())
        signal=next(d for d in reversed(days) if close_available(d)<=now)
        result=collect_day(settings,signal.date().isoformat(),preflight=True)
    elif args.action=='evaluate-due':
        from quant_core.forward_evaluation import evaluate_due
        result=evaluate_due(settings)
    else:
        status=campaign_status(settings)
        now=aware(actual_now()).tz_convert('Asia/Shanghai')
        captures=[]
        failures=[]
        for r in status['sessions']:
            if r['status']=='due' or (r['status']=='missing' and r['decision']==now.date().isoformat()):
                try:
                    captures.append(collect_day(settings,r['signal']))
                except Exception as error:
                    failures.append(error)
        from quant_core.forward_evaluation import evaluate_due
        try:
            result=dict(captures=captures,evaluations=evaluate_due(settings))
        finally:
            publish_status(settings)
        if failures:
            raise failures[0]
    if args.action in ('enroll','preflight','evaluate-due'):
        publish_status(settings)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    try:
        main()
    except Exception as error:
        reason=getattr(error,'category',None) or type(error).__name__
        if isinstance(error,ValueError) and str(error).isascii() and str(error).replace('_','').isalnum():
            reason=str(error)
        origin=extract_tb(error.__traceback__)[-1]
        print(f'前瞻任务未完成 · {reason} · {Path(origin.filename).name} {origin.name} {origin.lineno}',flush=True)
        raise SystemExit(1)
