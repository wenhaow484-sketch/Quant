"""独立财务探索发布。显式子命令分别冻结抽样、核验公告、构建历史或读取已发布结果。"""
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import PROJECT_ROOT, load_settings, within_root
from quant_core.financial_exploration import collect_metadata, freeze_frame
from quant_core.financial_filing_subjects import read
from quant_core.replay_inputs import FrozenReader


def main():
    parser=ExplicitArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('metadata','freeze','audit','pages','build','assess','field','status'))
    parser.add_argument('--metadata')
    parser.add_argument('--frame')
    parser.add_argument('--audit')
    parser.add_argument('--dataset')
    parser.add_argument('--pages')
    parser.add_argument('--security')
    parser.add_argument('--period')
    parser.add_argument('--field')
    parser.add_argument('--at')
    parser.add_argument('--write',action='store_true')
    args=parser.parse_args()
    settings=load_settings()
    release_path=PROJECT_ROOT/'config/financial_exploration_release_v1.json'
    reader=FrozenReader(settings)
    def source(name):
        arg=getattr(args,name)
        if not arg:
            if release_path.is_file() and name in read(release_path):
                return reader.file(read(release_path)[name])
            parser.error(f'需要 --{name} 冻结文件')
        p=Path(arg)
        return within_root(settings.warehouse,p.relative_to(settings.warehouse) if p.is_absolute() else p)
    if args.command not in ('field','status') and not args.write:
        parser.error('采集、冻结或独立发布需要 --write')
    if args.command=='metadata':
        result=collect_metadata(settings)
    elif args.command=='freeze':
        result=freeze_frame(settings,source('metadata'))
    elif args.command=='audit':
        from quant_core.financial_exploration_audit import audit_packages
        result=audit_packages(settings,source('frame'))
    elif args.command=='build':
        from quant_core.financial_exploration_dataset import build_dataset
        result=build_dataset(settings,source('frame'),source('audit'))
    elif args.command=='pages':
        from quant_core.financial_exploration_pages import verify_pages
        result=verify_pages(settings,source('audit'))
    elif args.command=='assess':
        from quant_core.financial_exploration_assessment import assess
        result=assess(settings,source('dataset'),source('audit'),source('pages'))
    elif args.command=='field':
        if not all((args.security,args.period,args.field,args.at)):
            parser.error('字段查询需要证券、报告期、字段及带时区的 --at')
        from quant_core.financial_exploration_dataset import field_query
        result=field_query(settings,source('dataset'),args.security,args.period,args.field,args.at)
    else:
        release=read(release_path)
        quality=reader.json(release['quality'])
        if quality['dependencies']['dataset']!=release['dataset']:
            raise ValueError('覆盖数据与质量引用不同')
        result=dict(dataset=release['dataset'],quality=release['quality'],outcomes=quality['outcomes'],
                    decision=quality['decision'],prospective_records=0)
    print(json.dumps(result,ensure_ascii=False,default=str) if isinstance(result,dict) else result)


if __name__=='__main__':
    main()
