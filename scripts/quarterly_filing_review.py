"""Freeze or verify quarterly filing samples against the registered local data release."""
import argparse

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.quarterly_filing_review import freeze, review


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('freeze', 'review'))
    parser.add_argument('period', help='YYYYqN')
    parser.add_argument('--frame', nargs=2, metavar=('PATH','SHA256'), help='Verify an existing frozen draw')
    args = parse_command(parser)
    if args.action=='freeze' and args.frame:
        parser.error('--frame applies to review')
    ref = dict(zip(('path','sha256'),args.frame)) if args.frame else None
    result = freeze(load_settings(), args.period) if args.action=='freeze' else review(load_settings(),args.period,ref)
    print(result, flush=True)
