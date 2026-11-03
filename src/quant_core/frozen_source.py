"""用 Git 原始 blob 和实验 SHA-256 双重核验冻结实现。"""
import hashlib
from pathlib import Path
import subprocess

from .lake import sha256

FILES = {'ml_mart.py', 'ml_experiment.py', 'cross_month.py', 'open_returns.py', 'return_identity.py'}
BASELINE_COMMIT = '4da9a40e882f21ebf203aa1719b87f02de6b173d'
TOP4_COMMIT = '12063d273276b3490b78d8d95f0c69212097f189'


def verify_frozen_source(baseline, *, repo=None):
    return verify_git_source(baseline['implementation_sha256'], BASELINE_COMMIT, FILES,
                             current_required=FILES - {'return_identity.py'}, repo=repo)


def verify_git_source(recorded, commit, files, *, current_required=(), repo=None):
    module_root = Path(__file__).parent
    repo = module_root.parents[1] if repo is None else Path(repo)
    if set(recorded) != files:
        raise ValueError('冻结源码清单不完整')
    result = {}
    for name, digest in sorted(recorded.items()):
        active = sha256(repo / 'src' / 'quant_core' / name)
        frozen = subprocess.run(
            ['git', 'cat-file', 'blob', f'{commit}:src/quant_core/{name}'],
            cwd=repo, check=True, capture_output=True).stdout
        if hashlib.sha256(frozen).hexdigest() != digest:
            raise ValueError(f'Git冻结源码与实验SHA不符 {name}')
        if name in current_required and active != digest:
            raise ValueError(f'当前回放实现与冻结版本不符 {name}')
        result[name] = {'commit': commit, 'frozen_sha256': digest, 'active_sha256': active}
    return result
