"""Publish the same-pool style diagnosis or collect its dated industry evidence."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.selection_industry import collect_industry


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('industry','size-control','publish','verify'))
    args = parse_command(parser, read_only=('verify',))
    settings = load_settings()
    if args.action == 'industry':
        result = collect_industry(settings)
    elif args.action == 'size-control':
        from quant_core.selection_size_control import run_control
        result = run_control(settings)
    elif args.action == 'publish':
        from quant_core.selection_style import publish
        result = publish(settings)
    else:
        from quant_core.selection_style import verify
        result = verify(settings)
    print(json.dumps(result, ensure_ascii=False), flush=True)
