"""生成可进入 Git 的聚合读数，个股值、模型与逐日账户留在本地。"""
import json
from pathlib import Path

from .csmar_financial import read
from .style_review import COVERAGE_FIELDS, StyleReview


def aggregate(settings):
    view=StyleReview(settings)
    summary=dict(version=view.pins['version'],panel_sha256=view.pins['panel']['sha256'],coverage={})
    for axis in ('all','year','month','april','stage','kind','share_class'):
        groups={}
        for pool in ('all','price_volume'):
            table=view.coverage(axis,pool)
            groups[pool]={}
            for name,part in table.groupby(axis):
                groups[pool][str(name)]=[int(part.rows.iloc[0]),*[int(v) for v in
                    part.set_index('feature').reindex(COVERAGE_FIELDS).finite]]
        summary['coverage'][axis]=groups
    summary['coverage_columns']=['denominator_rows',*COVERAGE_FIELDS]
    def records(frame):
        return json.loads(frame.to_json(orient='records',double_precision=8))
    diag=view.results('diagnostics','summary')
    summary['ic_by_year_stage']=records(diag.loc[diag.scope.isin(['own','profitability_common']),
        ['scope','indicator','stage','year','valid_days','pairs','ic','rank_ic','rank_ic_block21_low',
         'rank_ic_block21_high','rank_ic_block42_low','rank_ic_block42_high']])
    pairs=view.results('diagnostics','correlations')
    summary['training_pairs']=records(pairs.loc[pairs.stage.eq('train')])
    metrics=['model','phase','total_return','max_drawdown','turnover','fees','slippage','costs',
             'mean_cash_weight','last_locked_value','worst_lot','best_lot','terminal','realized']
    summary['accounts_by_phase']=records(view.results('accounts','accounts')[metrics])
    paired=view.paired_summary()
    summary['paired_model_quotes']=records(paired.loc[paired.axis.eq('stage') &
        paired.metric.isin(['ic','rank_ic','top4_return'])])
    summary['experiment_status']=read(view.output('accounts','status'))['groups']
    qa=read(view.output('quality','review'))
    summary['financial_checks']=qa['counts']
    summary['exposure_checks']=qa['exposures']
    return summary


def export(settings,output):
    result=aggregate(settings)
    text=json.dumps(result,ensure_ascii=False,allow_nan=False,indent=1)+'\n'
    path=Path(output)
    if path.exists():
        if path.read_bytes()!=text.encode('utf8'):
            raise FileExistsError('choose a new aggregate output for a new version')
    else:
        with path.open('x',encoding='utf8',newline='\n') as f:
            f.write(text)
    return dict(file=path.name,panel=result['panel_sha256'])
