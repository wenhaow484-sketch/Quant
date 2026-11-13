"""Close a directory using the exchange's historical-code event and the actual returned issuer ID."""
from pathlib import Path
from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .identity_alias import ALIAS, OLD, EFFECTIVE, OFFICIAL_SHA
from .lake import json_new, sha256
from .market_month import file_reference
from .ml_complete_index import normalize
from .ml_complete_queue import NAME
from .published_experiments import PublicationReader


def close_directory(settings,pins):
    reader=PublicationReader(settings)
    source=pins['offering_directory']
    old=reader.json(source)
    deps=dict(source=source,market=pins['market'],code_change=OFFICIAL_SHA,engine=sha256(Path(__file__)))
    dest=settings.raw/'official_filings'/NAME/'complete_directory'/fingerprint(deps)
    def produce(out):
        data=reader.json(old['outputs']['directory'])
        documents={(x['symbol'],x['announcement_id']):x for x in data['documents']}
        aliases=list(data.get('identity_reconciliations',[])); failures=[]
        receipts=reader.json(old['outputs']['receipts'])
        # Reuse the change-of-code primary document already verified for historical market values.
        market=reader.json(pins['market'])
        sample=next(iter(market['statistics']['resolution'].values()))
        bridge=reader.json(sample)
        official=reader.json(bridge['official_evidence'])
        if official['document']['sha256']!=OFFICIAL_SHA or official['effective_date']!=EFFECTIVE or not official['same_issuer']:
            raise ValueError('Unexpected historical-code evidence')
        reader.file(official['document'])
        for issue in data['failures']:
            if issue['codes']!=[ALIAS[:6]] or issue.get('error')!='offering_issuer_or_count_conflict':
                failures.append(issue)
                continue
            rec=next((x for x in receipts if x['request']['stock'].startswith(ALIAS[:6]+',') and
                      x['request']['seDate']==issue['lo']+'~'+issue['hi'] and x['request']['searchkey']==issue['keyword']),None)
            if not rec or not rec['reference']:
                failures.append(issue)
                continue
            original=reader.json(rec['reference']);rows=original['body'].get('announcements') or []
            issuer=rec['request']['stock'].split(',')[1]
            if len({v['announcementId'] for v in rows})!=original['body']['totalAnnouncement']:
                failures.append(issue)
                continue
            normalized=[]
            for raw in rows:
                val=normalize(raw)
                if not val or raw.get('orgId')!=issuer or not issue['lo']<=val['announced_on']<=issue['hi']:break
                if val['symbol']!=(OLD if val['announced_on']<EFFECTIVE else ALIAS):break
                normalized.append(val)
            if len(normalized)!=len(rows):
                failures.append(issue)
                continue
            for val in normalized:
                if val.get('offering') in ('formal_issuance','published_prospectus_intent'):
                    documents[val['symbol'],val['announcement_id']]=dict(val,kind='offering',received_at=original['received_at'])
            aliases.append(dict(window=issue,receipt=rec['reference'],files=len(normalized),official_sha=OFFICIAL_SHA))
        f=out/'directory.json';json_new(f,dict(documents=list(documents.values()),identity_reconciliations=aliases,failures=failures))
        return dict(directory=f),dict(requests=0,original_requests=old['statistics']['requests']+old['statistics']['original_requests'],
            documents=len(documents),aliases=len(aliases),failed_queries=len(failures))
    checkpoint(settings,reader,dest,deps,produce)
    return file_reference(settings,dest/'manifest.json')
