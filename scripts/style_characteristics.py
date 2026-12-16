"""生成、验证或只读查询冻结的 7+1 财务与规模特征。"""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.style_finance import build_finance
from quant_core.style_market import audit
from quant_core.style_panel import build
from quant_core.style_review import StyleReview, catalogue, query_term


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='command',required=True)
    for name in ('catalogue','finance','panel','diagnose','accounts','verify','status'):
        sub.add_parser(name)
    market=sub.add_parser('audit')
    market.add_argument('--public-documents',required=True)
    market.add_argument('--ifind-receipts',required=True)
    quality=sub.add_parser('quality')
    quality.add_argument('--public-documents',required=True)
    quality.add_argument('--ifind-receipts',required=True)
    summary=sub.add_parser('summary')
    summary.add_argument('--output',required=True)
    coverage=sub.add_parser('coverage')
    coverage.add_argument('--by',choices=('all','month','year','stage','april','kind','share_class'),default='all')
    coverage.add_argument('--pool',choices=('all','price_volume'),default='all')
    for name in ('card','components','term'):
        q=sub.add_parser(name)
        q.add_argument('stock')
        q.add_argument('day')
        if name=='term':
            q.add_argument('term')
            q.add_argument('period')
    args=parse_command(parser, read_only=('term', 'card', 'components', 'coverage', 'verify', 'status'), action='command')
    s=load_settings()
    if args.command=='catalogue':
        print(catalogue().to_string(index=False))
        return
    if args.command=='finance':
        result=build_finance(s)
    elif args.command=='audit':
        result=audit(s,args.public_documents,args.ifind_receipts)
    elif args.command=='panel':
        result=build(s)
    elif args.command=='quality':
        from quant_core.style_quality import validate
        result=validate(s,args.public_documents,args.ifind_receipts)
    elif args.command=='summary':
        from quant_core.style_summary import export
        result=export(s,args.output)
    elif args.command=='diagnose':
        from quant_core.style_diagnostics import diagnose
        result=diagnose(s)
    elif args.command=='accounts':
        from quant_core.style_accounts import compare
        result=compare(s)
    elif args.command=='term':
        result=query_term(s,args.stock,args.term,args.period,args.day)
    else:
        review=StyleReview(s)
        if args.command=='verify':
            for m in review.panel['months']:
                for ref in review.month(m).values():
                    review.r.file(ref)
            for name in ('finance','market','accounts','diagnostics','quality'):
                ptr=review.r.json(review.pins[name])
                for ref in ptr.get('outputs',{}).values():
                    review.r.file(ref)
                for shard in ptr.get('shards',[]):
                    for ref in review.r.json(shard)['outputs'].values():
                        review.r.file(ref)
            diagnostic=review.r.json(review.pins['diagnostics'])
            for ref in review.r.json(diagnostic['outputs']['parts'])['months'].values():
                for output in review.r.json(ref)['outputs'].values():
                    review.r.file(output)
            result=review.panel['statistics']
        elif args.command=='status':
            result=json.loads(review.output('accounts','status').read_bytes())['groups']
        elif args.command=='coverage':
            print(review.coverage(args.by,args.pool).to_string(index=False))
            return
        elif args.command=='components':
            print(review.components(args.stock,args.day).to_string(index=False))
            return
        else:
            card=review.card(args.stock,args.day)
            if card is None:
                print('该代码日期没有冻结候选。')
                return
            raw,values=card
            print(values.to_string(index=False))
            result={k:v for k,v in raw.items() if k in ('report_period','report_age_days','plain_close','price_day',
                    'share_verified_for','share_class','shares_retrieved_at','parent_profit_ttm','parent_equity',
                    'previous_parent_equity','consolidated_profit_ytd','ocf_ytd','m_a','m_q','book_common','profit_common')}
    print(json.dumps(result,default=str,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
