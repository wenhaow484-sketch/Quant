"""Publish the union of completed monthly evidence against one immutable history checkpoint."""
from .bulk_month import fingerprint
from .lake import sha256
from .market_month import file_reference, immutable_report
from .published_experiments import PublicationReader


def publish_available(settings,history):
    reader=PublicationReader(settings)
    checkpoint=reader.json(history)
    if checkpoint['kind']!='early_history_progress_v1':
        raise ValueError('unrecognized_early_history_release')
    # 只接受本历史计划、同一行情 Core 和相同方法版本的结果。未完成月份维持缺口。
    from . import early_financial_archive, early_financial_inputs
    code=dict(protocol=sha256(early_financial_inputs.__file__),archive_protocol=sha256(early_financial_archive.__file__))
    eligible={m:info['core_reference'] for m,info in checkpoint['months'].items()
              if '2012-01'<=m<='2020-12' and info['state'] in ('COMPLETED','REUSED')}
    records={}
    for path in (settings.reports/'early_financial_inputs_v2').glob('*/manifest.json'):
        ref=file_reference(settings,path)
        row=reader.json(ref)
        deps=row['dependencies']
        month=row['period']
        if (row['kind']!='early_financial_inputs_v2' or row['research_ready'] is not False or month not in eligible
            or any(deps.get(k)!=v for k,v in code.items()) or path.parent.name!=fingerprint(deps)
            or deps['core']!=eligible[month]['manifest'] or deps['quality']!=eligible[month]['quality']):
            continue
        if month in records:
            raise ValueError('multiple_early_financial_publications_for_month')
        for source in row['outputs'].values():
            reader.file(source)
        records[month]=dict(manifest=ref,days=row['days'],securities=row['securities'],summary=row['summary'])
    stages={}
    for year in (2018,2015,2012):
        expected=[f'{y}-{m:02d}' for y in range(year,year+3) for m in range(1,13)]
        stages[str(year)]=dict(expected=36,completed=[m for m in expected if m in records],
            waiting_finance=[m for m in expected if m in eligible and m not in records],
            waiting_core=[m for m in expected if m not in eligible])
    report=dict(kind='early_financial_coverage_release_v2',history=history,history_id=checkpoint['history_id'],
                history_plan_fingerprint=checkpoint['plan_fingerprint'],implementation=code,
                months=dict(sorted(records.items())),stages=stages,research_ready=False)
    return file_reference(settings,immutable_report(settings,'early_financial_release',report))
