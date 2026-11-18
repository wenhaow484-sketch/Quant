"""Read the immutable quarterly sample and paired accrual experiment for the workbench."""
import json

import pandas as pd

from quant_core.config import PROJECT_ROOT
from quant_core.published_experiments import PublicationReader


def render(st, settings):
    path = PROJECT_ROOT / 'config/financial_review_release_v1.json'
    if not path.is_file():
        st.info('财报抽样和应计实验尚无登记的发布结果。')
        return
    pins = json.loads(path.read_text(encoding='utf-8'))
    reader = PublicationReader(settings)
    for name in ('quarterly_review', 'accrual'):
        if name not in pins:
            continue
        try:
            report = reader.json(pins[name])
            if name == 'quarterly_review':
                st.markdown(f"**{report['period'].upper()} 财报双向抽样**")
                records = []
                for arm, label in [('forward','供应商到公告'), ('reverse','公告到供应商')]:
                    row = report['arms'][arm]
                    records.append({'方向':label, '样本包':row['packages'], '可判断包':row['judgeable']['n'],
                                    '可判断加权比例':row['judgeable']['weighted'], '仍有未判定项':row['unknown']['n'],
                                    '确认实质差异包':row['material']['n']})
                st.table(pd.DataFrame(records).set_index('方向'))
                st.caption('可判断比例按抽中概率加权。存在部分未判定字段的包也可能已确认一项差异。')
            else:
                pair = report['paired']
                st.markdown('**在五因子上加入经公告核验的应计因子**')
                st.metric('成本后日均收益差', f"{1e4 * pair['mean_daily_net_difference']:+.2f} 个基点")
                st.caption(f"配对估值日 {pair['days']}，调仓起点 {pair['phases']}。收益差按六因子减五因子计算。")
                st.dataframe(pd.DataFrame(report['coverage']), hide_index=True)
                st.table(pd.DataFrame([{'分块长度':int(w),'95%区间（基点）':str([round(1e4*x,2) for x in bounds])}
                                       for w,bounds in pair['intervals'].items()]))
            st.caption('发布 SHA-256 · ' + pins[name]['sha256'])
        except (FileNotFoundError, KeyError, TypeError, ValueError, OSError) as exc:
            st.error('该项发布无法核验 · ' + type(exc).__name__)
