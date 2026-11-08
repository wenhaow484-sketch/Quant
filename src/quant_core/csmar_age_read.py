"""按签入的发布引用读取有界汇总，展示入口不会启动金融计算。"""
import duckdb

from .config import PROJECT_ROOT
from .csmar_financial import read
from .lake import sha256
from .published_experiments import PublicationReader

RELEASE=PROJECT_ROOT/'config/csmar_four_age_release_v1.json'
TABLES={
    'coverage':('quality','coverage',"axis='stage' AND indicator='all_four'",'pool,period'),
    'april':('quality','spring',"right(month,2)='04' AND indicator='all_four'",'pool,month'),
    'ages':('quality','age_percentiles',"indicator='all_four'",'pool,kind'),
    'models':('comparison','models',"axis='stage' AND metric='rank_ic' AND NOT contains(model,'-')",'stage,model'),
    'comparisons':('comparison','models',"axis='stage' AND contains(model,'-') AND metric IN ('rank_ic','top4_return')",'stage,model,metric'),
    'accounts':('comparison','accounts','true','model,phase'),
}


def summary(settings,table,*,pool='all_frozen'):
    if table not in TABLES or pool not in ('all_frozen','price_volume_valid'):
        raise ValueError('未知展示项或分母')
    release=read(RELEASE)
    reader=PublicationReader(settings)
    source,key,predicate,order=TABLES[table]
    protocol=PROJECT_ROOT/'config/csmar_four_age_experiment_v1.json'
    registered=reader.json(release['registration'])
    if (registered['dependencies']['protocol']!=sha256(protocol) or registered['protocol']!=read(protocol)
        or release['status']!='complete' or release['scope']!='exploratory_historical_reconstruction'):
        raise ValueError('发布与年龄协议不同')
    manifest=reader.json(release[source])
    links=manifest['dependencies']
    if (links['registration']!=release['registration'] or
        source=='comparison' and (links['quality']!=release['quality'] or links['models']!=release['models']) or
        source=='quality' and links['panel']!=release['panel']):
        raise ValueError('报告依赖与发布清单冲突')
    path=reader.file(manifest['outputs'][key])
    params=[str(path)]
    if source=='quality':
        predicate+=' AND pool=?'
        params.append(pool)
    with duckdb.connect(config={'threads':1,'memory_limit':'256MB'}) as con:
        frame=con.execute(f'SELECT * FROM read_parquet(?) WHERE {predicate} ORDER BY {order} LIMIT 250',params).df()
    return release[source]['sha256'],frame
