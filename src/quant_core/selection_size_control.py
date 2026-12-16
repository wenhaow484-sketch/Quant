"""Single-variable score neutralization using published, historically qualified A-share size."""
import json
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from .config import PROJECT_ROOT
from .experiment_samples import KEYS
from .lab_account import account_run
from .lab_data import LabInputs, save_frame, save_json
from .lab_spec import resolved
from .lab_store import source_pins
from .infra.hashing import sha256
from .infra.publication import PublicationReader
from .reference_quality import check_keys
from .selection_experiment import paired_net_returns
from .selection_industry import selection_accounts


def qualified_sizes(reader, con, monthly, month):
    path = reader.file(reader.json(monthly[month])['outputs']['characteristics'])
    frame = con.execute('''SELECT stock_code,security_id,trade_date,
        CASE WHEN feature_available_at < earliest_decision_at AND isfinite(size) THEN size END AS size
        FROM read_parquet(?)''', [str(path)]).df()
    check_keys(frame, KEYS)
    return frame


def residual_scores(frame):
    if not np.isfinite(frame.score).all():
        raise ValueError('nonfinite_original_score')
    dates = frame.trade_date
    size = frame['size'].where(np.isfinite(frame['size']))
    centered = size - size.groupby(dates).transform('mean')
    score = frame.score.where(size.notna())
    centered_score = score - score.groupby(dates).transform('mean')
    variance = centered.pow(2).groupby(dates).transform('sum')
    slope = (centered * centered_score).groupby(dates).transform('sum') / variance.where(variance > 0)
    return frame.score - (slope * centered).fillna(0)


def run_control(settings):
    plan_path = PROJECT_ROOT/'config/selection_size_control_v1.json'
    plan = json.loads(plan_path.read_bytes())
    reader = PublicationReader(settings)
    historical, accounts = selection_accounts(reader)
    original = accounts['XGBoost']
    cap = json.loads((PROJECT_ROOT/'config'/plan['capital_source']).read_bytes())['panel']
    months = reader.json(cap)['months']
    folder = settings.reports/'selection_size_control_v1'/uuid4().hex
    folder.mkdir(parents=True)
    model = original['prediction'].copy()
    model.update(parts={},name='XGBoost_size_residual')
    coverage = []
    last_month = original['account']['end'][:7]
    with duckdb.connect(config={'threads':2}) as con:
        for month, refs in sorted(original['prediction']['parts'].items()):
            if month > last_month:
                continue
            scores = con.read_parquet([str(reader.file(ref)) for ref in refs]).df()
            check_keys(scores, KEYS)
            size = qualified_sizes(reader, con, months, month)
            joint = scores.merge(size, on=KEYS, how='left', validate='one_to_one', indicator=True)
            if not joint['_merge'].eq('both').all():
                raise ValueError('size_candidate_key_absent')
            joint['score'] = residual_scores(joint)
            # The account uses the original contract tie-break after ranking the new score.
            joint['rank'] = joint.groupby('trade_date').score.rank(ascending=False,method='min')
            model['parts'][month] = [save_frame(settings,folder,'scores_'+month,joint[scores.columns])]
            coverage.append(joint.groupby('trade_date').agg(candidates=('security_id','size'),
                                                            qualified=('size','count')).reset_index())
        spec = resolved(original['spec'])
        data = LabInputs(settings,source_pins())
        account = account_run(data,spec,model,folder,lambda message: print(message,flush=True))
        if account['contract'] != original['account']['contract']:
            raise ValueError('size_control_changed_account_contract')
        navs = {}
        for name, book in [('XGBoost',original['account']),('XGBoost_size_residual',account)]:
            nav = con.read_parquet(str(reader.file(book['outputs']['nav']))).df()
            nav.attrs['initial_cash'] = book['contract']['initial_cash']
            navs[name] = nav
    return save_json(settings,folder,'report',dict(
        kind=plan['study'],plan=plan,plan_sha256=sha256(plan_path),historical=historical,size_panel=cap,
        code_sha256=sha256(__file__),parts=model['parts'],account=account,
        coverage=save_frame(settings,folder,'coverage',pd.concat(coverage,ignore_index=True)),
        comparison=paired_net_returns(navs,plan),research_ready=False))
