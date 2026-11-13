"""Resume the final V9 evidence stages and activate one fully verified, immutable release."""
import json
import os
from tempfile import NamedTemporaryFile
from time import sleep

from .csmar_financial import read
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_evidence import evidence
from .ml_complete_filings import filings
from .ml_complete_filing_closure import close_filings
from .ml_complete_receipts import freeze_requests
from .ml_complete_panel import build
from .ml_complete_repair_projection import evidence_review,apply_repairs
from .ml_complete_quality import quality
from .ml_complete_queue import NAME, RELEASE
from .ml_complete_verify import verify, export
from .published_experiments import PublicationReader


def save_reference(path,pins,key,ref):
    on_disk=read(path)
    if on_disk!=pins:
        raise ValueError('发布配置已被其他任务修改')
    if on_disk.get('published') and on_disk.get(key)!=ref:
        raise ValueError('已发布的 V9 清单不能替换')
    if on_disk.get(key)==ref:
        return
    data={**on_disk,key:ref}
    with NamedTemporaryFile(mode='w',encoding='utf-8',newline='\n',dir=path.parent,delete=False) as temp:
        json.dump(data,temp,ensure_ascii=False,indent=2)
        temp.write('\n')
    os.replace(temp.name,path)
    pins.update(data)


def completed_initial(settings,pins):
    matches=[]
    for path in (settings.reports/NAME/'filings').glob('*/manifest.json'):
        manifest=read(path)
        deps=manifest['dependencies']
        if (deps.get('directory')==pins['regular_directory'] and deps.get('plan')==pins['plan']
            and deps.get('local')==pins['local'] and deps.get('local_panel')==pins['local_panel']
            and 'prior_filings' not in deps):
            matches.append(file_reference(settings,path))
    if len(matches)>1:
        raise ValueError('首次公告审查存在多个完整版本，必须核对精确引用')
    return matches[0] if matches else None


def running_initial(settings):
    # Every online collector holds this OS lock through its checkpoint commit.
    try:
        with exclusive_file_lock(settings.state/(NAME+'-documents.lock')):
            return False
    except RuntimeError as exc:
        if str(exc)!='另一个写入进程持有此锁':
            raise
        return True


def published_campaign(settings,pins):
    """Reuse only a complete document run bound to the current parsers and source directories."""
    from pathlib import Path
    import fitz
    from .lake import sha256
    from .ml_disclosure_queue import RELEASE as V8
    sources={'engine':'ml_complete_filings.py','parser':'financial_disclosure.py','annex':'ml_complete_print.py',
             'layouts':'ml_complete_layouts.py','physical_cells':'ml_complete_field_repairs.py',
             'audited_columns':'ml_complete_audited_columns.py','repair_directory':'ml_complete_repair_sources.py'}
    required={k:sha256(Path(__file__).with_name(v)) for k,v in sources.items()}
    required.update((k,pins[k]) for k in ('plan','local','local_panel','directory','old_value_targets'))
    required.update(pymupdf=fitz.VersionBind,v8=read(V8)['filings'])
    if pins.get('filing_campaign'):
        existing=PublicationReader(settings).json(pins['filing_campaign'])
        if all(existing['dependencies'].get(k)==v for k,v in required.items()):
            return pins['filing_campaign']
    matches=[]
    for path in (settings.reports/NAME/'filings').glob('*/manifest.json'):
        manifest=read(path)
        if all(manifest['dependencies'].get(k)==v for k,v in required.items()):
            matches.append(file_reference(settings,path))
    if len(matches)>1:
        raise ValueError('存在多个相同条件的公告清单，须指定已验收的引用')
    return matches[0] if matches else None


def finish(settings,*,prior_ref=None,wait=False):
    """The passed reference must be the completed base filing run for the pinned regular directory."""
    r=PublicationReader(settings)
    with exclusive_file_lock(settings.state/(NAME+'-release.lock')):
        pins=read(RELEASE)
        if pins.get('published'):
            summary,_,_=verify(settings,pins)
            return dict(panel=pins['panel'],summary=summary['coverage'])
        first=prior_ref or pins.get('filings_base') or completed_initial(settings,pins)
        if wait and first is None:
            # Only a completed checkpoint with matching queue, structured proof and catalog
            # can start the final replay. Temporary per-PDF/audit attempts cannot satisfy this.
            first=completed_initial(settings,pins)
            while wait and first is None and running_initial(settings):
                sleep(30)
                first=completed_initial(settings,pins)
            if not first:
                first=completed_initial(settings,pins)
        # The complete directory includes every original target and its supplements.
        # Its parser validates each document again. Partial previous runs contribute
        # only immutable PDF bytes and HTTP receipts, never unreviewed financial cells.
        if first:
            initial=r.json(first)
            if initial['dependencies'].get('local_panel')!=pins['local_panel'] or initial['dependencies']['directory']!=pins['regular_directory']:
                raise ValueError('初轮公告清单与本地金额或披露目录不匹配')
            save_reference(RELEASE,pins,'filings_base',first)
        actions=(('filing_campaign',lambda:published_campaign(settings,pins) or filings(settings,pins,supplement=True)),
                 ('filings',lambda:close_filings(settings,pins)),
                 ('network_accounting',lambda:freeze_requests(settings,pins)),
                 ('evidence',lambda:evidence(settings,pins,include_filings=True)),
                 ('reconstructed_panel',lambda:build(settings,pins)),
                 ('old_value_review',lambda:evidence_review(settings,pins)),
                 ('panel',lambda:apply_repairs(settings,pins)),('quality',lambda:quality(settings,pins)))
        for key,fn in actions:
            ref=fn()
            save_reference(RELEASE,pins,key,ref)
            print('Validated',key,ref['sha256'],flush=True)
        summary,months,cases=verify(settings,pins)
        quality_index=r.json(pins['quality'])
        stats=[r.json(m)['statistics'] for m in quality_index['months'].values()]
        actual=sum(x['joint'] for x in stats)
        expected=next(x for x in summary['coverage'] if x['pool']=='price_volume' and x['factor']=='all_eight')
        if actual!=expected['after'] or sum(x['total'] for x in stats)!=expected['denominator']:
            raise ValueError('全量质量索引与面板不匹配')
        from .ml_complete_independent import audit
        separate=audit(settings,pins,local=False)
        for pool in ('all','price_volume'):
            joint=next(x for x in summary['coverage'] if x['pool']==pool and x['factor']=='all_eight')
            if (separate[pool]['after']!=joint['after'] or separate[pool]['denominator']!=joint['denominator'] or
                    separate[pool]['conditional_max']!=summary['thresholds'][pool]['conditional_max']):
                raise ValueError('独立核验发现共同覆盖或条件上限差异')
        export(summary,months)
        save_reference(RELEASE,pins,'published',True)
        return dict(panel=pins['panel'],quality=pins['quality'],coverage=summary['coverage'],cases=cases)
