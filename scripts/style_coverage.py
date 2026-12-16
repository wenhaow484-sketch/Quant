"""冻结的八项覆盖核验与只读查询。"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))

from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.style_coverage_filings import extract
from quant_core.style_coverage_market import build_events
from quant_core.style_coverage_panel import build_panel
from quant_core.style_coverage_priority import priorities
from quant_core.style_coverage_results import build_results
from quant_core.style_coverage_sources import RELEASE,create_sources,read
from quant_core.style_coverage_states import build_states
from quant_core.legacy_campaigns.style_coverage_verify import verify
from quant_core.style_cap_panel import PINS
from quant_core.style_review import StyleReview


def export_aggregates(v,pins,directory):
    import duckdb
    directory.mkdir(exist_ok=True,parents=True)
    coverage=v.r.json(pins['coverage'])['outputs']
    with duckdb.connect() as con:
        def frame(ref):
            return con.read_parquet(str(v.r.file(ref))).df()
        monthly=frame(coverage['monthly']).sort_values(['month','pool','factor'])
        archive={}
        for name,columns in [('summary',['pool','factor']),('missing',['pool','factor','reason']),('flags',['pool'])]:
            data=frame(coverage[name]).sort_values(columns)
            archive[name]=json.loads(data.to_json(orient='records',force_ascii=False,double_precision=12))
        due=frame(v.r.json(pins['priorities'])['outputs']['totals']).sort_values('pool')
        archive['potential']=json.loads(due.to_json(orient='records',force_ascii=False,double_precision=12))
        components=frame(v.r.json(pins['priorities'])['outputs']['component_gaps'])
        archive['component_gaps']=json.loads(components.to_json(orient='records',force_ascii=False))
    archive['sources']={key:pins[key]['sha256'] for key in ('panel','coverage','priorities')}
    csv=monthly.to_csv(index=False,lineterminator='\n',float_format='%.12g')
    body=json.dumps(archive,ensure_ascii=False,indent=2,allow_nan=False)+'\n'
    for name,content in [('style_coverage_v3_monthly.csv',csv),('style_coverage_v3_summary.json',body)]:
        target=directory/name
        if target.exists() and target.read_bytes()!=content.encode('utf8'):
            raise ValueError('output already exists with different contents: '+name)
        if not target.exists():
            with target.open('x',encoding='utf8',newline='\n') as handle:
                handle.write(content)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['filings','sources','events','states','panel','coverage','priorities','verify','export','summary','monthly','missing','flags','examples','totals','earnings_packages','market_windows','review_controls'])
    parser.add_argument('--pool',choices=['all','price_volume'],default='price_volume')
    parser.add_argument('--month')
    parser.add_argument('--output-dir',type=Path)
    args=parse_command(parser, read_only=('summary', 'monthly', 'missing', 'flags', 'examples', 'totals', 'earnings_packages', 'market_windows', 'review_controls'))
    s=load_settings()
    v=StyleReview(s)
    if args.action=='filings':
        print(extract(s))
        return
    pins=read(RELEASE)
    if args.action=='export':
        if args.output_dir is None:
            parser.error('export requires --output-dir')
        export_aggregates(v,pins,args.output_dir)
        return
    actions={'sources':lambda:create_sources(s,pins['filings']),'events':lambda:build_events(s,v,read(PINS)),
             'states':lambda:build_states(s,v,pins['sources']),'panel':lambda:build_panel(s,pins['sources'],pins['states'],pins['events']),
             'coverage':lambda:build_results(s,pins['panel']),'priorities':lambda:priorities(s,pins['panel']),
             'verify':lambda:verify(s,pins)}
    if args.action in actions:
        print(json.dumps(actions[args.action](),ensure_ascii=False,indent=2))
        return
    import duckdb
    priority=args.action in ('totals','earnings_packages','market_windows','review_controls')
    ref=v.r.json(pins['priorities' if priority else 'coverage'])['outputs'][args.action]
    with duckdb.connect() as con:
        con.read_parquet(str(v.r.file(ref))).create_view('published')
        where=[];params=[]
        if args.action not in ('examples','earnings_packages','market_windows','review_controls'):
            where.append('pool=?');params.append(args.pool)
        if args.month and args.action=='monthly':
            where.append('month=?');params.append(args.month)
        sql='SELECT * FROM published'+(' WHERE '+' AND '.join(where) if where else '')
        if args.action=='examples':
            sql+=' ORDER BY trade_date,stock_code LIMIT 32'
        if args.action in ('earnings_packages','market_windows'):
            sql+=' ORDER BY eligible DESC,security_id LIMIT 25'
        if args.action=='review_controls':
            sql+=' ORDER BY trade_date,stock_code LIMIT 40'
        print(con.execute(sql,params).df().to_string(index=False))


if __name__=='__main__':
    main()
