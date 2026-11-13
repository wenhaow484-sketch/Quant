"""Independent print-unit spot checks for IPO document anchors, outside the V8 projection."""
from collections import Counter
from decimal import Decimal
from pathlib import Path
import re

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_disclosure import compact
from .financial_filing_campaign import pdf_bytes
from .lake import json_new, sha256, utc_now
from .market_month import file_reference
from .ml_disclosure_queue import NAME,bind_ref
from .published_experiments import PublicationReader

LABELS={'profit':r'净利润(?:（净亏损|\(净亏损|\s|$)','assets':'资产总计',
        'parent_equity':'归属于母公司(?:所有者|股东).*?权益合计',
        'parent_profit':'归属于母公司(?:所有者|股东)的净利润'}


def audit_ipo(settings,pins):
    import fitz
    r=PublicationReader(settings)
    deps=dict(evidence=pins['evidence'],panel=pins['panel'],engine=sha256(Path(__file__)),sample='first-distinct-issuer-pub-period-v1')
    root=settings.reports/NAME/'ipo_audit'/fingerprint(deps)
    def produce(out):
        metrics=Counter(); report=[]
        with duckdb.connect() as c:
            bind_ref(c,r,'proof',r.json(pins['evidence'])['outputs']['proofs'])
            paths=[str(r.file(r.json(m)['outputs']['component_use'])) for m in r.json(pins['panel'])['months'].values()]
            c.read_parquet(paths).create_view('applied')
            trials=c.sql("""WITH use_keys AS (SELECT DISTINCT security_id,part,pub FROM applied WHERE route='ipo_dated_package'),
                docs AS (SELECT p.security_id,p.part,p.pub,split_part(min(witness),'|',1) url
                FROM proof p JOIN use_keys USING(security_id,part,pub) WHERE p.route='ipo_dated_package'
                AND month(p.part)=12 GROUP BY 1,2,3 HAVING count(DISTINCT term)=4)
                SELECT * FROM docs QUALIFY row_number() OVER(PARTITION BY security_id ORDER BY pub,part)=1
                ORDER BY md5(security_id||part::VARCHAR||pub::VARCHAR) LIMIT 4""").fetchall()
            for sid,part,pub,url in trials:
                amounts=c.execute("""SELECT term,amt FROM proof WHERE (security_id,part,pub)=(?,?,?) AND route='ipo_dated_package'""",
                                     [sid,part,pub]).fetchall()
                data,_=pdf_bytes(url,metrics,root)
                path=out/(sid+'.pdf')
                path.write_bytes(data)
                if sha256(path)!=file_reference(settings,path)['sha256']:
                    raise ValueError('IPO original file changed')
                checks=[]
                with fitz.open(path) as pdf:
                    text=[p.get_text(sort=True).splitlines() for p in pdf]
                for term,amt in amounts:
                    matched=[]
                    for pg,lines in enumerate(text,1):
                        page=compact(''.join(lines))
                        if str(part.year) not in page or not re.search('单位[:：]?(?:人民币)?(?:万元|元)',page):
                            continue
                        for i,line in enumerate(lines):
                            if not re.search(LABELS[term],compact(line)+' '):
                                continue
                            body=' '.join(lines[i:i+2])
                            for scale,unit in [(1,'元'),(10000,'万元')]:
                                if not re.search('单位[:：]?(?:人民币)?'+unit,page):
                                    continue
                                value=Decimal(amt)/scale
                                if any(abs(Decimal(x.replace(',',''))-value)<=Decimal('.005')
                                       for x in re.findall(r'(?<![0-9.,])-?\d[\d,]*\.\d{2}(?![0-9])',body)):
                                    matched.append(dict(page=pg,unit=unit,line=line.strip()[:220]))
                    checks.append(dict(term=term,amount=str(amt),hits=matched[:3],status='printed_label_and_amount' if matched else 'unresolved'))
                report.append(dict(security_id=sid,part=str(part),pub=str(pub),url=url,doc=file_reference(settings,path),
                                   received=utc_now(),checks=checks))
        path=out/'audit.json';json_new(path,dict(cases=report,usage='secondary_print_check_not_an_admission_route'))
        paths={'audit':path}
        paths.update({x['security_id']:out/(x['security_id']+'.pdf') for x in report})
        return paths,dict(cases=len(report),fields=sum(bool(f['hits']) for x in report for f in x['checks']),**metrics)
    checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
