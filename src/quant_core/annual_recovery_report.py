"""Export only aggregate annual recovery results to the repository."""
from .annual_recovery_queue import RELEASE
from .config import PROJECT_ROOT
from .ml_complete_queue import read
from .published_experiments import PublicationReader


NAMES={'size':'规模 Size','bp':'账面市值比 BP','ep':'归母 EP','parent_roe_ttm':'归母 ROE','revenue_yoy':'营收同比',
       'leverage':'资产负债率','cash_profit':'经营现金流／利润绝对值','roa_ttm':'合并 ROA','all_eight':'八项同时有效'}


def coverage_table(summary):
    lookup={(r['pool'],r['factor']):r for r in summary['coverage']}
    lines=['| 指标 | 合格池补前 | 补后 | 新增 | 补后覆盖率 | 全部候选补前 | 补后 | 新增 | 补后覆盖率 |',
           '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for k,label in NAMES.items():
        cells=[label]
        for pool in ('price_volume','all'):
            r=lookup[pool,k]
            cells.extend([f"{r['before']:,}",f"{r['after']:,}",f"{r['added']:,}",f"{100*r['after']/r['denominator']:.3f}%"])
        lines.append('| '+' | '.join(cells)+' |')
    return '\n'.join(lines)


def export(settings):
    r=PublicationReader(settings)
    refs=read(RELEASE)
    manifest=r.json(refs['quality'])
    if refs['panel']!=manifest['dependencies']['panel']:
        raise ValueError('Coverage belongs to another panel')
    summary=r.json(manifest['outputs']['summary'])
    for key,filename in [('summary','annual_recovery_summary.json'),('monthly','annual_recovery_monthly.csv')]:
        source=r.file(manifest['outputs'][key])
        (PROJECT_ROOT/'docs'/filename).write_bytes(source.read_bytes())
    return coverage_table(summary)
