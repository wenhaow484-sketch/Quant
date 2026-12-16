"""补齐已登记行情公式在指定冻结版中的缺失月份。"""
import argparse

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.market_formula_store import sync_formulas


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market-path', help='warehouse 内已发布的行情清单相对路径')
    parser.add_argument('--market-sha256', help='行情清单 SHA-256')
    parser.add_argument('--key', help='仅计算指定公式')
    args = parse_command(parser)
    if bool(args.market_path) != bool(args.market_sha256):
        parser.error('须同时提供行情清单路径和 SHA-256')
    settings = load_settings()
    if args.market_path:
        reference = {'path': args.market_path, 'sha256': args.market_sha256}
    else:
        from quant_core.market_factor_store import current_market
        reference, _ = current_market(settings)
        if reference is None:
            parser.error('尚无已发布的行情版本')
    jobs = sync_formulas(settings, reference, key=args.key)
    print(f'已检查 {len(jobs)} 个登记公式')


if __name__ == '__main__':
    main()
