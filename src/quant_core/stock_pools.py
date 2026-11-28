"""Trading permissions inside the research project's ordinary Shanghai/Shenzhen A shares."""
from .research_dataset import is_shsz_ashare


FULL = 'shsz'
MAIN = 'main_chinext'
LABELS = {MAIN: '主板＋创业板', FULL: '沪深普通 A 股'}


def allowed(code, pool):
    if pool not in LABELS:
        raise ValueError('未知股票池')
    return is_shsz_ashare(code) and (pool == FULL or not code.startswith('688'))


def pool_ranks(full, pool):
    """Filter the entire scored universe before numbering, retaining ineligible rows for diagnostics."""
    if pool == FULL:
        return full
    frame = full.loc[full.stock_code.map(lambda code: allowed(code, pool))].copy()
    frame = frame.sort_values(['score', 'security_id'], ascending=[False, True], ignore_index=True)
    eligible = frame.score.notna()
    frame['rank'] = eligible.cumsum().astype('Int64').where(eligible)
    return frame
