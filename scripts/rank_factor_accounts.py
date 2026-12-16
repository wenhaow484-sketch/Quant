"""Publish fixed single-factor score versions and their matching daily Top4 ledgers."""
import argparse
import json
from pathlib import Path

import pandas as pd

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.data_api import read_pinned_parquet
from quant_core.experiment_samples import KEYS
from quant_core.infra.hashing import sha256
from quant_core.infra.publication import write_object
from quant_core.mining_stats import aggregate, clean_table, daily_stats
from quant_core.infra.publication import PublicationReader
from quant_core.rank_exit_study import PIN, publish
from quant_core.rank_factor_extension import closing_scores
from quant_core.stock_pools import MAIN, allowed


FACTORS = ('mine_price_impact', 'mine_distance_low')


def score_versions(settings, through):
    pins = json.loads(PIN.read_bytes())
    reader = PublicationReader(settings)
    admission = reader.json(pins['admission'])
    if not set(FACTORS) <= set(admission['admitted']) or admission['protocol']['market'] != pins['market']:
        raise ValueError('评分来源不匹配')
    extension = closing_scores(settings,reader,pins,admission,FACTORS,through)
    print('已核对盘后评分与十月末原始分数',extension['rows'],flush=True)
    periods = {'筛选期': admission['protocol']['screen'], '确认期': admission['protocol']['confirm'],
               '验证期': ['2024-01-01','2024-12-31'], '历史评价期': ['2025-01-01','2026-10-30']}
    samples = []
    label_cols = ['label_open_post_entry_date','label_open_post_valid_20','label_open_post_20',
                  'label_open_post_available_at_20','label_open_post_exit_date_20']
    for month, ref in sorted(admission['panels'].items()):
        phase = next((k for k,(a,b) in periods.items() if a[:7] <= month <= b[:7]), None)
        if phase is None:
            continue
        panel = read_pinned_parquet(reader.file(ref), columns=KEYS + ['entry_candidate', *FACTORS])
        labels = read_pinned_parquet(reader.file(admission['labels'][month]), columns=KEYS + label_cols)
        codes = {c for c in panel.stock_code.unique() if allowed(c,MAIN)}
        left = panel.loc[panel.stock_code.isin(codes)].reset_index(drop=True)
        right = labels.loc[labels.stock_code.isin(codes)].reset_index(drop=True)
        samples.append(daily_stats(left,right,{20:list(FACTORS)},periods[phase][1]).assign(phase=phase))
    daily = pd.concat(samples, ignore_index=True)
    folder = settings.warehouse/'models'/'rank_exit_scoring_v1'
    refs = {}
    for factor in FACTORS:
        item = admission['factors'][factor]
        if item['horizon'] != 20:
            raise ValueError('评分标签期限不符')
        evaluation = {p:clean_table(aggregate(daily.loc[daily.factor.eq(factor) & daily.phase.eq(p)]))[0]
                      for p in periods}
        model = dict(kind='rank_exit_scoring_v1',factor=factor,name=item['name'],pool=MAIN,
                     algorithm='SingleFactor', fitted_parameters=0,expression=item['expression'],
                     evaluation=evaluation,periods=periods,horizon=20,admission=pins['admission'],
                     market=pins['market'],score_column=factor,score_source='admission.panels',
                     order='score descending, stable security id ascending',entry_candidate=True,
                     implementation=sha256(Path(__file__)),closing_scores=extension,research_ready=False)
        refs[factor] = write_object(settings,folder,model)
        print(item['name'], evaluation['历史评价期'], flush=True)
    return refs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--through',required=True)
    args = parse_command(parser)
    settings = load_settings()
    models = score_versions(settings,args.through)
    for factor, model_ref in models.items():
        account = publish(settings,pool=MAIN,model_ref=model_ref,commission_bps=1)
        print(json.dumps(dict(factor=factor,model=model_ref,account=account)),flush=True)


if __name__ == '__main__':
    main()
