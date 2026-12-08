"""Exploratory long-only reversals registered after the initial six results were available."""
from portfolio import ARMS, stable_order


REVERSAL = {"rev100": "五个月反转", "rev20": "一个月反转"}
REV_WEEKLY = {"rev20"}


def reversal_score(frame, rule):
    x = frame.loc[frame.eligible & frame.avg_amount_20d_cny.ge(20e6)].set_index("security_id").sort_index()
    if rule == "rev100":
        return (x.r20 - x.r120).dropna()
    if rule == "rev20":
        return -x.r20.dropna()
    raise ValueError(rule)


def reversal_rank(frame, rule):
    score = reversal_score(frame, rule)
    count = 12 if rule in REV_WEEKLY else 24
    return {0: tuple(score.nlargest(count).index), **{
        arm: tuple(sorted(score.index, key=lambda sid: stable_order(sid, arm))[:count]) for arm in ARMS[1:]}}
