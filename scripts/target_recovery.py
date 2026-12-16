"""Rebuild or check the fixed three-cohort historical data supplement."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.target_recovery_queue import publish_queue


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('queue','filings','offers','annexes','profit','book','revenue','endpoints','build','verify','export'))
    args = parse_command(parser, read_only=('verify',), action='stage')
    settings = load_settings()
    if args.stage == 'filings':
        from quant_core.target_recovery_acquisition import publish_acquisition
        return publish_acquisition(settings)
    if args.stage == 'offers':
        from quant_core.target_recovery_offers import publish_offers
        return publish_offers(settings)
    if args.stage == 'annexes':
        from quant_core.target_recovery_reviewed_statements import publish_reviewed_statements
        return publish_reviewed_statements(settings)
    if args.stage in ('verify','export'):
        from quant_core.target_recovery_panel import verify, export
        return (verify if args.stage == 'verify' else export)(settings)
    queue = publish_queue(settings)
    if args.stage == 'queue':
        return queue
    if args.stage in ('profit','build'):
        from quant_core.target_recovery_profit import publish_profit
        profit = publish_profit(settings, queue)
        if args.stage == 'profit':
            return profit
    if args.stage in ('revenue','endpoints','build'):
        from quant_core.target_recovery_revenue import publish_revenue
        revenue = publish_revenue(settings, queue)
        if args.stage == 'revenue':
            return revenue
        from quant_core.target_recovery_endpoint_annex import publish_endpoint_annex
        revenue = publish_endpoint_annex(settings, revenue)
        if args.stage == 'endpoints':
            return revenue
    from quant_core.target_recovery_book import publish_book
    book = publish_book(settings, queue)
    if args.stage == 'book':
        return book
    from quant_core.target_recovery_panel import publish
    from quant_core.target_recovery_verify import quality_checks
    release = publish(settings, queue, {'profit':profit, 'revenue':revenue, 'book':book})
    release['quality'] = quality_checks(settings, release)
    return release


if __name__ == '__main__':
    print(json.dumps(main(), ensure_ascii=False, indent=2))
