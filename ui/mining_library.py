"""Read immutable admission evidence; only an explicit button may start a mining worker."""
import os
from pathlib import Path
import subprocess

import pandas as pd
import streamlit as st

from quant_core.config import PROJECT_ROOT, workbench_dir
from quant_core.factor_mining import read_status, release, state_dir
from quant_core.lab_store import active_process
from quant_core.locking import exclusive_file_lock
from quant_core.market_formula_store import _read, _replace
from quant_core.published_experiments import PublicationReader

STATUS={'admitted':'有效 · 已入库','duplicate':'重复','screen_failed':'无效 · 筛选未过线',
        'confirm_failed':'无效 · 确认未过线','insufficient':'证据不足'}
STAGE={'screen':'筛选','confirm':'确认','validation':'2024 验证','historical':'2025–2026 历史评价',
       'deduplicate':'因子去重','publish':'保存分区','published':'单因子已发布'}


def launch(settings,horizons,operation):
    directory=state_dir(settings)
    path=directory/'ui_worker.json'
    with exclusive_file_lock(directory/'launch.lock',timeout=3):
        if path.is_file() and active_process(_read(path).get('pid')):
            return
        state=read_status(settings)
        if operation=='run' and state.get('state')=='running' and active_process(state.get('pid')):
            return
        env=PROJECT_ROOT/'.tmp'/'research-lab-venv'
        python=Path(os.environ.get('QUANT_LAB_PYTHON',env/('Scripts/python.exe' if os.name=='nt' else 'bin/python')))
        if not python.is_file():
            raise ValueError('请配置 QUANT_LAB_PYTHON 研究解释器')
        log=workbench_dir(PROJECT_ROOT)/'mining'/ 'worker.log'
        log.parent.mkdir(parents=True,exist_ok=True)
        with log.open('ab') as out:
            proc=subprocess.Popen([str(python),'-u','-B',str(PROJECT_ROOT/'scripts/factor_mining.py'),operation,
                    '--horizons',*[str(h) for h in horizons]],cwd=PROJECT_ROOT,stdin=subprocess.DEVNULL,
                stdout=out,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
                start_new_session=os.name!='nt',env=os.environ|{'QUANT_DATA_ROOT':str(settings.data_root),
                'QUANT_CONFIG':str(settings.config_path),'PYTHONIOENCODING':'utf-8'})
        _replace(path,dict(pid=proc.pid,operation=operation,horizons=horizons))


def mining_controls(settings, rec):
    progress=read_status(settings)
    with st.expander('挖掘任务',expanded=not bool(rec)):
        if progress:
            running=progress.get('state')=='running' and active_process(progress.get('pid'))
            state={'complete':'已完成','more_candidates_needed':'待补充不同假设','failed':'失败，可续跑',
                   'running':'运行中' if running else '已中断，可续跑'}.get(progress['state'],progress['state'])
            st.write(f"{state}　·　{STAGE.get(progress['stage'],progress['stage'])}　{progress.get('month','')}　·　"
                     f"本轮通过 {progress.get('accepted',0)} / {progress.get('target',10)}")
            if progress.get('error'):
                st.error(progress['error'])
        hs=st.multiselect('比较的未来收益期限（交易日）',[1,2,3,5,10,15,20,40,60],default=[2,5,10,20])
        a,b=st.columns(2)
        if a.button('启动或续跑挖掘',disabled=not hs,width='stretch'):
            launch(settings,sorted(hs),'run')
            st.rerun()
        if b.button('刷新任务状态',width='stretch'):
            st.rerun()


def comparison(settings, rec, ref, compared):
    if compared:
        with st.expander('同期限模型与扣费账户'):
            table=pd.DataFrame(compared['accounts'])
            st.dataframe(table[['horizon','algorithm','positions','phases','median_return','median_costs']].rename(
                columns={'horizon':'标签天数','algorithm':'评分方法','positions':'持仓数','phases':'调仓起点数',
                         'median_return':'各起点净收益中位数','median_costs':'费用与滑点中位数（元）'}),
                hide_index=True,width='stretch',column_config={'各起点净收益中位数':st.column_config.NumberColumn(format='percent')})
            if st.button('打开本次研究实验'):
                from quant_core.lab_store import LabStore
                from ui.research_lab import open_study
                st.session_state['lab_route'] = ('研究实验', None)
                open_study(LabStore(settings), compared['study'], 'overview', opened_link=True)
    elif len(rec['admitted'])>=10:
        folder=settings.reports/'factor_mining_v1'/rec['study']
        receipt=folder/'comparison_progress.json'
        current=_read(receipt) if receipt.is_file() else {}
        st.caption(f"同池实验已发布 {len(current.get('rows',[]))} 个扣费账户。")
        from quant_core.lab_store import LabStore
        store=LabStore(settings)
        for job in store.list():
            if (job['state'] in ('running','queued','failed') and job['spec']['mode']=='train'
                    and any(k.startswith('mine_') for k in job['spec']['factors'])
                    and store.get(job['id'])['pins'].get('factor_mining',{}).get('release')==ref):
                st.caption(job['name']+'　·　'+job['progress'])
        current_ref = release(settings)[0]
        if current_ref == ref and st.button('继续同池验证'):
            launch(settings,rec['protocol']['horizons'],'compare')
            st.rerun()


def published_comparison(settings, reader, rec, ref):
    path = settings.reports/'factor_mining_v1'/rec['study']/'comparison.json'
    relative = path.relative_to(settings.warehouse).as_posix()
    pin = None
    # A dated research release keeps the pairing after the worker advances its current pointer.
    for registration in sorted((PROJECT_ROOT/'research'/'factors').glob('factor_mining_release_*.json')):
        registered = _read(registration)
        if registered.get('admission') != ref or not registered.get('comparison'):
            continue
        candidate = registered['comparison']
        if candidate['path'] != relative or (pin and pin != candidate):
            raise ValueError('同版扣费对照的登记凭据不一致')
        pin = candidate
    if pin is None:
        pointer = state_dir(settings)/'comparison.json'
        current = _read(pointer) if pointer.is_file() else None
        if current and current['path'] == relative:
            pin = current
    if pin is None:
        if path.is_file():
            raise ValueError('此版本有对照文件，缺少与之绑定的发布哈希')
        return {}
    compared = reader.json(pin)
    if compared['kind'] != 'factor_mining_comparison_v1' or compared['source'] != ref:
        raise ValueError('扣费对照来源与所选准入版本不匹配')
    return compared


def library(settings):
    from quant_core.lab_store import LabStore
    from quant_core.mining_catalog import versions
    from ui.factor_compare import comparison_list
    from ui.mining_evidence import decision, daily_evidence
    from ui.report_sources import SOURCE_ERRORS, source_issue

    available = versions(settings)
    if len(available) > 1:
        records = {p['sha256']: release(settings, p) for p in available}
        version = st.selectbox('准入研究版本', records, format_func=lambda k:
            '／'.join(str(h) for h in records[k][1]['protocol']['horizons'])+' 日 · '+
            str(len(records[k][1]['admitted']))+' 项入库 · '+k[:10])
        ref, rec = records[version]
    else:
        ref, rec = release(settings, available[0] if available else None)
    if not rec:
        st.info('尚无已发布的本轮准入结果。')
        mining_controls(settings, rec)
        return
    reader = PublicationReader(settings)
    follow_ref = settings.reports/'factor_mining_v1'/rec['study']/'post_admission_ref.json'
    follow = {}
    try:
        if follow_ref.is_file():
            follow = reader.json(_read(follow_ref))
            if follow['source'] != ref:
                raise ValueError('后续观察与所选准入版本不匹配')
    except SOURCE_ERRORS as exc:
        follow = {}
        st.warning('后续观察来源待核 · ' + source_issue(exc))
    compared = {}
    comparison_issue = ''
    try:
        compared = published_comparison(settings, reader, rec, ref)
    except SOURCE_ERRORS as exc:
        comparison_issue = source_issue(exc)
        st.warning('扣费账户来源待核 · ' + comparison_issue)

    scope = 'factor_compare_view_' + ref['sha256']
    state = st.session_state.setdefault(scope, {})
    key = state.get('detail')
    if key in rec['factors']:
        def back_to_list():
            state.pop('detail', None)
            state['restore'] = True
        st.button('返回因子比较', key='return_'+scope, on_click=back_to_list)
        item = rec['factors'][key]
        spans, records = decision(rec, follow, key, STATUS[item['status']], compared, comparison_issue)
        if key in ('mine_price_impact','mine_distance_low'):
            from ui import rank_factor_study
            if (rank_factor_study.INDEX.is_file() and rank_factor_study.index()['admission']==ref
                    and st.button('查看'+item['name']+'评分与四股账户')):
                from ui.lab_results import goto
                account = rank_factor_study.index()['versions'][key]['account']
                goto('模型研究','rank-exit/'+account['sha256'],accounts_panel=True)
        if key=='mine_traded_money':
            from ui import rank_exit_history
            if (rank_exit_history.INDEX.is_file() and rank_exit_history.index()['admission']==ref
                    and st.button('查看低成交金额关联账户')):
                from ui.lab_results import goto
                goto('模型研究',rank_exit_history.index()['related_fixed_account']['account'],accounts_panel=True)
        if item['nearest']:
            with st.expander('相近因子与去重'):
                peer_key, similarity = item['nearest']
                peer = rec['factors'].get(peer_key, {}).get('name') or rec['protocol']['prior'].get(peer_key, peer_key)
                st.write(f'最相近的因子为 {peer}，平均绝对排名相关为 {similarity:.4f}，去重线为 {rec["protocol"]["similarity"]:g}。')
        with st.expander('IC 和 RankIC 怎么读'):
            st.write('IC 看同一天的股票中，因子分数和未来实际收益率的数值相关性。RankIC 看两份排名的一致程度。页面显示每日相关系数的等权平均。')
            st.write('单因子使用原始开盘收益率。模型训练可另用当天收益排名，账户收益还会计入费用与滑点。')
        daily_evidence(reader, rec, follow, key, spans, records)
    else:
        def open_factor(selection):
            state.update(detail=selection['key'], snapshot=selection)
        comparison_list(LabStore(settings), ref, rec, follow, state.get('snapshot'), open_factor,
                        restore=state.pop('restore', False))

    if not comparison_issue:
        comparison(settings, rec, ref, compared)
    mining_controls(settings, rec)
    st.caption('本次准入发布 · ' + ref['sha256'][:12])
