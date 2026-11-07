"""Source-specific closing-balance and cumulative-flow reconstruction, with no model entry."""
from datetime import date
from decimal import Decimal, InvalidOperation

import pandas as pd

from .financial_factors import available_time


def blocked(*reasons):
    return dict(status='blocked', value=None, reasons=list(reasons))


def exact_amount(value):
    if value is None or value == '':
        return None
    try:
        x = Decimal(str(value))
        return x if x.is_finite() and x.as_tuple().exponent >= -4 else None
    except InvalidOperation:
        return None


def reconstruct(*, period, at, latest, first_day, changes, amount_basis, correction_dates=(),
                supplier_no_change=False):
    """Inputs must be a single identity/statement/subject/role from the same CSMAR release."""
    at = pd.Timestamp(at)
    if at.tzinfo is None:
        raise ValueError('decision timestamp requires timezone')
    if first_day is None:
        return blocked('missing_actual_first_disclosure')
    if first_day < period:
        return blocked('first_notice_before_report_period')
    if at < available_time(first_day):
        return blocked('before_first_disclosure')
    if amount_basis != 'comparable_closing_or_ytd':
        return blocked('unverified_statement_basis')
    final = exact_amount(latest)
    if final is None:
        return blocked('missing_final_value')
    if not changes:
        if correction_dates or not supplier_no_change:
            return blocked('revision_coverage_unknown')
        return dict(status='supplier_supported_no_reported_change', value=str(final),
                    public_day=first_day.isoformat(), available_from=available_time(first_day).isoformat(),
                    time_evidence='historical_reconstruction', source='csmar', reasons=[])
    if any(c.get('day') is None for c in changes):
        return blocked('missing_correction_date')
    ordered = sorted(changes, key=lambda c: c['day'])
    days = [c['day'] for c in ordered]
    if len(days) != len(set(days)) or days[0] <= first_day:
        return blocked('same_day_or_unordered_versions')
    if set(correction_dates) - set(days):
        return blocked('unlinked_correction_date')
    previous = exact_amount(ordered[0]['before'])
    if previous is None:
        return blocked('unknown_original_amount')
    value, public_day = previous, first_day
    for change in ordered:
        if not change['compatible']:
            return blocked('unverified_event_scope_or_relation')
        before, after = exact_amount(change['before']), exact_amount(change['after'])
        if before != previous or after is None:
            return blocked('unclosed_amount_chain')
        if available_time(change['day']) <= at and before != after:
            value, public_day = after, change['day']
        previous = after
    if previous != final:
        return blocked('final_value_disagrees')
    return dict(status='supplier_supported_reconstruction', value=str(value), source='csmar',
                public_day=public_day.isoformat(), available_from=available_time(public_day).isoformat(),
                time_evidence='historical_reconstruction', reasons=[])


def parse_day(value):
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None
