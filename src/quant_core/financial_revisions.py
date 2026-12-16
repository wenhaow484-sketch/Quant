"""只读比较独立财报快照，区分新披露、历史补录和供方不再返回的版本。"""

import duckdb

from .financial_warehouse import read_core
from .infra.artifacts import file_reference


def version_changes(previous_parts, current_parts, previous_cutoff):
    # 对来源代码计数，以保留代码变更前后的原始返回。已消失的版本仍能从旧快照读取。
    with duckdb.connect(config={'threads': 2}) as con:
        rows = con.execute(
            """
            WITH combined AS (
                SELECT stock_code, report_period, announced_on, version_id, count(*) AS old_n, 0 AS new_n
                FROM read_parquet(?) GROUP BY ALL
                UNION ALL
                SELECT stock_code, report_period, announced_on, version_id, 0 AS old_n, count(*) AS new_n
                FROM read_parquet(?) GROUP BY ALL
            ), versions AS (
                SELECT stock_code, report_period, announced_on, version_id, sum(old_n) AS previous_rows,
                       sum(new_n) AS current_rows FROM combined GROUP BY ALL
            ), context AS (
                SELECT *, max(previous_rows) OVER (PARTITION BY stock_code, report_period, announced_on) AS day_seen,
                       max(previous_rows) OVER (PARTITION BY stock_code, report_period) AS period_seen FROM versions
            ), classified AS (
                SELECT *, CASE WHEN current_rows = 0 THEN 'previous_version_not_returned'
                       WHEN previous_rows > 0 AND previous_rows <> current_rows THEN 'multiplicity_changed'
                       WHEN previous_rows > 0 THEN 'unchanged'
                       WHEN day_seen > 0 THEN 'new_version_at_existing_disclosure'
                       WHEN announced_on::DATE <= ?::DATE THEN 'late_historical_disclosure'
                       WHEN period_seen > 0 THEN 'new_disclosure_for_existing_period'
                       ELSE 'new_report_period' END AS status FROM context
            )
            SELECT status, count(*) AS versions, sum(previous_rows), sum(current_rows)
            FROM classified GROUP BY status ORDER BY status
        """,
            [previous_parts, current_parts, previous_cutoff],
        ).fetchall()
    return {
        status: dict(versions=count, previous_rows=old_n, current_rows=new_n)
        for status, count, old_n, new_n in rows
    }


def compare_snapshots(settings, previous_path, current_path):
    old, previous_parts, _, _ = read_core(settings, previous_path)
    new, current_parts, _, _ = read_core(settings, current_path)
    if old['inputs'] != new['inputs'] or old['first'] != new['first'] or old['cutoff'] > new['cutoff']:
        raise ValueError('增量比较需要相同的冻结证券池、前史起点和顺序正确的截止日')
    for module in ('financial_fields.py', 'financial_warehouse.py'):
        if old['dependencies']['implementation'][module] != new['dependencies']['implementation'][module]:
            raise ValueError('字段投影或财报版本构造规则不一致，需单独核查迁移')
    return dict(
        previous=file_reference(settings, previous_path),
        current=file_reference(settings, current_path),
        previous_cutoff=old['cutoff'],
        current_cutoff=new['cutoff'],
        changes=version_changes(previous_parts, current_parts, old['cutoff']),
    )
