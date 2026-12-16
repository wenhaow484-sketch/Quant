"""按已结束的披露窗口冻结双向抽样，以官方原件和披露版本逐包复核。"""
from collections import Counter
from datetime import timedelta

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .financial_exploration import FIELDS, PLAN, draw, inputs, rank
from .financial_exploration_assessment import adjudicate, weighted_rates
from .financial_exploration_audit import audit_packages
from .financial_exploration_pages import verify_pages
from .financial_filing_subjects import read
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .replay_inputs import FrozenReader

PROTOCOL = PROJECT_ROOT / 'config/financial_review_v1.json'


def sample_quarter(info, days, period, cutoff, design):
    q = pd.Period(period, freq='Q')
    start, end = str((q + 1).start_time.date()), str((q + 1).end_time.date())
    if period != str(q).lower() or period < design['first'] or end > cutoff:
        raise ValueError('报告期超出已覆盖的完整披露窗口')
    # 反查总体只依赖冻结的历史证券身份，保留期内退出的公司。
    seen = info.loc[(pd.to_datetime(info.first_observed) <= pd.Timestamp(end)) &
                    (pd.to_datetime(info.last_observed) >= q.start_time)]
    issuers = seen.sort_values(['security_id', 'first_observed', 'stock_code']).drop_duplicates('security_id')
    aliases = seen.groupby('security_id').stock_code.agg(list)
    observed = days.loc[days.announced_on.le(pd.Timestamp(cutoff))]
    groups = observed.groupby('security_id')
    columns = ['security_id', 'stock_code', 'industry', 'board', 'stratum']
    units = []
    for arm in ('forward', 'reverse'):
        pool = issuers.loc[issuers.security_id.isin(groups.groups)] if arm == 'forward' else issuers
        if len(pool) < design['per_direction']:
            raise ValueError('已覆盖抽样框小于预登记季度配额')
        for row in draw(pool[columns], period, arm, design['seed'], design['per_direction']):
            sid = row['security_id']
            key = rank(design['seed'], arm, period, sid)
            row.update(package_id=key[:24], day=None, codes=sorted(set(aliases[sid])), role='directory_window',
                       window_start=start, window_end=end, conditional_day_probability=1.)
            if arm == 'forward':
                versions = groups.get_group(sid).sort_values('announced_on')
                pos = int(rank(key, 'disclosure_day'), 16) % len(versions)
                item = versions.iloc[pos]
                day = item.announced_on.date()
                row.update(stock_code=item.symbol, codes=[item.symbol], day=str(day),
                           role='first' if pos == 0 else 'later', conditional_day_probability=1/len(versions),
                           window_start=str(day - timedelta(days=32)), window_end=min(cutoff, str(day + timedelta(days=32))))
            units.append(row)
    return pd.DataFrame(units)


def freeze(settings, period):
    publication = PROTOCOL.parent / 'financial_review_release_v1.json'
    if publication.exists():
        release = read(publication)
        if release.get('sample_period') == period:
            registered = FrozenReader(settings)
            report = registered.json(release['quarterly_review'])
            frame_ref = report['dependencies']['frame']
            record = registered.json(frame_ref)
            if (report['period'] != period or record['dependencies']['period'] != period
                    or record['dependencies']['sampling_protocol'] != sha256(PROTOCOL)):
                raise ValueError('已发布抽样框与登记方案不一致')
            registered.file(record['outputs']['sample'])
            return registered.file(frame_ref)
    _, _, reader, _, parts, _, _ = inputs(settings)
    design = read(PROTOCOL)
    pin = read(PROTOCOL.parent / design['exploration'])
    frame = reader.json(pin['frame'])
    deps = dict(protocol=sha256(PLAN), sampling_protocol=sha256(PROTOCOL), original=pin['frame'],
                core=read(PROJECT_ROOT / read(PLAN)['strict_release'])['core'],
                period=period, cutoff=pin['cutoff'], implementation=sha256(__file__))
    root = settings.reports / 'quarterly_filing_review_v1' / fingerprint(deps)
    root.mkdir(parents=True, exist_ok=True)
    path = root / 'frame.json'
    with exclusive_file_lock(root / 'freeze.lock'):
        if path.exists():
            reader.file(read(path)['outputs']['sample'])
            return path
        with duckdb.connect() as con:
            info = con.read_parquet(str(reader.file(frame['outputs']['issuer_metadata']))).df()
            days = con.execute('SELECT security_id,announced_on,min(stock_code) symbol FROM read_parquet(?) '
                               'WHERE report_period=? GROUP BY ALL', [parts, period]).df()
        sample = sample_quarter(info, days, period, pin['cutoff'], design['sample'])
        target = root / 'sample.parquet'
        if not target.exists():
            parquet_new(sample, target)
        else:
            stored = duckdb.read_parquet(str(target)).df()
            pd.testing.assert_frame_equal(sample.assign(codes=sample.codes.map(tuple)),
                                          stored.assign(codes=stored.codes.map(tuple)), check_dtype=False)
        json_new(path, dict(kind='quarterly_filing_sample_v1', dependencies=deps,
                            outputs={'sample':file_reference(settings, target)}, arms=dict(Counter(sample.arm))))
    return path


def review(settings, period, frame_ref=None):
    spec, _, reader, _, parts, _, _ = inputs(settings)
    frame = reader.file(frame_ref) if frame_ref else freeze(settings, period)
    frozen = read(frame)
    if (frozen.get('kind') != 'quarterly_filing_sample_v1' or frozen['dependencies']['period'] != period
            or frozen['dependencies']['sampling_protocol'] != sha256(PROTOCOL)):
        raise ValueError('抽样版本或报告期和登记不符')
    audit = audit_packages(settings, frame)
    pages = verify_pages(settings, audit)
    deps = {k:file_reference(settings, p) for k,p in [('frame',frame),('audit',audit),('pages',pages)]}
    deps['assessment_sha256'] = sha256(__file__)
    path = frame.parent / ('review_' + fingerprint(deps) + '.json')
    with exclusive_file_lock(frame.parent / 'review.lock'):
        if path.exists():
            for ref in read(path)['outputs'].values():
                reader.file(ref)
            return path
        obs = [reader.json(r) for r in read(audit)['packages']]
        sample = duckdb.read_parquet(str(reader.file(read(frame)['outputs']['sample']))).df()
        if sorted(sample.package_id) != sorted(o['package']['package_id'] for o in obs):
            raise ValueError('复核未覆盖完整抽样框')
        with duckdb.connect() as con:
            history = con.execute('SELECT security_id,report_period,announced_on::DATE::VARCHAR AS day,' +
                ','.join(FIELDS) + ' FROM read_parquet(?) WHERE security_id IN (SELECT unnest(?)) ORDER BY 1,2,3',
                [parts, sorted(set(sample.security_id))]).df()
        by_key = {k:g.astype(object).where(g.notna(),None).to_dict('records')
                  for k,g in history.groupby(['security_id','report_period'])}
        keys = ('package_id','pdf_sha256','page','period','field','column','day')
        second = {tuple(c[k] for k in keys):c['second_read'] for c in read(pages)['cells']}
        rows = [adjudicate(o, second, by_key, spec)[0] for o in obs]
        arms = {arm:weighted_rates([r for r in rows if r['arm']==arm]) for arm in ('forward','reverse')}
        detail = path.with_suffix('.parquet')
        if not detail.exists():
            parquet_new(pd.DataFrame(rows), detail)
        json_new(path, dict(kind='quarterly_filing_review_v1', period=period, dependencies=deps,
                            outputs={'packages':file_reference(settings, detail)}, arms=arms,
                            outcomes={a:dict(Counter(r['outcome'] for r in rows if r['arm']==a)) for a in arms},
                            distinct_issuers=sample.security_id.nunique(), research_ready=False))
    return path
