"""只解释白名单量价表达式；每个时序窗口按稳定身份和正式交易日历核对。"""
import ast
from dataclasses import dataclass
from hashlib import sha256
import math
import operator
from pathlib import Path

import numpy as np
import pandas as pd


INTERPRETER_SHA256 = sha256(Path(__file__).read_bytes()).hexdigest()
FIELDS = {
    'open': '未复权开盘价', 'high': '未复权最高价', 'low': '未复权最低价', 'close': '未复权收盘价',
    'open_post': '后复权开盘价，仅用于消除绝对尺度的表达式',
    'close_post': '后复权收盘价，仅用于消除绝对尺度的表达式',
    'volume_shares': '成交量（股）', 'amount_cny': '成交额（元）',
}
FUNCTIONS = {
    'abs': '绝对值', 'log': '正数的自然对数', 'lag': '向前取 n 个交易日的值',
    'rolling_mean': '最近 n 个交易日的均值', 'rolling_std': '最近 n 个交易日的样本标准差',
    'rolling_min': '最近 n 个交易日的最小值', 'rolling_max': '最近 n 个交易日的最大值',
    'rank': '同一交易日有效候选内升序百分位，并列取平均排名',
}
WINDOWS = {'lag', 'rolling_mean', 'rolling_std', 'rolling_min', 'rolling_max'}
OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
KEYS = ['security_id', 'stock_code', 'trade_date', 'entry_candidate']
FLAGS = ['is_suspended', 'trade_status_native', 'identity_warning', 'units_verified', 'post_chain']
STATUSES = ('valid', 'invalid_field', 'units_unverified', 'suspension_or_unknown_status',
            'identity_unverified', 'insufficient_contiguous_history', 'invalid_window_input',
            'unverified_post_bridge', 'division_by_zero', 'invalid_log_domain',
            'nonfinite_result', 'outside_candidate_pool', 'unknown_or_nontrading_state')
REASON = {s: i for i, s in enumerate(STATUSES)}
MAX_LOOKBACK = 252


@dataclass(frozen=True)
class Formula:
    expression: str
    tree: ast.expr
    fields: tuple
    lookback: int
    degrees: dict


def compile_formula(expression):
    """验证 AST 并推导回看天数及后复权尺度次数；没有执行 Python 代码的入口。"""
    if not isinstance(expression, str) or not 0 < len(expression.strip()) <= 512:
        raise ValueError('公式长度需为 1 到 512 个字符')
    expression = expression.strip()
    try:
        tree = ast.parse(expression, mode='eval').body
    except (SyntaxError, RecursionError, ValueError):
        raise ValueError('无法解析公式') from None
    if sum(1 for _ in ast.walk(tree)) > 96:
        raise ValueError('公式过于复杂')
    fields, degrees = set(), {}

    def visit(node):
        depth = degree = 0
        if isinstance(node, ast.Name) and node.id in FIELDS:
            fields.add(node.id)
            degree = int(node.id.endswith('_post'))
        elif isinstance(node, ast.Constant) and type(node.value) in (int, float):
            if abs(node.value) > 1e12 or not math.isfinite(node.value):
                raise ValueError('常数越界')
        elif isinstance(node, ast.UnaryOp) and type(node.op) in (ast.USub, ast.UAdd):
            depth, degree = visit(node.operand)
        elif isinstance(node, ast.BinOp) and type(node.op) in OPS:
            left, a = visit(node.left)
            right, b = visit(node.right)
            depth = max(left, right)
            if isinstance(node.op, (ast.Add, ast.Sub)):
                if a != b:
                    raise ValueError('加减两端的复权尺度不一致')
                degree = a
            else:
                degree = a + b if isinstance(node.op, ast.Mult) else a - b
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCTIONS:
            name = node.func.id
            if node.keywords or len(node.args) != (2 if name in WINDOWS else 1):
                raise ValueError('函数参数不符合声明')
            depth, degree = visit(node.args[0])
            if name in ('log', 'rank') and degree:
                raise ValueError('取对数或截面排名前须先消除后复权绝对尺度')
            if name in WINDOWS:
                win = node.args[1]
                minimum = 2 if name == 'rolling_std' else 1
                if not isinstance(win, ast.Constant) or type(win.value) is not int or not minimum <= win.value <= MAX_LOOKBACK:
                    raise ValueError(f'{name} 的窗口须为 {minimum} 至 {MAX_LOOKBACK} 的整数字面量')
                depth += win.value if name == 'lag' else win.value - 1
        else:
            raise ValueError('只接受登记的行情字段、函数和四则运算')
        degrees[node] = degree
        return depth, degree

    lookback, degree = visit(tree)
    if degree:
        raise ValueError('最终结果仍含后复权绝对尺度')
    if not fields or lookback > MAX_LOOKBACK:
        raise ValueError('公式至少需要一个行情字段，累计回看最多 252 个交易日')
    return Formula(expression, tree, tuple(sorted(fields)), lookback, degrees)


def evaluate_formula(formula, frame, calendar):
    """返回所有证券日；仅当天有资格且结果有限的行进入分母及截面排名。"""
    days = pd.DatetimeIndex(pd.to_datetime(calendar))
    if days.has_duplicates or not days.is_monotonic_increasing:
        raise ValueError('交易日历须唯一且升序')
    df = frame.sort_values(['security_id', 'trade_date']).reset_index(drop=True)
    dates = pd.to_datetime(df.trade_date)
    ids = df.security_id
    seq = days.get_indexer(dates)
    if np.any(seq < 0) or df.duplicated(['security_id', 'trade_date']).any() or ids.isna().any():
        raise ValueError('稳定身份、交易日期或日历不一致')
    count = len(df)
    sequence = np.arange(count)
    candidates = df.entry_candidate.eq(True).fillna(False).to_numpy(dtype=bool)
    warning = ~df.identity_warning.eq(False).fillna(False).to_numpy(dtype=bool)
    suspended = ~df.is_suspended.eq(False).fillna(False).to_numpy(dtype=bool)
    nontrading = ~df.trade_status_native.eq('0').fillna(False).to_numpy(dtype=bool)
    units = df.units_verified.eq(True).fillna(False).to_numpy(dtype=bool)
    # 相邻行必须属于同一证券的相邻正式交易日，中间缺过一天也不能跨越。
    breaks = ids.ne(ids.shift()).fillna(True).to_numpy(dtype=bool) | (np.diff(seq, prepend=-2) != 1)
    segment = np.cumsum(breaks)
    chains = df.post_chain
    chain_break = chains.isna() | chains.shift().isna() | chains.ne(chains.shift())
    post_segment = np.cumsum(breaks | chain_break.fillna(True).to_numpy(dtype=bool))

    def zeros():
        return np.zeros(count, dtype=np.uint8)

    def evaluate(node):
        if isinstance(node, ast.Constant):
            return np.full(count, node.value, dtype=float), zeros()
        if isinstance(node, ast.Name):
            values = pd.to_numeric(df[node.id], errors='coerce').to_numpy(dtype=float, na_value=np.nan)
            reason = zeros()
            quantity = node.id in ('volume_shares', 'amount_cny')
            bad = ~np.isfinite(values) | ((values < 0) if quantity else (values <= 0))
            reason[bad] = REASON['invalid_field']
            if quantity:
                reason[~units] = REASON['units_unverified']
            if node.id.endswith('_post'):
                reason[chains.isna().to_numpy()] = REASON['unverified_post_bridge']
            reason[nontrading] = REASON['unknown_or_nontrading_state']
            reason[suspended] = REASON['suspension_or_unknown_status']
            reason[warning] = REASON['identity_unverified']
        elif isinstance(node, ast.UnaryOp):
            values, reason = evaluate(node.operand)
            return (-values if isinstance(node.op, ast.USub) else values), reason
        elif isinstance(node, ast.BinOp):
            left, reason = evaluate(node.left)
            right, other = evaluate(node.right)
            reason = np.where(reason == 0, other, reason)
            if isinstance(node.op, ast.Div):
                reason[(reason == 0) & (right == 0)] = REASON['division_by_zero']
            values = OPS[type(node.op)](left, right)
        else:
            name = node.func.id
            values, reason = evaluate(node.args[0])
            if name == 'abs':
                values = np.abs(values)
            elif name == 'log':
                reason[(reason == 0) & (values <= 0)] = REASON['invalid_log_domain']
                values = np.log(values)
            elif name == 'rank':
                reason[~candidates] = REASON['outside_candidate_pool']
                series = pd.Series(values).where(reason == 0)
                values = series.groupby(dates).rank(method='average', pct=True).to_numpy()
            else:
                n = node.args[1].value
                start = sequence - (n if name == 'lag' else n - 1)
                index = np.maximum(start, 0)
                complete = (start >= 0) & (segment[index] == segment)
                # 窗口中间的停牌、缺价及身份疑点也保留空值。
                invalid_count = np.r_[0, np.cumsum(reason != 0)]
                invalid_window = (invalid_count[sequence + 1] != invalid_count[index])
                reason[(reason == 0) & invalid_window] = REASON['invalid_window_input']
                if formula.degrees[node.args[0]]:
                    reason[complete & (post_segment[index] != post_segment)] = REASON['unverified_post_bridge']
                reason[~complete] = REASON['insufficient_contiguous_history']
                if name == 'lag':
                    values = values[index]
                else:
                    rolling = pd.Series(values).rolling(n, min_periods=n)
                    values = getattr(rolling, name.removeprefix('rolling_'))().to_numpy()
        reason[(reason == 0) & ~np.isfinite(values)] = REASON['nonfinite_result']
        return np.where(reason == 0, values, np.nan), reason

    with np.errstate(invalid='ignore', divide='ignore', over='ignore', under='ignore'):
        values, reason = evaluate(formula.tree)
    reason[~candidates] = REASON['outside_candidate_pool']
    output = df[KEYS].copy()
    output['value'] = np.where(reason == 0, values, np.nan)
    output['status'] = pd.Categorical.from_codes(reason, categories=STATUSES)
    return output
