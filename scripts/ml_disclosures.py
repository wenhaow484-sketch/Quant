"""Batch disclosure and monetary-component recovery on the frozen V7 sample."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.ml_disclosure_queue import plan, RELEASE
from quant_core.csmar_financial import read
from quant_core.ml_disclosure_directory import collect
from quant_core.ml_disclosure_evidence import evidence
from quant_core.ml_disclosure_filings import collect_filings, extract
from quant_core.ml_disclosure_panel import build
from quant_core.ml_disclosure_verify import verify,export
from quant_core.ml_disclosure_spotcheck import audit_ipo
from quant_core.ml_disclosure_quality import quality

if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['plan','directory','supplier-review','evidence','filings','extract','build','verify','export','audit-ipo','quality'])
    args=parse_command(parser, read_only=('verify',), action='command')
    if args.command in ('verify','export'):
        summary,rows=verify(load_settings(),read(RELEASE))
        if args.command=='export':
            export(summary,rows)
        result=[x for x in summary['coverage'] if x['pool']=='price_volume' and x['factor'] in ('ep','parent_roe_ttm','roa_ttm','all_eight')]
    elif args.command=='supplier-review':
        pins=read(RELEASE)
        inputs={k:pins[k] for k in ('plan','directory')}
        # The first-pass audit dictated which unresolved originals we consulted.
        # Replay its input version, even after adding the successful directory retry and PDFs.
        if 'supplier_review' in pins:
            from quant_core.infra.publication import PublicationReader
            inputs=PublicationReader(load_settings()).json(pins['supplier_review'])['dependencies']
        result=evidence(load_settings(),inputs)
    else:
        result=plan(load_settings()) if args.command=='plan' else {'directory':collect,'evidence':evidence,
            'filings':collect_filings,'extract':extract,'build':build,'audit-ipo':audit_ipo,'quality':quality}[args.command](load_settings(),read(RELEASE))
    print(json.dumps(result,ensure_ascii=False))
