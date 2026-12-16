"""标签V2独立候选快照，不覆盖V1列或其catalog。"""
from pathlib import Path

import duckdb

from .config import within_root
from .infra.artifacts import immutable_report, file_reference, read_json_reference
from .research_storage import write_monthly_snapshot,attach_monthly_views
from .labels_v2 import POLICY


def publish_labels_v2(settings,frame,report):
    if report.get('structural_pass') is not True or report.get('features_unchanged') is not True or report.get('research_ready') is not False:
        raise ValueError('V2质量/特征不变门未通过')
    if len(frame)!=report['rows'] or frame.research_ready.ne(False).any():raise ValueError('V2范围/候选标记不符')
    if report.get('policy_version')!=POLICY or set(frame.label_v2_policy)!={POLICY}:raise ValueError('V2政策版本与行数据不符')
    periods=sorted(set(frame.trade_date.dt.strftime('%Y%m')))
    if len(periods)!=1:raise ValueError('V2按明确研究月独立发布')
    root=within_root(settings.mart,'candidate/labels_v2_'+periods[0])
    quality=immutable_report(settings,'labels_v2_quality',report)
    snapshot=write_monthly_snapshot(settings,{'dataset':frame},report['source_versions']+[
        {'label_policy':POLICY,'source_bundle':str(frame.label_v2_source_bundle.iloc[0]),'quality':file_reference(settings,quality)}],
        root=root,allowed_tables=('dataset',),policy_version=POLICY)
    selection={'kind':POLICY,'period':periods[0],'root':root.relative_to(settings.warehouse).as_posix(),
        'manifest':file_reference(settings,Path(snapshot['manifest'])),'quality':file_reference(settings,quality),'research_ready':False}
    path=immutable_report(settings,'labels_v2_selection',selection)
    return {'selection':file_reference(settings,path),'snapshot':snapshot,'research_ready':False}


def query_labels_v2(settings,selection_reference,sql):
    selection=read_json_reference(settings,selection_reference)
    if selection.get('kind') not in (POLICY,'shsz-open-attempt-labels-v2') or selection.get('research_ready') is not False:raise ValueError('V2选择文件不符')
    quality=read_json_reference(settings,selection['quality']);read_json_reference(settings,selection['manifest'])
    if not quality.get('structural_pass') or not quality.get('features_unchanged'):raise ValueError('V2质量未通过')
    statements=duckdb.extract_statements(sql)
    if len(statements)!=1 or statements[0].type!=duckdb.StatementType.SELECT:raise ValueError('只接受单条SELECT')
    root=within_root(settings.warehouse,selection['root'])
    if not root.is_relative_to(settings.mart/'candidate'):raise ValueError('V2目录越界')
    with duckdb.connect() as con:
        attach_monthly_views(con,root,within_root(settings.warehouse,selection['manifest']['path']),table_names=('dataset',),schema='labels_v2')
        return con.execute(sql).fetchdf()
