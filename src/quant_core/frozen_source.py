"""用 Git 原始 blob 和实验 SHA-256 双重核验冻结实现。"""
import hashlib
import json
from pathlib import Path
import os
import subprocess

from .infra.hashing import sha256

FILES = {'ml_mart.py', 'ml_experiment.py', 'cross_month.py', 'open_returns.py', 'return_identity.py'}
BASELINE_COMMIT = '4da9a40e882f21ebf203aa1719b87f02de6b173d'
TOP4_COMMIT = '12063d273276b3490b78d8d95f0c69212097f189'


def verify_frozen_source(baseline, *, repo=None, mode='view'):
    if mode not in ('view', 'recalculate', 'exact_replay'):
        raise ValueError('未知冻结源码操作')
    commit = baseline.get('implementation', {}).get('git_commit')
    if commit is None:
        if baseline.get('kind') != 'xgb_open20_baseline_v1':
            raise ValueError('缺少实现版本，且不属于明确的legacy适配')
        commit = BASELINE_COMMIT
    # 原样复现必须使用原实现；查看/新计算仍逐一验证Git blob而不绑定当前源码。
    return verify_git_source(baseline['implementation_sha256'], commit, FILES,
        current_required=FILES if mode == 'exact_replay' else (), repo=repo)


def implementation_record(names, *, repo=None):
    repo = Path(__file__).resolve().parents[2] if repo is None else Path(repo)
    commit = subprocess.run(['git', 'rev-parse', 'HEAD'], env=dict(os.environ), cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    files = {name: sha256(repo / 'src' / 'quant_core' / name) for name in sorted(names)}
    # HEAD可能是开发基点；内容摘要明确绑定本次真正执行的源码，不伪称未提交修改已在HEAD中。
    return dict(git_commit=commit, files_sha256=files,
        source_bundle_sha256=hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
        git_status=subprocess.run(['git', 'status', '--porcelain', '--', 'src/quant_core'], env=dict(os.environ),
            cwd=repo, check=True, capture_output=True, text=True).stdout.splitlines())


def verify_git_source(recorded, commit, files, *, current_required=(), repo=None):
    module_root = Path(__file__).parent
    repo = module_root.parents[1] if repo is None else Path(repo)
    if set(recorded) != files:
        raise ValueError('冻结源码清单不完整')
    result = {}
    for name, digest in sorted(recorded.items()):
        active_path = repo / 'src' / 'quant_core' / name
        active = sha256(active_path) if active_path.is_file() else None
        frozen = subprocess.run(
            ['git', 'cat-file', 'blob', f'{commit}:src/quant_core/{name}'], env=dict(os.environ),
            cwd=repo, check=True, capture_output=True).stdout
        if hashlib.sha256(frozen).hexdigest() != digest:
            raise ValueError(f'Git冻结源码与实验SHA不符 {name}')
        if name in current_required and active != digest:
            raise ValueError(f'当前回放实现与冻结版本不符 {name}')
        result[name] = {'commit': commit, 'frozen_sha256': digest, 'active_sha256': active}
    return result
