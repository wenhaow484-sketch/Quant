"""Read-only, same-key V8/V9 coverage changes with overlapping groups counted once."""

import re

from .ml_coverage_panel import GROUPS
from .ml_finance_panel import FEATURE_NAMES


def coverage_rows(con, *, before='b', after='a'):
    """Summarize aligned feature views, retaining genuine zero and negative values.

    The caller verifies unique, matching ``file_row_number`` keys beforehand.
    Pool membership must stay fixed. ``unchanged`` counts rows valid in both
    versions with exactly equal group values; ``corrected`` counts valid rows
    with at least one changed group value. Rows invalid in both belong to neither.
    Thus before = exited + corrected + unchanged, and after = added + corrected
    + unchanged. ``unresolved`` is a deduplicated missing-row count, not a claim
    that those rows can be recovered. Reason-specific upper bounds need the
    separate, deduplicated gap ledger and cannot be inferred from feature values.
    """
    for name in (before, after):
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
            raise ValueError('Coverage inputs must be simple SQL view names')
    source = f'"{before}" b JOIN "{after}" a USING(file_row_number)'
    if con.execute('SELECT count(*) FROM ' + source +
                   ' WHERE b.price_volume_valid IS DISTINCT FROM a.price_volume_valid').fetchone()[0]:
        raise ValueError('Coverage comparison requires the same price-volume pool')
    expressions = []
    for members in GROUPS.values():
        valid = {alias: ' AND '.join(
            f'coalesce(isfinite({alias}.{FEATURE_NAMES[key]}),false)' for key in members)
            for alias in ('b', 'a')}
        both = f'({valid["b"]}) AND ({valid["a"]})'
        changed = ' OR '.join(f'a.{FEATURE_NAMES[key]} IS DISTINCT FROM b.{FEATURE_NAMES[key]}'
                              for key in members)
        conditions = (valid['b'], valid['a'],
                      f'({valid["a"]}) AND NOT ({valid["b"]})',
                      f'({valid["b"]}) AND NOT ({valid["a"]})',
                      f'{both} AND ({changed})', f'{both} AND NOT ({changed})')
        expressions.extend('count_if(' + condition + ')' for condition in conditions)
    result = []
    for pool, predicate in (('all', 'true'), ('price_volume', 'a.price_volume_valid')):
        counts = con.execute('SELECT count(*),' + ','.join(expressions) +
                             ' FROM ' + source + ' WHERE ' + predicate).fetchone()
        denominator = int(counts[0])
        for i, factor in enumerate(GROUPS):
            values = [int(value or 0) for value in counts[1 + 6 * i:7 + 6 * i]]
            row = dict(zip(('before', 'after', 'added', 'exited', 'corrected', 'unchanged'), values))
            row.update(pool=pool, factor=factor, denominator=denominator,
                       net=row['added'] - row['exited'], unresolved=denominator - row['after'],
                       to_95=max(0, (95 * denominator + 99) // 100 - row['after']),
                       to_99=max(0, (99 * denominator + 99) // 100 - row['after']))
            result.append(row)
    return result
