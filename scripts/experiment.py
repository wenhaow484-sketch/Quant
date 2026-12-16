"""配置驱动的冻结量价实验：验证、注册、特征、运行、查看与对照。"""
import argparse
import json
from pathlib import Path
import socket
from unittest.mock import patch

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command
from quant_core.infra.resources import peak_working_set
from quant_core.config import load_settings
from quant_core.experiment_plan import load_plan
from quant_core.experiment_inputs import ExperimentInputs, register_plan, require_registered, read_experiment
from quant_core.infra.artifacts import file_reference


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['validate', 'register', 'features', 'run', 'inspect', 'compare'])
    parser.add_argument('--plan', type=Path)
    parser.add_argument('--config')
    parser.add_argument('--model', action='append')
    parser.add_argument('--month', action='append')
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--manifest-sha')
    parser.add_argument('--experiment', nargs=2, action='append', metavar=('MANIFEST', 'SHA256'))
    parser.add_argument('--feature-audit', nargs=2, metavar=('MANIFEST', 'SHA256'))
    parser.add_argument('--baseline-run', nargs=2, metavar=('MANIFEST', 'SHA256'))
    parser.add_argument('--publication-revision', choices=['output_size_path_fix_v1'])
    args = parse_command(parser, read_only=('inspect', 'validate'))
    allowed = {'model':{'run'},'month':{'features'},'manifest':{'inspect'},'manifest_sha':{'inspect'},
        'experiment':{'compare'},'feature_audit':{'run'},'baseline_run':{'run'},'publication_revision':{'compare'}}
    for name,actions in allowed.items():
        if getattr(args,name) is not None and args.action not in actions:
            parser.error(f'--{name.replace("_","-")}不适用于{args.action}，不能静默忽略')
    settings = load_settings(args.config)
    def reference(path, sha):
        if path is None or sha is None:
            parser.error('须明确指定清单路径及SHA-256')
        ref = file_reference(settings, Path(path))
        if ref['sha256'] != sha:
            parser.error('清单SHA-256不符')
        return ref
    def progress(value):
        print(json.dumps(value, ensure_ascii=False, default=str), flush=True)
    with patch.object(socket.socket, 'connect', side_effect=AssertionError('实验禁止联网')), \
         patch.object(socket.socket, 'connect_ex', side_effect=AssertionError('实验禁止联网')):
        if args.action == 'inspect':
            report = read_experiment(settings, reference(args.manifest, args.manifest_sha))
            progress({k:report[k] for k in ('experiment_id', 'status', 'summary', 'validation', 'known_limits')})
            return
        if args.plan is None:
            parser.error('须指定显式实验方案 --plan')
        plan = load_plan(args.plan)
        if args.action == 'register':
            path = register_plan(settings, args.plan)
            progress(dict(registration=file_reference(settings, path), plan_hash=plan.plan_hash))
            return
        bundle = ExperimentInputs(settings, plan)
        if args.action == 'validate':
            if plan.schema_version == 2:
                from quant_core.experiment_schedule import resolve_schedule, validate_fixed_quarterly_study
                validate_fixed_quarterly_study(plan, bundle.baseline)
                progress(dict(resolved_schedule=resolve_schedule(plan, bundle.calendar, bundle.data_days)))
            progress(dict(valid=True, plan_hash=plan.plan_hash, months=len(bundle.selected_periods),
                models=[m.name for m in plan.models], data_end=str(bundle.data_days[-1].date())))
            return
        registration = require_registered(settings, plan)
        if args.action == 'features':
            from quant_core.experiment_features import build_features
            progress(build_features(bundle, registration, only=args.month, progress=progress, peak_memory=peak_working_set))
        elif args.action == 'run':
            if args.month:
                parser.error('运行模型按方案日期选择，不接受临时月份筛选')
            from quant_core.experiment_runner import run_experiments
            audit_ref=reference(*args.feature_audit) if args.feature_audit else None
            baseline_ref=reference(*args.baseline_run) if args.baseline_run else None
            if plan.schema_version == 2:
                if args.model or args.baseline_run:
                    parser.error('固定季度研究一次发布四格；不接受旧M0替代首次公平静态训练')
                from quant_core.scheduled_runner import run_scheduled
                progress(run_scheduled(bundle, registration, audit_ref, progress=progress, peak_memory=peak_working_set))
                return
            progress(run_experiments(bundle, registration, args.model, audit_ref, baseline_ref=baseline_ref,
                progress=progress, peak_memory=peak_working_set))
        elif args.action == 'compare':
            from quant_core.experiment_compare import compare_experiments
            refs = [reference(p, h) for p, h in (args.experiment or [])]
            if plan.schema_version == 2:
                from quant_core.scheduled_compare import compare_scheduled
                progress(compare_scheduled(bundle, registration, refs, peak_memory=peak_working_set,publication_revision=args.publication_revision))
                return
            if args.publication_revision:
                parser.error('该发布修订只适用于明确的季度比较版本')
            progress(compare_experiments(bundle, registration, refs, peak_memory=peak_working_set))


if __name__ == '__main__':
    main()
