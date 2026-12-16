"""Run or replay the versioned complete eight-factor evidence campaign."""
import argparse
import json
import _bootstrap
from quant_core.infra.cli import parse_command

from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.ml_complete_queue import plan,read,RELEASE
from quant_core.ml_complete_market import market
from quant_core.ml_complete_index import directory
from quant_core.ml_complete_directory_review import review_directory
from quant_core.ml_complete_offers import supplement_directory
from quant_core.ml_complete_directory_close import close_directory
from quant_core.ml_complete_evidence import evidence
from quant_core.ml_complete_filings import filings
from quant_core.ml_complete_panel import build
from quant_core.ml_complete_quality import quality
from quant_core.ml_complete_verify import verify,export
from quant_core.ml_complete_release import finish

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['plan','market','directory','review-directory','offers','close-directory','local','evidence','warm-filings','filings','cached-columns','supplement-filings','local-panel','build','quality','local-verify','local-export','verify','export','report','finish'])
    parser.add_argument('--wait-for-originals',action='store_true',help='等待正在运行的首次原件核查结束后继续发布')
    args=parse_command(parser, read_only=('report', 'local-verify', 'verify'), action='command')
    if args.wait_for_originals and args.command!='finish':
        parser.error('--wait-for-originals 只适用于 finish')
    if args.command=='report':
        from quant_core.legacy_campaigns.ml_complete_report import render_from_files
        pins=read(RELEASE)
        if pins.get('published') is not True:
            parser.error('V9 正在核验，正式覆盖汇总尚未发布')
        docs=PROJECT_ROOT/'docs'
        summary_path=docs/'ml_complete_v9_summary.json'
        if read(summary_path)['panel']!=pins['panel']['sha256']:
            parser.error('覆盖汇总与正式发布面板哈希不同')
        print(render_from_files(summary_path,docs/'ml_complete_v9_monthly.csv'))
        raise SystemExit(0)
    if args.command=='finish':
        result=finish(load_settings(),wait=args.wait_for_originals)
    elif args.command=='plan':
        result=plan(load_settings())
    elif args.command in ('local','evidence'):
        result=evidence(load_settings(),read(RELEASE),include_filings=args.command=='evidence')
    elif args.command in ('warm-filings','filings','cached-columns','supplement-filings'):
        result=filings(load_settings(),read(RELEASE),partial=args.command=='warm-filings',
            supplement=args.command in ('supplement-filings','cached-columns'),cache_only=args.command=='cached-columns')
    elif args.command in ('local-panel','build'):
        result=build(load_settings(),read(RELEASE),local=args.command=='local-panel')
    elif args.command in ('local-verify','local-export','verify','export'):
        local=args.command.startswith('local-')
        summary,rows,examples=verify(load_settings(),read(RELEASE),local=local)
        if args.command.endswith('export'):
            export(summary,rows,local=local)
        result=dict(stage=summary['stage'],panel=summary['panel'],coverage=summary['coverage'],
                    thresholds=summary['thresholds'],examples=examples)
    else:
        result={'market':market,'directory':directory,'review-directory':review_directory,'offers':supplement_directory,
                'close-directory':close_directory,'quality':quality}[args.command](load_settings(),read(RELEASE))
    print(json.dumps(result,ensure_ascii=False))
