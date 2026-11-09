"""Bounded, read-only iFinD share cross-check. Store only contract metadata and boolean agreement."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

import requests


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--skill',type=Path,required=True)
    parser.add_argument('--indicator')
    args = parser.parse_args()
    sys.path.insert(0,str(args.skill.resolve()))
    from scripts import _api_client as client
    from scripts.get_limit_policy import get_limit_policy
    from scripts.get_remaining_quota import get_remaining_quota
    from scripts.get_indicators import get_indicators
    from scripts.get_indicator_params import get_indicator_params
    args.directory.mkdir(parents=True,exist_ok=True)
    result = args.directory/('check.json' if args.indicator else 'policy.json')
    if result.exists():
        raise FileExistsError(result.name)
    ledger = args.directory/'requests.jsonl'
    send = requests.Session.send

    def guarded(session, req, **kwargs):
        url = urlsplit(req.url)
        if (url.scheme,url.netloc)!=('https','quantapi.51ifind.com'):
            raise ValueError('unexpected destination')
        calls = len(ledger.read_bytes().splitlines()) if ledger.exists() else 0
        if calls>=12:
            raise ValueError('probe budget reached')
        with ledger.open('a',encoding='utf8') as f:
            f.write(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(),endpoint=url.path))+'\n')
        time.sleep(0.35)
        return send(session,req,**(kwargs|dict(allow_redirects=False)))

    requests.Session.send = guarded
    data = dict(at=datetime.now(timezone.utc).isoformat())
    try:
        if not args.indicator:
            policy = get_limit_policy()
            data['policy'] = {k:policy.get(k) for k in ('user_type','qps_limit','data_range_limit','request_data_limit','data_volume_limit')}
            if policy.get('user_type')=='free':
                quota = get_remaining_quota().get('tables',{})
                data['basic_quota'] = {k:{n:v.get(n) for n in ('usage','limit')} for k,v in quota.items()
                                       if 'Basic' in k and isinstance(v,dict)}
                found = get_indicators(['总股本','A股总股本','优先股股本'])
                data['fields'] = [{k:v[k] for k in ('name','indicator')} for v in found['datas']] if isinstance(found,dict) else []
        else:
            policy = json.loads((args.directory/'policy.json').read_bytes())
            if policy['policy']['user_type']!='free' or args.indicator not in [v['indicator'] for v in policy['fields']]:
                raise ValueError('free account and discovered indicator required')
            params = get_indicator_params(args.indicator)
            data['parameters'] = params
            fields = params if isinstance(params,list) else params.get('params',params.get('parameters',[]))
            if len(fields)==1 and ('日期' in fields[0]['name'] or '日期' in fields[0]['describe']):
                for day,expected in [('2023-04-25',2442384964),('2023-04-26',4396292935)]:
                    body = dict(codes='300750.SZ',indipara=[dict(indicator=args.indicator,indiparams=[day])])
                    response = requests.post(client.data_api_url('basic_data_service'),json=body,timeout=25,
                                             headers={'access_token':client.get_access_token_from_env()})
                    value = client.decode_response(response)
                    rows = value.get('tables',[])
                    values = rows[0]['table'].get(args.indicator,[]) if len(rows)==1 and rows[0]['thscode']=='300750.SZ' else []
                    data[day]=dict(code=value.get('errorcode'),nonnull=len(values)==1 and values[0] is not None,
                                   agrees_shares=len(values)==1 and values[0]==expected,dataVol=value.get('dataVol'))
            quota = get_remaining_quota().get('tables',{})
            data['basic_quota']={k:{n:v.get(n) for n in ('usage','limit')} for k,v in quota.items() if 'Basic' in k and isinstance(v,dict)}
    except (requests.RequestException,RuntimeError,ValueError,KeyError) as exc:
        data['error_type'] = type(exc).__name__
        for status in ('401','403','超时','权限','未找到','参数'):
            if status in str(exc):
                data['category'] = status
                break
    finally:
        requests.Session.send=send
    with result.open('x',encoding='utf8') as f:
        json.dump(data,f,ensure_ascii=False,indent=2)
    print('saved',result.name,'calls',len(ledger.read_bytes().splitlines()) if ledger.exists() else 0)


if __name__=='__main__':
    main()
