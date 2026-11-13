"""Complete the filing queue after an originally missing main report acquires a date."""
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_filing_campaign import date_evidence
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_alias_targets import missing_alias_component_carriers
from .ml_complete_filings import process_pdf, quarter_end
from .ml_complete_queue import NAME, CONNECT, bind_ref, read
from .ml_coverage_filings import earlier_basis
from .ml_disclosure_evidence import public_rows
from .ml_disclosure_queue import V4
from .ml_finance_periods import classify
from .published_experiments import PublicationReader
from .style_panel import save


def document_links(bundles):
    """Keep the carrier period separate from the period of the requested historical amount."""
    items = {}
    links = {}
    for bundle in bundles:
        for target in bundle['targets']:
            for source in target['documents']:
                key = fingerprint([source['symbol'],source['announced_on'],source['url']])
                if (source['announced_on'] != target['pub'] or source['symbol'] != target['security_id']
                        or not date_evidence(source)):
                    raise ValueError('The additional filing must belong to this issuer and publication date')
                if quarter_end(source.get('quarter')) is not None and str(quarter_end(source['quarter'])) != target['part']:
                    raise ValueError('Different carrier report period')
                for f in target['fields']:
                    part = f.get('part') or target['part']
                    if not (target['pub'] < f['hi'] and f['lo'] <= f['hi']):
                        raise ValueError('The filing cannot answer any of the requested signals')
                    row = dict(id=key,stock_code=source['symbol'],report_period=f['report_period'],
                               kind=f.get('kind'),term=f['term'],part=part,lo=f['lo'],hi=f['hi'],
                               weight=f.get('eligible',f['days']),joint_weight=f.get('joint_weight',0))
                    identity=tuple(row[k] for k in ('id','stock_code','report_period','kind','term','part','lo','hi'))
                    if identity in links:
                        for k in ('weight','joint_weight'):
                            row[k]=max(row[k],links[identity][k])
                    links[identity]=row
                    items[key]=source
    return items,list(links.values())


def close_filings(settings,pins):
    from .ml_complete_new_clocks import missing_clock_component_carriers
    reader=PublicationReader(settings)
    first=reader.json(pins['filing_campaign'])
    original=first['outputs']
    modules=('ml_complete_filing_closure.py','ml_complete_alias_targets.py','ml_complete_new_clocks.py')
    deps=dict(campaign=pins['filing_campaign'],plan=pins['plan'],directory=pins['directory'],
              local=pins['local_panel'],code={n:sha256(Path(__file__).with_name(n)) for n in modules})
    folder=settings.reports/NAME/'complete_filings'/fingerprint(deps)
    def produce(out):
        bundle_files={}
        bundles=[]
        for name,find in [('identity',missing_alias_component_carriers),('new_clocks',missing_clock_component_carriers)]:
            sub=out/name
            sub.mkdir()
            ref=find(settings,pins,original['links'],sub)
            file=sub/ref['path']
            if sha256(file)!=ref['sha256']:
                raise ValueError('Additional filing list changed')
            bundle_files[name+'_targets']=file
            bundle=read(file)
            for key in ('local_panel','directory'):
                if bundle[key]!=pins[key]:raise ValueError('Additional filing list uses a different '+key)
            if bundle.get('baseline',pins['baseline'])!=pins['baseline'] or bundle['prior_links']!=original['links']:
                raise ValueError('Additional filing list uses a different panel or queue')
            daily=bundle.get('daily_audit')
            if daily:
                detail=sub/daily['path']
                if sha256(detail)!=daily['sha256']:raise ValueError('New-clock audit file changed')
                bundle_files[name+'_audit']=detail
            associations=bundle.get('association_links')
            if associations:
                path=sub/associations['path']
                if sha256(path)!=associations['sha256']:raise ValueError('Component-to-document links changed')
                bundle_files[name+'_links']=path
            bundles.append(bundle)
        items,links=document_links(bundles)
        with duckdb.connect(config=CONNECT) as con:
            for t in ('links','traces','cells'):
                bind_ref(con,reader,'initial_'+t,original[t])
            previous={v[0] for v in con.execute('SELECT id FROM initial_traces').fetchall()}
            extra={k:v for k,v in items.items() if k not in previous}
            print('Additional dated-component documents:',len(extra),'of',len(items),flush=True)
            # Seed quarterly currency only with verified, strictly earlier reports of the same issuer.
            priors=defaultdict(list)
            for sid,day,witness in earlier_basis(reader):priors[sid].append((day,witness))
            cache_deps={k:v for k,v in first['dependencies'].items() if k not in ('directory','prior_filings')}
            store=settings.raw/'official_filings'/NAME/'documents'
            campaign_cache=store/fingerprint(cache_deps)
            issuers={v['symbol'] for v in extra.values()}
            for sid,day,key in con.execute('SELECT sid,pub,id FROM initial_traces WHERE sid IN (SELECT unnest(?))',
                                            [sorted(issuers)]).fetchall() if issuers else ():
                receipt=read(campaign_cache/'receipts'/key[:2]/(key+'.json'))
                if receipt.get('explicit_basis'):
                    reader.file(receipt['document'])
                    priors[sid].append((str(day),receipt['document']['sha256']))
            cache=store/fingerprint(dict(stage=fingerprint(deps),parser=cache_deps))
            cache.mkdir(parents=True,exist_ok=True)
            groups=defaultdict(list)
            for key,item in extra.items():groups[item['symbol']].append((key,item))
            def check(entries):
                found=[]
                for key,item in sorted(entries,key=lambda kv:(kv[1]['announced_on'],kv[0])):
                    receipt=process_pdf(settings,reader,item,cache,priors,parser,True)
                    if receipt.get('explicit_basis'):
                        priors[item['symbol']].append((receipt['pub'],receipt['document']['sha256']))
                    found.append((key,receipt))
                return found
            rows=[];traces=[];meter=Counter()
            with ProcessPoolExecutor(max_workers=5) as parser,ThreadPoolExecutor(max_workers=6) as workers:
                for group in workers.map(check,groups.values()):
                    for key,rec in group:
                        sha=(rec.get('document') or {}).get('sha256')
                        traces.append((key,rec['sid'],rec['pub'],rec['status'],rec.get('error'),rec['url'],sha,len(rec['cells'])))
                        meter.update({rec['status']:1,'requests':rec['requests'],'bytes':rec['bytes']})
                        for val in rec['cells']:
                            carrier=val.get('carrier_period') or str(quarter_end(rec['carrier']))
                            witness='|'.join((sha+'@'+str(val['page']),val['unit'],val['scope'],val['period_basis'],val['basis']))
                            rows.append((rec['sid'],val['part'],val['term'],rec['pub'],val['amt'],carrier,
                                         'printed_'+val['side'],witness,rec['received'],key))
            public_rows(con,links,'more_links',dict(id='VARCHAR',stock_code='VARCHAR',report_period='DATE',kind='VARCHAR',term='VARCHAR',
                part='DATE',lo='DATE',hi='DATE',weight='BIGINT',joint_weight='BIGINT'))
            for name in ('identity_links','new_clocks_links'):
                if name in bundle_files:
                    con.read_parquet(str(bundle_files[name])).create_view('extra_component_links',replace=True)
                    con.execute('INSERT INTO more_links BY NAME FROM extra_component_links')
            public_rows(con,traces,'more_traces',dict(id='VARCHAR',sid='VARCHAR',pub='DATE',status='VARCHAR',error='VARCHAR',
                url='VARCHAR',sha='VARCHAR',cells='BIGINT'))
            public_rows(con,rows,'more_cells',dict(sid='VARCHAR',part='DATE',term='VARCHAR',pub='DATE',amt='DECIMAL(32,2)',
                carrier='DATE',route='VARCHAR',witness='VARCHAR',received='VARCHAR',doc_id='VARCHAR'))
            classify(con,reader,reader.json(read(V4)['history'])['dependencies']['catalog'])
            con.execute("""CREATE TEMP TABLE cells AS SELECT p.*,coalesce(t.kind,'general_only') AS template,t.entity
                FROM more_cells p LEFT JOIN templates t ON t.symbol=left(p.sid,6) AND t.period=p.carrier
                LEFT JOIN templates prev ON prev.symbol=left(p.sid,6) AND prev.period=p.part
                WHERE (t.kind IS NULL AND prev.kind IS NULL OR t.kind=prev.kind AND t.entity=prev.entity)
                  AND (t.kind IS NULL OR t.kind<>'ambiguous' AND t.entity IS NOT NULL)
                  AND NOT(p.term='revenue' AND t.kind IS NOT NULL)
                UNION ALL BY NAME SELECT * FROM initial_cells""")
            con.execute("""CREATE TEMP TABLE traces AS FROM initial_traces UNION ALL BY NAME FROM more_traces;
                CREATE TEMP TABLE links AS FROM initial_links UNION BY NAME FROM more_links""")
            if con.execute("""SELECT count(*) FROM (SELECT l.id FROM (SELECT DISTINCT id FROM links) l
                FULL JOIN traces t USING(id) GROUP BY l.id HAVING count(t.id)<>1 OR l.id IS NULL)""").fetchone()[0]:
                raise ValueError('Every targeted original must have exactly one outcome')
            files=dict(bundle_files)
            for key in ('links','cells','traces'):
                files[key]=out/(key+'.parquet')
                save(con,'FROM '+key+' ORDER BY ALL',files[key])
            meter['newly_examined']=len(extra)
            meter['documents']=con.execute('SELECT count(*) FROM traces').fetchone()[0]
            meter['remaining_field_groups']=first['statistics']['remaining_field_groups']
            return files,dict(meter)
    with exclusive_file_lock(settings.state/(NAME+'-documents.lock')):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
