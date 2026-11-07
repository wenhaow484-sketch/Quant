"""Publish known holdout errors as a separate dated veto, never as a new independent validation."""
import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .financial_filing_subjects import read
from .financial_repair_dataset import build_revision, compare
from .financial_repair_experiment import RELEASE
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

KNOWN_RELEASE=PROJECT_ROOT/'config/financial_repair_known_holds_v2.json'


def publish_known(settings):
    reader=FrozenReader(settings);release=read(RELEASE)
    acceptance=reader.json(release['acceptance'])
    if acceptance['holdout_applied_to_dataset'] is not False or acceptance['dependencies']['dataset']!=release['dataset']:
        raise ValueError('not an independently tested candidate')
    core,mart=build_revision(settings,[reader.file(release[k]) for k in ('development','holdout')])
    effect=compare(settings,mart,reader)
    deps=dict(tested_release=sha256(RELEASE),holdout=release['holdout'],frozen_acceptance=release['acceptance'],
              core=file_reference(settings,core),dataset=file_reference(settings,mart),impact=file_reference(settings,effect),
              implementation=sha256(__file__))
    root=settings.reports/'financial_repair_known_holds_v2'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True);dest=root/'manifest.json'
    with exclusive_file_lock(root/'publish.lock'):
        if dest.exists():
            return dest
        evidence=reader.json(acceptance['outputs']['holdout_exceptions'])
        rows=[c for c in evidence if c.get('transition') and c['root']=='supplier_adjusted_opening_under_year_end']
        if not rows:
            raise ValueError('no independent transition evidence to quarantine')
        a=reader.json(release['dataset']);b=read(mart)
        with duckdb.connect(config={'threads':2,'memory_limit':'2GB'}) as con:
            path=str(reader.file(read(core)['outputs']['field_events']))
            con.read_parquet(path).create_view('fresh')
            for c in rows:
                result=con.execute("SELECT field_guard,established_close,native_value FROM fresh WHERE security_id=? AND report_period=? AND field=? AND day=?",
                    [c['security_id'],c['period'],c['field'],c['day']]).fetchall()
                if len(result)!=1 or not result[0][0] or abs(result[0][1]-c['original_cny'])>.011 or result[0][2] not in c['supplier_values']:
                    raise ValueError('documented opening still used or supplier amount rewritten')
            old=reader.json(release['core']);orig=str(reader.file(old['outputs']['field_events']))
            # The post-holdout copy cannot alter field states *before* the new original's date.
            con.read_parquet(orig).create_view('before')
            for c in rows:
                diff=con.execute("""SELECT count(*) FROM before a JOIN fresh b USING(security_id,report_period,field,day)
                    WHERE a.security_id=? AND a.report_period=? AND a.field=? AND a.day<? AND
                    (a.native_value IS DISTINCT FROM b.native_value OR a.field_guard IS DISTINCT FROM b.field_guard)""",
                    [c['security_id'],c['period'],c['field'],c['day']]).fetchone()[0]
                if diff:
                    raise ValueError('quarantine backdated')
            for name,ds in [('tested',a),('patched',b)]:
                con.read_parquet([str(reader.file(v)) for v in ds['months'].values()]).create_view(name)
            stats=con.execute("""SELECT count(*) AS securities_days,count_if(a.supplier_profit IS DISTINCT FROM b.supplier_profit
                OR a.supplier_cash IS DISTINCT FROM b.supplier_cash) AS changed_days,count(distinct a.security_id)
                FILTER(WHERE a.supplier_profit IS DISTINCT FROM b.supplier_profit OR a.supplier_cash IS DISTINCT FROM b.supplier_cash)
                AS changed_issuers FROM tested a JOIN patched b USING(security_id,trade_date)""").df().iloc[0].to_dict()
            if int(stats['securities_days'])!=read(effect)['summary']['candidates']:
                raise ValueError('quarantine candidate mismatch')
        json_new(dest,dict(kind='financial_repair_known_holds_v2',dependencies=deps,source_exceptions=acceptance['outputs']['holdout_exceptions'],
            confirmed_field_events=len(rows),additional_issuers=len({c['security_id'] for c in rows}),all_target_field_days_isolated=True,
            earlier_states_unchanged=True,blind_revalidation=False,eligible_for_training=False,post_holdout_vs_tested={k:int(x) for k,x in stats.items()},
            coverage=read(effect)['summary'],independent_quality_decision_unchanged=acceptance['model_gate']))
    return dest

